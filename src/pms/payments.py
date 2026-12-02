"""Rent paid online, through a payments partner behind one interface (migration 0150, ADR 0009).

A company's admin may enter its own Stripe keys in Company setup (migration 20261104000800, the
founder's call of 11/04): its secret key and its webhook's signing secret, sealed under the server's
PMS_DATA_KEY (src/pms/sealed.py), never sent back to a browser; its payments then go through its own
Stripe account (`Resolver`). Without them, the server's PMS_PAYMENTS picks the partner
(pms.api.Settings): "stripe", its keys from the environment (PMS_STRIPE_SECRET_KEY,
PMS_STRIPE_WEBHOOK_SECRET), never in Settings, which a log or an error could print; "fake" for
development and CI, which calls nothing; or unset for none, and no tenant can pay online.

The partner hosts the page where the tenant gives their bank account, so the PMS never sees an
account number, and it reports back what the bank did (`event`): paid, with the partner's fee;
failed; or returned after it was paid. The PMS records what it reports
(src/pms/api/online_payments.py); the partner moves the money.

For autopay (migration 0151, src/pms/autopay.py) the partner's page saves the tenant's bank account
instead (`save_account`), reported back as `Saved` with the partner's references and a label, and
the PMS later asks it to take a payment from that account (`charge`), reported like any other.

Bank (ACH) payments only for now. What Stripe calls each thing (Checkout Sessions with
us_bank_account, its webhook events and signature, a charge's balance transaction) was written from
its API as known in 2026 and not checked against a live account: NOT VERIFIED.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID

import psycopg

from pms import deployment, sealed

log = logging.getLogger(__name__)

CENT = Decimal("0.01")
# A bank payment's fee as Stripe published it: 0.8%, at most $5.00 (NOT VERIFIED against its
# current prices). The fake partner charges the same, so tests see a real-looking fee.
ACH_PERCENT = Decimal("0.008")
ACH_CAP = Decimal("5.00")

Kind = Literal["paid", "failed", "returned", "expired"]


@dataclass(frozen=True)
class Checkout:
    # The partner's own reference for the payment.
    ref: str
    # Where the tenant goes to pay.
    url: str


@dataclass(frozen=True)
class Event:
    """What the partner reported about one payment."""

    payment_id: UUID
    kind: Kind
    # The partner's own id of the report, kept with it.
    event_id: str
    happened_at: datetime
    # The partner's fee for a paid payment, kept out of what it pays into trust.
    fee: Decimal | None = None
    # A return of part of the payment (a dispute for part of it, P-167): what came back; None, all.
    amount: Decimal | None = None


@dataclass(frozen=True)
class Account:
    """A bank account the partner saved, as the partner names it: never an account number."""

    customer: str
    method: str
    # The tenant's authorization to debit it, when the partner keeps one apart.
    mandate: str | None = None


@dataclass(frozen=True)
class Saved:
    """The partner's report that it saved a tenant's bank account for an autopay."""

    autopay_id: UUID
    account: Account
    # What the tenant sees of it: the bank's name and the account's last four digits.
    label: str
    event_id: str
    happened_at: datetime


RefundStatus = Literal["pending", "succeeded", "failed"]


@dataclass(frozen=True)
class Refund:
    """A refund of a payment, as the partner says it stands (migration 20261116000100): asked for
    by staff through the PMS (`refund_id` names it), or made at the partner (Stripe's dashboard,
    P-028). Only a succeeded one moves the books."""

    payment_id: UUID
    # The partner's own id of the refund.
    ref: str
    amount: Decimal
    status: RefundStatus
    event_id: str
    happened_at: datetime
    refund_id: UUID | None = None


class PartnerFailed(Exception):
    """The partner could not be reached or answered with something it shouldn't; `status` is the
    HTTP status it refused with, when it answered at all."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class NotTheirs(Exception):
    """A report that doesn't carry the partner's signature, or that can't be read."""


class SignedTooLongAgo(NotTheirs):
    """A report the partner signed, but at a time more than the tolerance from the server's
    clock: `drift` seconds (the server's time less the signature's). Many of these mean the
    server's clock is off (docs/edge-cases.md P-010)."""

    def __init__(self, message: str, drift: int) -> None:
        super().__init__(message)
        self.drift = drift


class Partner(Protocol):
    name: str

    def checkout(
        self, payment_id: UUID, lines: list[tuple[str, Decimal]], done_url: str
    ) -> Checkout: ...

    def save_account(self, autopay_id: UUID, done_url: str) -> Checkout: ...

    def charge(self, payment_id: UUID, amount: Decimal, memo: str, account: Account) -> str: ...

    def event(self, body: bytes, headers: Mapping[str, str]) -> Event | Saved | None: ...


@runtime_checkable
class Refunds(Protocol):
    """A partner that refunds a payment it took (the founder, 2026-11-15: refunds happen in
    Occupella, never in the partner's dashboard), and says later what became of a refund it sent
    no report of."""

    name: str

    def refund(
        self, payment_id: UUID, ref: str, amount: Decimal, refund_id: UUID, idempotency_key: str
    ) -> Refund: ...

    def refund_status(self, payment_id: UUID, ref: str, now: datetime) -> Refund | None: ...


def ach_fee(total: Decimal) -> Decimal:
    """The partner's fee on a bank payment of `total`: 0.8%, to the cent, at most $5.00."""
    return min((total * ACH_PERCENT).quantize(CENT, ROUND_HALF_UP), ACH_CAP)


def tenant_fee(amount: Decimal) -> Decimal:
    """What a tenant who pays the partner's fee adds to `amount`, so that the fee on the whole
    comes to no more than it: the smallest such cents."""
    fee = min((amount * ACH_PERCENT / (1 - ACH_PERCENT)).quantize(CENT, ROUND_FLOOR), ACH_CAP)
    while ach_fee(amount + fee) > fee:
        fee += CENT
    return fee


class FakePartner:
    """A stand-in for development and tests: it calls nothing. Its payment page is the PMS's own
    (/pay/fake#<payment id>, served only while it is the partner), where a button says what the
    bank did; pms.api.online_payments reads that as the partner's report. It charges what Stripe
    charges for a bank payment."""

    name = "fake"

    def checkout(
        self, payment_id: UUID, lines: list[tuple[str, Decimal]], done_url: str
    ) -> Checkout:
        base = done_url.split("/pay/", 1)[0]
        return Checkout(ref=f"fake_{payment_id.hex}", url=f"{base}/pay/fake#{payment_id}")

    def save_account(self, autopay_id: UUID, done_url: str) -> Checkout:
        base = done_url.split("/pay/", 1)[0]
        url = f"{base}/pay/fake-save#{autopay_id}"
        return Checkout(ref=f"fake_setup_{autopay_id.hex}", url=url)

    def charge(self, payment_id: UUID, amount: Decimal, memo: str, account: Account) -> str:
        return f"fake_pi_{payment_id.hex}"

    def event(self, body: bytes, headers: Mapping[str, str]) -> Event | Saved | None:
        raise NotTheirs("the fake partner reports through its own page, not a webhook")

    def account_id(self) -> str:
        return "fake"

    def refund(
        self, payment_id: UUID, ref: str, amount: Decimal, refund_id: UUID, idempotency_key: str
    ) -> Refund:
        return fake_refund(payment_id, amount, refund_id)

    def refund_status(self, payment_id: UUID, ref: str, now: datetime) -> Refund | None:
        return None  # the fake partner's refunds succeed at once


def fake_refund(payment_id: UUID, amount: Decimal, refund_id: UUID) -> Refund:
    """A fake partner's refund: it succeeds at once, as the fake partner's other actions do."""
    return Refund(
        payment_id,
        f"fake_re_{refund_id.hex}",
        amount,
        "succeeded",
        f"fake_refund_{refund_id.hex}",
        datetime.now(UTC),
        refund_id,
    )


def fake_saved(autopay_id: UUID, happened_at: datetime) -> Saved:
    """What the fake partner's page reports when the tenant saves a bank account: made-up
    references, and a label like a real one's."""
    return Saved(
        autopay_id,
        Account(f"fake_cus_{autopay_id.hex[:12]}", f"fake_pm_{autopay_id.hex[:12]}", None),
        "Test bank ••••0000",
        f"fake_saved_{autopay_id.hex}",
        happened_at,
    )


# The Stripe API version every call names (docs/edge-cases.md P-014): without it Stripe answers in
# the account's own default version, and one older than 2022-11-15 has no PaymentIntent
# latest_charge, so every paid report would fail on its fee. This one has every shape the PMS
# reads (latest_charge, Checkout's us_bank_account, SetupIntents). A webhook's own payload keeps
# the endpoint's version; the PMS reads only ids, statuses and metadata from it, and fetches the
# fee with this version. Not tried against Stripe from here (NOT VERIFIED); tests/test_payments.py
# pins that it is sent.
STRIPE_VERSION = "2024-06-20"


class StripePartner:
    """The company's own Stripe account (Stripe, Inc.'s API over HTTPS, no SDK): a Checkout Session
    takes the payment on Stripe's page, and Stripe's signed webhook reports what the bank did."""

    name = "stripe"
    api = "https://api.stripe.com/v1"

    def __init__(self, secret_key: str, webhook_secret: str, timeout: float = 20.0) -> None:
        if not secret_key or not webhook_secret:
            raise NoPartner(
                "PMS_PAYMENTS=stripe needs PMS_STRIPE_SECRET_KEY and PMS_STRIPE_WEBHOOK_SECRET"
            )
        self._key = secret_key
        self._webhook_secret = webhook_secret
        self.timeout = timeout
        # Whether its key moves real money; a report from the other mode is never its own.
        self.live = deployment.live_key(secret_key)

    def _call(self, method: str, path: str, form: list[tuple[str, str]], key: str = "") -> Any:
        data = urllib.parse.urlencode(form).encode() if method == "POST" else None
        url = f"{self.api}{path}" + ("" if data else "?" + urllib.parse.urlencode(form))
        request = urllib.request.Request(url, data=data, method=method)  # noqa: S310 (fixed https)
        request.add_header("Authorization", f"Bearer {self._key}")
        request.add_header("Stripe-Version", STRIPE_VERSION)
        if key:
            # Stripe's own retry key: the same payment asked twice is one session.
            request.add_header("Idempotency-Key", key)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as answer:  # noqa: S310
                return json.load(answer)
        except urllib.error.HTTPError as refused:
            raise PartnerFailed(
                f"Stripe refused {method} {path}: HTTP {refused.code}", status=refused.code
            ) from None
        except (OSError, ValueError) as failed:
            raise PartnerFailed(f"Stripe did not answer {method} {path}: {failed}") from None

    def checkout(
        self, payment_id: UUID, lines: list[tuple[str, Decimal]], done_url: str
    ) -> Checkout:
        form = checkout_form(payment_id, lines, done_url)
        session = self._call("POST", "/checkout/sessions", form, key=f"checkout-{payment_id}")
        try:
            return Checkout(ref=str(session["id"]), url=str(session["url"]))
        except (KeyError, TypeError) as failed:
            raise PartnerFailed(f"Stripe's session came without {failed}") from None

    def save_account(self, autopay_id: UUID, done_url: str) -> Checkout:
        """A customer for the autopay, then a Checkout Session in setup mode on it: Stripe's page
        saves the tenant's bank account and their authorization to debit it."""
        customer = self._call(
            "POST",
            "/customers",
            [("metadata[autopay_id]", str(autopay_id))],
            key=f"customer-{autopay_id}",
        )
        try:
            customer_id = str(customer["id"])
        except (KeyError, TypeError) as failed:
            raise PartnerFailed(f"Stripe's customer came without {failed}") from None
        session = self._call(
            "POST",
            "/checkout/sessions",
            setup_form(autopay_id, customer_id, done_url),
            key=f"setup-{autopay_id}",
        )
        try:
            return Checkout(ref=str(session["id"]), url=str(session["url"]))
        except (KeyError, TypeError) as failed:
            raise PartnerFailed(f"Stripe's session came without {failed}") from None

    def charge(self, payment_id: UUID, amount: Decimal, memo: str, account: Account) -> str:
        """A payment from the saved account, confirmed off session. Asked again for the same
        payment (a run that stopped halfway, say), it finds the one made before instead of making a
        second: Stripe forgets a retry key after a day, so the customer's payments are looked at
        first."""
        listed = self._call(
            "GET", "/payment_intents", [("customer", account.customer), ("limit", "100")]
        )
        for intent in listed.get("data", []) if isinstance(listed, dict) else []:
            if (intent.get("metadata") or {}).get("payment_id") == str(payment_id):
                return str(intent["id"])
        made = self._call(
            "POST",
            "/payment_intents",
            charge_form(payment_id, amount, memo, account),
            key=f"autopay-{payment_id}",
        )
        try:
            return str(made["id"])
        except (KeyError, TypeError) as failed:
            raise PartnerFailed(f"Stripe's payment came without {failed}") from None

    def saved(self, setup_intent: str, event_id: str, happened: datetime) -> Saved | None:
        """The bank account a setup intent saved, once it succeeded; None before."""
        intent = self._call(
            "GET", f"/setup_intents/{setup_intent}", [("expand[]", "payment_method")]
        )
        try:
            if intent.get("status") != "succeeded":
                return None  # the account is still being verified; setup_intent.succeeded follows
            autopay = (intent.get("metadata") or {}).get("autopay_id")
            method = intent["payment_method"]
            bank = method.get("us_bank_account") or {}
            label = f"{bank.get('bank_name') or 'Bank account'} ••••{bank.get('last4') or '????'}"
            return Saved(
                UUID(str(autopay)),
                Account(str(intent["customer"]), str(method["id"]), intent.get("mandate")),
                label[:80],
                event_id,
                happened,
            )
        except (KeyError, TypeError, ValueError, AttributeError) as failed:
            raise PartnerFailed(f"Stripe's saved account can't be read: {failed}") from None

    def event(self, body: bytes, headers: Mapping[str, str]) -> Event | Saved | None:
        """The payment or saved account a report is about (a dispute's fee and close aside)."""
        return next(
            (i for i in self.items(body, headers) if not isinstance(i, Dispute | Refund)), None
        )

    def items(
        self, body: bytes, headers: Mapping[str, str]
    ) -> list[Event | Saved | Dispute | Refund]:
        """What a signed report says: a payment's report, an autopay's saved account, a
        dispute's (the payment returned with its fee, won or lost; P-027, P-030), or a refund's
        (migration 20261116000100)."""
        verify_signature(body, headers.get("stripe-signature", ""), self._webhook_secret)
        try:
            report = json.loads(body)
            kind_of = str(report["type"])
            subject = report["data"]["object"]
            happened = datetime.fromtimestamp(int(report["created"]), UTC)
            event_id = str(report["id"])
        except (KeyError, TypeError, ValueError) as failed:
            raise NotTheirs(f"Stripe's report can't be read: {failed}") from None
        if report.get("livemode") is not self.live:
            # A test payment's report to live keys, or the other way round (docs/edge-cases.md
            # P-048): acknowledged and never booked, so test money never counts as real.
            log.warning(
                "Stripe report %s is %s mode, not the keys' %s mode: ignored",
                event_id,
                "live" if report.get("livemode") is True else "test or unstated",
                "live" if self.live else "test",
            )
            return []
        if kind_of == "checkout.session.completed" and subject.get("mode") == "setup":
            if not subject.get("setup_intent"):
                return []
            saved = self.saved(str(subject["setup_intent"]), event_id, happened)
            return [] if saved is None else [saved]
        if kind_of == "setup_intent.succeeded":
            if not (subject.get("metadata") or {}).get("autopay_id"):
                return []  # not an account the PMS asked to save
            saved = self.saved(str(subject["id"]), event_id, happened)
            return [] if saved is None else [saved]
        if kind_of.startswith("charge.dispute."):
            if not subject.get("payment_intent"):
                return []  # a charge the PMS didn't start through a payment
            intent = self._call("GET", f"/payment_intents/{subject['payment_intent']}", [])
            return list(dispute_items(kind_of, subject, intent, event_id, happened))
        if kind_of in REFUND_EVENTS:
            return list(self.refund_reports(kind_of, subject, event_id, happened))
        kind = STRIPE_KINDS.get(kind_of)
        if kind is None:
            return []
        if kind_of == "checkout.session.completed" and subject.get("payment_status") != "paid":
            return []  # a bank payment is still clearing; the async events say how it ends
        if kind_of.startswith("charge.") and subject.get("payment_intent"):
            # A charge's report names its payment only through its PaymentIntent.
            intent = self._call("GET", f"/payment_intents/{subject.get('payment_intent')}", [])
        else:
            intent = None
        payment = payment_of(subject, intent)
        if payment is None:
            return []  # not a payment the PMS started
        if kind == "paid":
            # A payment's own report names itself; a session's names its payment.
            is_intent = subject.get("object") == "payment_intent"
            fee = self.fee_of(subject["id"] if is_intent else subject["payment_intent"])
        else:
            fee = None
        return [Event(payment, kind, event_id, happened, fee)]

    def fee_of(self, payment_intent: str) -> Decimal:
        """Stripe's fee on a payment, from its charge's balance transaction."""
        intent = self._call(
            "GET",
            f"/payment_intents/{payment_intent}",
            [("expand[]", "latest_charge.balance_transaction")],
        )
        try:
            cents = intent["latest_charge"]["balance_transaction"]["fee"]
            return (Decimal(int(cents)) / 100).quantize(CENT)
        except (KeyError, TypeError, ValueError) as failed:
            raise PartnerFailed(f"Stripe's payment came without its fee: {failed}") from None

    def account_id(self) -> str:
        """The Stripe account these keys act for (`acct_...`), asked once per keys in a process:
        a tenant's bank account saved at one account can be charged only by it (P-065)."""
        held = hashlib.sha256(self._key.encode()).hexdigest()
        if held not in ACCOUNTS:
            found = self._call("GET", "/account", [])
            try:
                ACCOUNTS[held] = str(found["id"])
            except (KeyError, TypeError) as failed:
                raise PartnerFailed(f"Stripe's account came without {failed}") from None
        return ACCOUNTS[held]

    def check(self, webhook_url: str) -> KeysChecked:
        """What Stripe says of these keys now (docs/edge-cases.md P-006, P-007), in words: whether
        it takes the secret key and lets payments be taken on its account, and whether that account
        has a webhook to `webhook_url`, sent every event the PMS reads. A webhook secret Stripe
        never shows again can't be checked; a secret key of another account than the webhook's is
        found by its account having no webhook here."""
        try:
            account = self._call("GET", "/account", [])
        except PartnerFailed as failed:
            if failed.status == 401:
                return KeysChecked(True, (Problem(KEY_REFUSED, True),))
            if failed.status == 403:
                return KeysChecked(True, (Problem(KEY_LOCKED, True),))
            return KeysChecked(False, (Problem(UNREACHABLE, True),))
        found: list[Problem] = []
        if isinstance(account, dict) and account.get("charges_enabled") is False:
            found.append(Problem(CHARGES_OFF, False))
        try:
            listed = self._call("GET", "/webhook_endpoints", [("limit", "100")])
        except PartnerFailed as failed:
            found.append(Problem(HOOKS_LOCKED if failed.status == 403 else UNREACHABLE, False))
            return KeysChecked(failed.status is not None, tuple(found))
        hooks = [
            hook
            for hook in (listed.get("data") or [] if isinstance(listed, dict) else [])
            if isinstance(hook, dict)
            and hook.get("url") == webhook_url
            and hook.get("status", "enabled") == "enabled"
        ]
        if not hooks:
            found.append(Problem(NO_WEBHOOK.format(url=webhook_url), True))
            return KeysChecked(True, tuple(found))
        sent = {str(kind) for hook in hooks for kind in hook.get("enabled_events") or []}
        missing = [] if "*" in sent else [kind for kind in STRIPE_EVENTS if kind not in sent]
        if missing:
            found.append(Problem(MISSING_EVENTS.format(events=", ".join(missing)), False))
        return KeysChecked(True, tuple(found))

    def look_up(self, payment_id: UUID, ref: str, now: datetime) -> Event | None:
        """What became of a payment Stripe sent no report of (docs/edge-cases.md C-090), asked of
        its Checkout Session (`cs_...`) or, an autopay's, its PaymentIntent (`pi_...`): None while
        it is on its way. A ref this account doesn't hold is refused (PartnerFailed)."""
        if not LOOK_UP_REF.match(ref):
            return None
        charge = "latest_charge.balance_transaction"
        if ref.startswith("cs_"):
            session = self._call(
                "GET", f"/checkout/sessions/{ref}", [("expand[]", f"payment_intent.{charge}")]
            )
            intent = session.get("payment_intent") if isinstance(session, dict) else None
        else:
            session = None
            intent = self._call("GET", f"/payment_intents/{ref}", [("expand[]", charge)])
        return looked_up(payment_id, ref, session, intent, now)

    # What a refund is asked with besides its payment and amount (Connect adds its own).
    refund_extra: tuple[tuple[str, str], ...] = ()

    def intent_of(self, ref: str) -> str:
        """The PaymentIntent a payment's reference names: itself (an autopay's), or its Checkout
        Session's."""
        if not LOOK_UP_REF.match(ref):
            raise PartnerFailed("the payment's reference isn't one of Stripe's")
        if ref.startswith("pi_"):
            return ref
        session = self._call("GET", f"/checkout/sessions/{ref}", [])
        intent = session.get("payment_intent") if isinstance(session, dict) else None
        if isinstance(intent, dict):
            intent = intent.get("id")
        if not intent:
            raise PartnerFailed("Stripe's session has no payment to refund")
        return str(intent)

    def refund(
        self, payment_id: UUID, ref: str, amount: Decimal, refund_id: UUID, idempotency_key: str
    ) -> Refund:
        """Refunds `amount` of the payment (POST /v1/refunds on its PaymentIntent) under Stripe's
        retry key, so the same request asked twice is one refund, the PMS's ids in its metadata.
        Stripe answers whether it succeeded or is pending (a bank refund takes days)."""
        form = refund_form(self.intent_of(ref), amount, payment_id, refund_id)
        made = self._call("POST", "/refunds", form + list(self.refund_extra), key=idempotency_key)
        found = refund_of(made, payment_id, None, datetime.now(UTC))
        if found is None:
            raise PartnerFailed("Stripe's refund can't be read")
        return found

    def refund_status(self, payment_id: UUID, ref: str, now: datetime) -> Refund | None:
        """What became of a refund Stripe sent no report of (src/pms/look_ups.py)."""
        if not REFUND_REF.match(ref):
            return None
        found = self._call("GET", f"/refunds/{ref}", [])
        return refund_of(found, payment_id, f"look-up/{ref}", now)

    def refund_reports(
        self, kind: str, subject: Mapping[str, Any], event_id: str, happened: datetime
    ) -> list[Refund]:
        """What a refund's report says: refund.created, refund.updated and refund.failed (and the
        older charge.refund.updated) carry the refund; charge.refunded the charge, whose refunds
        are listed. A refund made in Stripe's dashboard (P-028) carries no metadata of the PMS's:
        its payment is its PaymentIntent's. Nothing for a payment the PMS didn't start."""
        if kind == "charge.refunded":
            if not subject.get("payment_intent"):
                return []
            listed = self._call(
                "GET",
                "/refunds",
                [("payment_intent", str(subject["payment_intent"])), ("limit", "100")],
            )
            refunds = (listed.get("data") or []) if isinstance(listed, dict) else []
        else:
            refunds = [subject]
        found: list[Refund] = []
        for each in (r for r in refunds if isinstance(r, Mapping)):
            payment = payment_of(each, None)
            if payment is None and each.get("payment_intent"):
                intent = self._call("GET", f"/payment_intents/{each['payment_intent']}", [])
                payment = payment_of(None, intent)
            report = refund_of(each, payment, event_id, happened)
            if report is not None:
                found.append(report)
        return found


# Stripe's refund reports the PMS reads (migration 20261116000100): refund.* in today's API, and
# charge.refund.updated and charge.refunded as older versions send them (NOT VERIFIED which of
# these an account's webhook sends for a dashboard refund; each refund is booked once).
REFUND_EVENTS = (
    "charge.refund.updated",
    "charge.refunded",
    "refund.created",
    "refund.failed",
    "refund.updated",
)
# A refund's id as Stripe writes it: nothing else goes in a path.
REFUND_REF = re.compile(r"^(re|pyr)_[A-Za-z0-9_]{1,200}$")
# Stripe's refund statuses as the books read them: pending, requires_action and anything new wait.
REFUND_STATUS: dict[str, RefundStatus] = {
    "succeeded": "succeeded",
    "failed": "failed",
    "canceled": "failed",
}


def refund_form(
    intent: str, amount: Decimal, payment_id: UUID, refund_id: UUID
) -> list[tuple[str, str]]:
    return [
        ("payment_intent", intent),
        ("amount", str(int(amount * 100))),
        ("metadata[payment_id]", str(payment_id)),
        ("metadata[refund_id]", str(refund_id)),
    ]


def refund_of(
    subject: Any, payment_id: UUID | None, event_id: str | None, at: datetime
) -> Refund | None:
    """A Stripe refund object as a Refund of the PMS's payment; None when it isn't one."""
    if payment_id is None or not isinstance(subject, dict):
        return None
    try:
        ref = str(subject["id"])[:200]
        amount = cents_of(subject["amount"])
    except (KeyError, TypeError, ValueError) as failed:
        raise PartnerFailed(f"Stripe's refund can't be read: {failed}") from None
    ours = (subject.get("metadata") or {}).get("refund_id")
    try:
        refund_id = UUID(str(ours)) if ours else None
    except ValueError:
        refund_id = None
    return Refund(
        payment_id,
        ref,
        amount,
        REFUND_STATUS.get(str(subject.get("status")), "pending"),
        (event_id or f"refund/{ref}")[:200],
        at,
        refund_id,
    )


DisputeKind = Literal["opened", "won", "lost"]


@dataclass(frozen=True)
class Dispute:
    """A card dispute (or a bank's late return, as Stripe reports one) on a payment."""

    payment_id: UUID
    dispute_id: str
    kind: DisputeKind
    # Opened: the dispute fee Stripe took. Won: what of it came back. Lost: None.
    fee: Decimal | None
    event_id: str
    happened_at: datetime


def cents_of(value: Any) -> Decimal:
    return (Decimal(int(value)) / 100).quantize(CENT)


def dispute_fees(subject: Mapping[str, Any]) -> tuple[Decimal, Decimal]:
    """A dispute's fee as its balance transactions say: what was taken when funds were withdrawn,
    and what of it came back when they were reinstated."""
    taken, back = Decimal(0), Decimal(0)
    for moved in subject.get("balance_transactions") or []:
        if not isinstance(moved, dict):
            continue
        fee = cents_of(moved.get("fee") or 0)
        if int(moved.get("amount") or 0) < 0:
            taken += fee
        else:
            back -= fee  # a reinstatement's fee is negative when the fee comes back
    return taken, max(back, Decimal(0))


def dispute_items(
    kind: str, subject: Mapping[str, Any], intent: Any, event_id: str, at: datetime
) -> list[Event | Dispute]:
    """What a dispute's report says of the PMS's payment (`intent`, its PaymentIntent): created,
    the payment came back and the dispute fee was taken; closed won or lost; funds reinstated,
    won. Nothing for a payment the PMS didn't start."""
    payment = payment_of(None, intent)
    if payment is None:
        return []
    dispute_id = str(subject.get("id") or "")[:200] or event_id
    taken, back = dispute_fees(subject)
    if kind == "charge.dispute.created":
        return [
            Event(payment, "returned", event_id, at, amount=disputed_part(subject, intent)),
            Dispute(payment, dispute_id, "opened", taken, event_id, at),
        ]
    status = subject.get("status")
    if kind == "charge.dispute.funds_reinstated" or (
        kind == "charge.dispute.closed" and status == "won"
    ):
        return [Dispute(payment, dispute_id, "won", back, event_id, at)]
    if kind == "charge.dispute.closed" and status == "lost":
        return [Dispute(payment, dispute_id, "lost", None, event_id, at)]
    return []


def disputed_part(subject: Mapping[str, Any], intent: Any) -> Decimal | None:
    """What a dispute is for when it is part of its payment (P-167); None when it is for all of
    it, or Stripe didn't say."""
    try:
        disputed, whole = int(subject["amount"]), int(intent["amount"])
    except (KeyError, TypeError, ValueError):
        return None
    return cents_of(disputed) if 0 < disputed < whole else None


@runtime_checkable
class ReadsAll(Protocol):
    """A partner whose one report may say more than one thing: a dispute opened is the payment
    returned and the dispute's fee (docs/edge-cases.md P-027, P-030)."""

    name: str

    def items(
        self, body: bytes, headers: Mapping[str, str]
    ) -> list[Event | Saved | Dispute | Refund]: ...


@dataclass(frozen=True)
class Problem:
    """Something wrong with a company's keys, in words staff can act on; `blocks` when keys with
    it take no payment that reaches the books, so they are never kept."""

    says: str
    blocks: bool


@dataclass(frozen=True)
class KeysChecked:
    """What Stripe said of a company's keys: whether it answered, and what is wrong."""

    reached: bool
    problems: tuple[Problem, ...]


KEY_REFUSED = (
    "Stripe doesn't take this secret key: it was mistyped, rolled or revoked. Copy the key from"
    " Stripe's dashboard (Developers, API keys) and enter it again."
)
KEY_LOCKED = (
    "This restricted key may not read your Stripe account. Give it read access to the account and"
    " webhook endpoints, or enter the secret key."
)
UNREACHABLE = "Stripe didn't answer, so the keys couldn't be checked. Try again in a few minutes."
CHARGES_OFF = (
    "Stripe has turned off payments on this account, so tenants and owners can't pay online."
    " Stripe's dashboard says what it needs."
)
HOOKS_LOCKED = "This key may not read your account's webhooks, so they couldn't be checked."
NO_WEBHOOK = (
    "Your Stripe account has no webhook sending to {url}, so no payment would reach the books."
    " Add one there (Developers, Webhooks) and enter its signing secret here."
)
MISSING_EVENTS = (
    "Your Stripe webhook isn't sent every event the PMS reads, so some payments would never"
    " reach the books. Add these in Stripe: {events}."
)


# Stripe's reports the PMS reads, and what each says happened.
STRIPE_KINDS: dict[str, Kind] = {
    "checkout.session.completed": "paid",
    "checkout.session.async_payment_succeeded": "paid",
    "checkout.session.async_payment_failed": "failed",
    # An autopay's payment, made without a session (and a session's payment too, reported twice;
    # each kind counts once).
    "payment_intent.succeeded": "paid",
    "payment_intent.payment_failed": "failed",
    # A charge that failed: before it was paid, the payment failed; after, it came back (P-026;
    # NOT VERIFIED which of these Stripe sends for a bank's late return).
    "charge.failed": "failed",
    # A bank payment that comes back after it succeeded (NOT VERIFIED: Stripe's word for an ACH
    # return after success).
    "charge.dispute.created": "returned",
    # The tenant left Stripe's page without paying; it expires a day later.
    "checkout.session.expired": "expired",
}


# Every event the PMS reads from Stripe, which the company's webhook endpoint must be sent
# (docs/edge-cases.md P-012): one not subscribed to the bank's async reports never sees a bank
# payment paid. Settings, Company setup lists them.
STRIPE_EVENTS = tuple(
    sorted(
        {
            *STRIPE_KINDS,
            "setup_intent.succeeded",
            # A dispute that closes: won, the money comes back (P-027).
            "charge.dispute.closed",
            "charge.dispute.funds_reinstated",
            # A refund: asked for through the PMS, or made in Stripe's dashboard (P-028).
            *REFUND_EVENTS,
        }
    )
)


def checkout_form(
    payment_id: UUID, lines: list[tuple[str, Decimal]], done_url: str
) -> list[tuple[str, str]]:
    """A Checkout Session for a bank payment of `lines` (what each is, how much), the PMS's own
    id on it twice: on the session and on its payment."""
    form = [
        ("mode", "payment"),
        ("payment_method_types[0]", "us_bank_account"),
        ("success_url", f"{done_url}?paid=1"),
        ("cancel_url", f"{done_url}?cancelled=1"),
        ("client_reference_id", str(payment_id)),
        ("metadata[payment_id]", str(payment_id)),
        ("payment_intent_data[metadata][payment_id]", str(payment_id)),
    ]
    for n, (label, amount) in enumerate(lines):
        form += [
            (f"line_items[{n}][quantity]", "1"),
            (f"line_items[{n}][price_data][currency]", "usd"),
            (f"line_items[{n}][price_data][unit_amount]", str(int(amount * 100))),
            (f"line_items[{n}][price_data][product_data][name]", label[:200]),
        ]
    return form


def setup_form(autopay_id: UUID, customer: str, done_url: str) -> list[tuple[str, str]]:
    """A Checkout Session that saves a bank account for an autopay, on its customer."""
    return [
        ("mode", "setup"),
        ("currency", "usd"),
        ("customer", customer),
        ("payment_method_types[0]", "us_bank_account"),
        ("success_url", f"{done_url}?autopay=1"),
        ("cancel_url", f"{done_url}?cancelled=1"),
        ("client_reference_id", str(autopay_id)),
        ("metadata[autopay_id]", str(autopay_id)),
        ("setup_intent_data[metadata][autopay_id]", str(autopay_id)),
    ]


def charge_form(
    payment_id: UUID, amount: Decimal, memo: str, account: Account
) -> list[tuple[str, str]]:
    """A payment from a saved bank account, confirmed now, the tenant not there (off session)."""
    form = [
        ("amount", str(int(amount * 100))),
        ("currency", "usd"),
        ("customer", account.customer),
        ("payment_method", account.method),
        ("payment_method_types[0]", "us_bank_account"),
        ("confirm", "true"),
        ("off_session", "true"),
        ("description", memo[:200]),
        ("metadata[payment_id]", str(payment_id)),
    ]
    if account.mandate:
        form.append(("mandate", account.mandate))
    return form


# The account each set of keys acts for, by the keys' SHA-256 (never the keys): it never changes.
ACCOUNTS: dict[str, str] = {}


@runtime_checkable
class KnowsAccount(Protocol):
    """A partner that says which of its accounts it acts for (P-065)."""

    name: str

    def account_id(self) -> str: ...


@runtime_checkable
class LooksUp(Protocol):
    """A partner that can be asked what became of a payment it sent no report of (C-090)."""

    name: str

    def look_up(self, payment_id: UUID, ref: str, now: datetime) -> Event | None: ...


# A Checkout Session's or PaymentIntent's id as Stripe writes it: nothing else goes in a path.
LOOK_UP_REF = re.compile(r"^(cs|pi)_[A-Za-z0-9_]{1,200}$")


def looked_up(payment_id: UUID, ref: str, session: Any, intent: Any, now: datetime) -> Event | None:
    """What a Checkout Session (or None, for an autopay's payment) and its PaymentIntent say of a
    payment, as its report would have: expired, paid with Stripe's fee, failed, or None while the
    bank hasn't said. A paid one is dated by its balance transaction (NOT VERIFIED: that Stripe
    writes it when an ACH payment succeeds, not when it starts), never after `now`; the others
    by `now`. Nothing is read of an object that isn't this payment's."""
    if payment_of(session, intent) != payment_id:
        return None
    event_id = f"look-up/{ref}"
    if isinstance(session, dict) and session.get("status") == "expired":
        return Event(payment_id, "expired", event_id, moment(session.get("expires_at"), now))
    if not isinstance(intent, dict):
        return None  # the tenant hasn't paid on the session yet
    status = intent.get("status")
    if status == "succeeded":
        try:
            balance = intent["latest_charge"]["balance_transaction"]
            fee = (Decimal(int(balance["fee"])) / 100).quantize(CENT)
        except (KeyError, TypeError, ValueError) as failed:
            raise PartnerFailed(f"Stripe's payment came without its fee: {failed}") from None
        return Event(payment_id, "paid", event_id, moment(balance.get("created"), now), fee)
    if status == "canceled" or (
        status == "requires_payment_method" and intent.get("last_payment_error")
    ):
        return Event(payment_id, "failed", event_id, now)
    return None  # processing, or waiting on the tenant


def moment(stamp: Any, now: datetime) -> datetime:
    """A Stripe timestamp (seconds) as a moment, never after `now`; `now` when there is none."""
    try:
        return min(datetime.fromtimestamp(int(stamp), UTC), now)
    except (TypeError, ValueError, OverflowError, OSError):
        return now


def payment_of(subject: Any, intent: Any) -> UUID | None:
    """The PMS's own id of the payment a report is about: on the session, or on its payment."""
    found = None
    if isinstance(subject, dict):
        found = subject.get("client_reference_id") or (subject.get("metadata") or {}).get(
            "payment_id"
        )
    if found is None and isinstance(intent, dict):
        found = (intent.get("metadata") or {}).get("payment_id")
    try:
        return UUID(str(found)) if found else None
    except ValueError:
        return None


def verify_signature(
    body: bytes, header: str, secret: str, now: float | None = None, tolerance: int = 300
) -> None:
    """Refuses a report Stripe didn't sign with this endpoint's secret, or signed more than
    `tolerance` seconds ago: Stripe-Signature carries t=<when> and v1=<HMAC-SHA256 of
    "<when>.<body>">, maybe more than one v1 while a secret is being rolled."""
    parts = [part.split("=", 1) for part in header.split(",") if "=" in part]
    stamps = [value for name, value in parts if name.strip() == "t"]
    signatures = [value for name, value in parts if name.strip() == "v1"]
    if len(stamps) != 1 or not stamps[0].isdigit() or not signatures:
        raise NotTheirs("the report has no Stripe signature")
    signed = f"{stamps[0]}.".encode() + body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, s.strip()) for s in signatures):
        raise NotTheirs("the report's signature isn't this endpoint's")
    drift = int((time.time() if now is None else now) - int(stamps[0]))
    if abs(drift) > tolerance:
        raise SignedTooLongAgo("the report was signed too long ago", drift)


class NoPartner(Exception):
    """A partner was named that isn't one, or without what it needs."""


def partner_named(name: str, environ: Mapping[str, str]) -> Partner | None:
    """The partner called `name` ("fake" or "stripe"), or None for an empty name: none."""
    chosen = name.strip()
    if not chosen:
        return None
    if chosen == "fake":
        return FakePartner()
    if chosen == "stripe":
        return StripePartner(
            environ.get("PMS_STRIPE_SECRET_KEY", ""), environ.get("PMS_STRIPE_WEBHOOK_SECRET", "")
        )
    raise NoPartner(f"no payments partner called {chosen!r}; known: fake, stripe")


# --- a company's own keys ---------------------------------------------------------------------

# A Stripe secret key (or a restricted key) and a webhook's signing secret, as Stripe writes them
# (NOT VERIFIED against a live account). Nothing else is ever stored.
SECRET_KEY = re.compile(r"^(sk|rk)_(test|live)_[A-Za-z0-9]{16,300}$")
WEBHOOK_SECRET = re.compile(r"^whsec_[A-Za-z0-9+/=]{16,300}$")

LATEST_KEYS = (
    "SELECT id, secret_key_sealed, webhook_secret_sealed FROM trust_payment_keys"
    " WHERE pmc_id = %s ORDER BY created_at DESC, id DESC LIMIT 1"
)
EVERY_KEYS = (
    "SELECT id, secret_key_sealed, webhook_secret_sealed FROM trust_payment_keys"
    " WHERE pmc_id = %s AND secret_key_sealed IS NOT NULL ORDER BY created_at DESC, id DESC"
)


class BadKeys(ValueError):
    """Keys that aren't a Stripe secret key and a webhook signing secret."""


def check_keys(secret_key: str, webhook_secret: str) -> tuple[Literal["test", "live"], str]:
    """Whether the keys look like Stripe's: their mode (test or live) and the secret key's last
    four, the only parts ever shown. It never puts either key in what it raises."""
    found = SECRET_KEY.match(secret_key)
    if found is None:
        raise BadKeys("That isn't a Stripe secret key. It starts with sk_live_ or sk_test_.")
    if WEBHOOK_SECRET.match(webhook_secret) is None:
        raise BadKeys("That isn't a webhook signing secret. It starts with whsec_.")
    mode: Literal["test", "live"] = "live" if found.group(2) == "live" else "test"
    return mode, secret_key[-4:]


def seal_keys(row: UUID, secret_key: str, webhook_secret: str, key: bytes) -> tuple[bytes, bytes]:
    """Each sealed with the row's id and what it is bound in, so neither opens in another row or
    in the other's place."""
    return (
        sealed.seal(secret_key, f"{row}:secret key", key),
        sealed.seal(webhook_secret, f"{row}:webhook secret", key),
    )


# A company's operating trust bank accounts, oldest first: each Stripe account pays out to one.
OPERATING_BANKS = (
    "SELECT id FROM trust_bank_accounts WHERE pmc_id = %s AND kind = 'operating'"
    " ORDER BY created_at, id"
)
# The trust bank account an admin chose for the company's Stripe keys to pay out to (P-034).
KEYS_BANK = (
    "SELECT bank_account_id FROM trust_payment_key_banks WHERE pmc_id = %s"
    " ORDER BY created_at DESC, id DESC LIMIT 1"
)

# Why a trust bank account takes no payment online, in a word the portals show as "off": no
# Stripe account takes its payments (Connect has none for it, or the company's Stripe keys pay out
# to another), or Stripe pays out to another bank account than it (docs/edge-cases.md P-034,
# P-169). "off": nothing takes payments online at all.
BankWhy = Literal["off", "no stripe account", "payout bank doesn't match"]


def operating_banks(conn: psycopg.Connection[Any], pmc_id: UUID) -> list[UUID]:
    return [row[0] for row in conn.execute(OPERATING_BANKS, (pmc_id,)).fetchall()]


def keys_bank(conn: psycopg.Connection[Any], pmc_id: UUID) -> UUID | None:
    """The trust bank account one Stripe account's keys (the company's own, or the server's) pay
    out to: the company's only operating account, else the one an admin chose; None when it has
    several and chose none."""
    banks = operating_banks(conn, pmc_id)
    if len(banks) == 1:
        return banks[0]
    row = conn.execute(KEYS_BANK, (pmc_id,)).fetchone()
    return None if row is None or row[0] not in banks else UUID(str(row[0]))


def many_companies(conn: psycopg.Connection[Any]) -> bool:
    """Whether the database holds more than one company."""
    row = conn.execute("SELECT count(*) FROM (SELECT 1 FROM trust_pmcs LIMIT 2) AS two").fetchone()
    return row is not None and row[0] > 1


class Resolver:
    """Which partner takes a company's payments: its own Stripe account once an admin entered its
    keys, else the server's partner (PMS_PAYMENTS), else none. A company with keys of its own that
    don't open here (the server lost its PMS_DATA_KEY, or another server's) takes no payment
    online: it never falls back to the server's account, which isn't where its money goes.

    The server's own keys are one Stripe account, paying out to one company's trust account, so a
    real partner of the server's serves only a server holding one company (`server_for`): on a
    server with more, a company without keys of its own would take its tenants' rent into another
    company's account, so it takes none online until it enters its own. The fake partner, which
    moves no money, serves any."""

    def __init__(
        self, server: Partner | None, environ: Mapping[str, str] = os.environ, live: bool = False
    ) -> None:
        self.server = server
        self._environ = environ
        # A live server (deployment.is_live) takes no payment under a company's test keys: they
        # would be booked as real money (docs/edge-cases.md P-048).
        self.live = live

    @classmethod
    def of(cls, partner: Partner | Resolver | None) -> Resolver:
        return partner if isinstance(partner, Resolver) else cls(partner)

    def own(self, conn: psycopg.Connection[Any], pmc_id: UUID) -> Literal[False] | Partner | None:
        """The company's own partner; None when it has none (it uses the server's); False when
        it has keys that don't open here."""
        row = conn.execute(LATEST_KEYS, (pmc_id,)).fetchone()
        if row is None or row[1] is None:
            return None
        return self._opened(pmc_id, row) or False

    def every_own(self, conn: psycopg.Connection[Any], pmc_id: UUID) -> list[Partner]:
        """Each set of keys the company ever entered that opens here, newest first: a report
        about a payment started under keys since changed or taken away still lands, signed with
        the secret it was started under."""
        rows = conn.execute(EVERY_KEYS, (pmc_id,)).fetchall()
        return [partner for row in rows if (partner := self._opened(pmc_id, row)) is not None]

    def _opened(self, pmc_id: UUID, row: Any) -> Partner | None:
        try:
            key = sealed.key_from(self._environ, "payments keys")
            secret = sealed.unseal(bytes(row[1]), f"{row[0]}:secret key", key)
            webhook = sealed.unseal(bytes(row[2]), f"{row[0]}:webhook secret", key)
        except (sealed.NoKey, sealed.Unreadable) as failed:
            log.error("company %s's payments keys don't open on this server: %s", pmc_id, failed)
            return None
        partner = StripePartner(secret, webhook)
        if self.live and not partner.live:
            log.error("company %s's payments keys are test keys on a live server: unused", pmc_id)
            return None
        return partner

    def server_for(self, conn: psycopg.Connection[Any]) -> Partner | None:
        """The server's partner, where it may take a company's payments: the fake one always, a
        real one only on a server holding one company."""
        if self.server is None or self.server.name == "fake":
            return self.server
        return None if many_companies(conn) else self.server

    def keys_partner(self, conn: psycopg.Connection[Any], pmc_id: UUID) -> Partner | None:
        """The company's own keys, else the server's partner where it serves the company."""
        own = self.own(conn, pmc_id)
        if own is False:
            return None
        return own if own is not None else self.server_for(conn)

    def for_pmc(self, conn: psycopg.Connection[Any], pmc_id: UUID) -> Partner | None:
        """Whether, and through what, the company takes any payment online: what Settings shows.
        Each payment goes through its trust bank account's partner (`for_bank`)."""
        return self.keys_partner(conn, pmc_id)

    def for_bank(
        self, conn: psycopg.Connection[Any], pmc_id: UUID, bank_id: UUID | None
    ) -> Partner | None:
        """The partner taking the payments whose money goes to a trust bank account. One Stripe
        account pays out to one bank account, so keys (the company's own, or the server's) take
        only the payments of the bank account they pay out to (`keys_bank`); the fake partner,
        which moves no money, takes any."""
        partner = self.keys_partner(conn, pmc_id)
        if partner is None or partner.name == "fake":
            return partner
        return partner if bank_id is not None and keys_bank(conn, pmc_id) == bank_id else None

    def why_bank(
        self, conn: psycopg.Connection[Any], pmc_id: UUID, bank_id: UUID | None
    ) -> BankWhy | None:
        """Why the bank account's payments take none online, or None when they do."""
        if self.for_bank(conn, pmc_id, bank_id) is not None:
            return None
        return "off" if self.keys_partner(conn, pmc_id) is None else "no stripe account"

    def name_for(self, conn: psycopg.Connection[Any], pmc_id: UUID) -> str | None:
        partner = self.for_pmc(conn, pmc_id)
        return None if partner is None else partner.name
