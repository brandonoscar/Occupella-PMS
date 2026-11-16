"""Refunds of payments that came in online (migration 20261116000100; the founder, 2026-11-15, for
commercial-real-estate customers: refunds happen in Occupella, never in Stripe's dashboard).

- Staff refund a tenant's payment online (the lease's payments, a ledger line's payment) or an
  owner's (their Financials), all or part, never more than is left to refund: the PMS asks the
  payments partner to refund it through the keys or connected account the payment went through
  (`payments.Refunds`; Stripe's POST /v1/refunds under a retry key made from the request id), and
  records the request (`trust_refunds`: who, the request id, the amount). Asking takes the
  disburse role and, once the trust bank account has its broker on file, a signer of it (the
  table's triggers), as any payout does.
- The books move only when the partner says the refund succeeded (`trust_refund_outcomes`): at
  once (the fake partner, a card refund), or by its report (refund.*, charge.refunded) or the
  nightly look-up (src/pms/look_ups.py) for one it sent no word of; exactly once per refund, its
  posting under 'refund/<id>'. One it says failed is kept as failed and moves nothing.
- A tenant's refund gives the money back through the cash of the trust bank account that took it
  (rent.take_back): the prepaid rent the payment held, then what it paid of the lease's charges
  (the most recent first, or those staff chose), so those are owed again, then the payment's
  prepaid rent used since; the processing fee the tenant paid comes last, out of the company's fee
  account, where it went. No NSF fee. An owner's account it would take below zero is refused in
  words, unless staff had the company cover the shortfall (trust_cover_take_back; M-060).
- An owner's refund comes back out of their property account; refused in words when the account
  can't cover it: the company never covers an owner's own money.
- A refund made in Stripe's dashboard all the same (P-028) is recorded and booked the same way
  when Stripe reports it, once.
- What the books can't take when a refund succeeds waits on Banking with the payments online:
  an owner short (Cover the shortfall, or Try again), or the company's fee account short of the
  tenant's fee (the company's deposit).

The money never passes through the PMS, and the AI never moves it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID, uuid5

import psycopg
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from pms import connect, notices, payments
from pms.api import online_payments as op
from pms.api import outbox, owner_payments, rent
from pms.api.deps import Conn, Staff, refusal

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/payments/refunds")

ZERO = Decimal(0)
Amount = Annotated[Decimal, Field(gt=0, le=Decimal("101000"), decimal_places=2)]
Status = Literal["pending", "succeeded", "failed"]
NOT_IN_BOOKS = "this payment isn't in the books yet: refund it once it is"
SEND_AGAIN = (
    "this payment isn't paid in the books yet, so it can't be refunded: send this again later"
)


def refund_key(refund: UUID) -> str:
    return f"refund/{refund}"


def fee_key(refund: UUID) -> str:
    return f"refund-fee/{refund}"


def owner_refund_key(refund: UUID) -> str:
    return f"owner-refund/{refund}"


def cover_key(request_id: UUID) -> str:
    return f"refund cover/{request_id}"


# --- a payment online, a tenant's or an owner's ----------------------------------------------


@dataclass(frozen=True)
class Payment:
    id: UUID
    pmc_id: UUID
    partner: str
    # The partner's reference of it: its Checkout Session, or an autopay's PaymentIntent.
    ref: str
    # What its payer paid: a tenant's payment with the processing fee they paid on top.
    total: Decimal
    tenant: op.Row | None
    owner: owner_payments.Row | None

    @property
    def key(self) -> str:
        return op.payment_key(self.id)


REF = """
SELECT coalesce((SELECT s.partner_ref FROM trust_autopay_submissions AS s
                 WHERE s.payment_id = %(id)s), %(ref)s)
"""


def payment_of(conn: psycopg.Connection[Any], payment_id: UUID) -> Payment | None:
    tenant = op.row_of(conn, payment_id)
    if tenant is not None:
        found = conn.execute(REF, {"id": payment_id, "ref": tenant.partner_ref}).fetchone()
        assert found is not None
        total = tenant.amount + tenant.tenant_fee
        return Payment(tenant.id, tenant.pmc_id, tenant.partner, found[0], total, tenant, None)
    owner = owner_payments.row_of(conn, payment_id)
    if owner is None:
        return None
    return Payment(
        owner.id, owner.pmc_id, owner.partner, owner.partner_ref, owner.amount, None, owner
    )


def lock(conn: psycopg.Connection[Any], payment: Payment) -> None:
    """A payment's lock, the one its reports and rent work take: a refund, a report about it
    and the lease's rent work wait for each other."""
    if payment.tenant is not None:
        rent.lock_lease(conn, payment.tenant.lease_id)
    else:
        owner_payments.lock(conn, payment.id)


def in_books(conn: psycopg.Connection[Any], payment: Payment) -> bool:
    if payment.owner is not None:
        return owner_payments.contributed(conn, payment.owner)
    return op.posted(conn, payment.pmc_id, payment.key)


EVENTS = {"tenant": "trust_online_payment_events", "owner": "trust_owner_online_payment_events"}


def returned(conn: psycopg.Connection[Any], payment: Payment) -> Decimal:
    """What came back of the payment: all of it, or a dispute's part (P-167)."""
    table = EVENTS["tenant" if payment.tenant is not None else "owner"]
    found = conn.execute(
        f"SELECT coalesce(returned_amount, %s) FROM {table}"  # noqa: S608 (a constant's)
        " WHERE payment_id = %s AND kind = 'returned'",
        (payment.total, payment.id),
    ).fetchone()
    return ZERO if found is None else Decimal(found[0])


@dataclass(frozen=True)
class Refund:
    id: UUID
    amount: Decimal
    partner_refund: str
    charges: list[UUID]
    cover_shortfall: bool
    recorded_by: UUID | None
    created_at: datetime
    outcome: str | None
    outcome_at: datetime | None


REFUNDS = """
SELECT r.id, r.amount, r.partner_refund, r.charges, r.cover_shortfall, r.recorded_by,
       r.created_at, o.outcome, o.happened_at
FROM trust_refunds AS r
LEFT JOIN trust_refund_outcomes AS o ON o.refund_id = r.id
WHERE %s IN (r.online_payment_id, r.owner_payment_id)
ORDER BY r.created_at, r.id
"""


def refunds_of(conn: psycopg.Connection[Any], payment_id: UUID) -> list[Refund]:
    return [Refund(*row) for row in conn.execute(REFUNDS, (payment_id,)).fetchall()]


def left_to_refund(conn: psycopg.Connection[Any], payment: Payment) -> Decimal:
    """What is left to refund of a payment: what its payer paid, less what came back and its
    refunds not failed."""
    asked = sum((r.amount for r in refunds_of(conn, payment.id) if r.outcome != "failed"), ZERO)
    return max(payment.total - returned(conn, payment) - asked, ZERO)


def status_of(refund: Refund) -> Status:
    return "pending" if refund.outcome is None else refund.outcome  # type: ignore[return-value]


# --- booking a refund the partner says succeeded -----------------------------------------------


def rent_part(conn: psycopg.Connection[Any], payment: Payment, amount: Decimal) -> Decimal:
    """Of a tenant's refund, what comes off the payment itself; the rest is the processing fee the
    tenant paid, which comes back last."""
    assert payment.tenant is not None
    given = rent.given_back(conn, payment.pmc_id, payment.key)
    return min(amount, max(payment.tenant.amount - given, ZERO))


@contextmanager
def as_staff(conn: psycopg.Connection[Any], staff: UUID | None) -> Iterator[None]:
    """Names `staff` (the one who asked for a refund and its cover) to the books for a cover a
    report or a look-up books later, naming nobody; whoever is named already stays named."""
    named = conn.execute("SELECT current_setting('trust.staff_id', true)").fetchone()
    if staff is None or (named is not None and named[0]):
        yield
        return
    conn.execute("SELECT set_config('trust.staff_id', %s, true)", (str(staff),))
    try:
        yield
    finally:
        conn.execute("SELECT set_config('trust.staff_id', '', true)")


def book_tenant(
    conn: psycopg.Connection[Any],
    payment: Payment,
    refund: Refund,
    day: date,
    cover: str | None = None,
) -> None:
    """A tenant's refund in the books (rent.take_back), then its processing-fee part out of the
    company's fee account; a refusal (an owner short, the company's account short) raises."""
    row = payment.tenant
    assert row is not None
    key = refund_key(refund.id)
    part = rent_part(conn, payment, refund.amount) if not op.posted(conn, row.pmc_id, key) else None
    if part is not None and part > 0:
        with as_staff(conn, refund.recorded_by if refund.cover_shortfall else None):
            rent.take_back(
                conn,
                row.pmc_id,
                payment.key,
                part,
                op.open_day(conn, row, day),
                key,
                "payment refunded",
                "Refund of a payment online",
                refund.charges,
                cover or (cover_key(refund.id) if refund.cover_shortfall else None),
            )


def fee_part(conn: psycopg.Connection[Any], payment: Payment, refund: Refund) -> Decimal:
    """What of a refund is the processing fee the tenant paid: what its main posting didn't."""
    moved = conn.execute(
        "SELECT coalesce(sum(t.amount), 0) FROM pgledger_transfers AS t"
        " JOIN trust_ledger_accounts AS c ON c.ledger_account_id = t.to_account_id"
        " WHERE t.metadata ->> 'key' = %s AND c.kind = 'bank_cash'",
        (refund_key(refund.id),),
    ).fetchone()
    assert moved is not None
    return refund.amount - Decimal(moved[0])


def settle_tenant(conn: psycopg.Connection[Any], row: op.Row, on: date | None = None) -> None:
    """Each refund of a tenant's payment that succeeded and isn't in the books yet, as far as the
    books take it now (online_payments.settle calls it last): what it gives back, then the
    tenant's fee part, once the payment itself is (its settle asks that first). Safe to run
    again: each posting has its own key."""
    payment = payment_of(conn, row.id)
    assert payment is not None
    for refund in refunds_of(conn, row.id):
        if refund.outcome != "succeeded" or refund.outcome_at is None:
            continue
        day = op.day_of(conn, row.pmc_id, refund.outcome_at)
        if op.posted(conn, row.pmc_id, refund_key(refund.id)) or op.attempt(
            conn, lambda r=refund, d=day: book_tenant(conn, payment, r, d)
        ):
            op.from_company(
                conn,
                row,
                fee_key(refund.id),
                fee_part(conn, payment, refund),
                on or day,
                "Processing fee refunded",
            )


def book_owner(conn: psycopg.Connection[Any], payment: Payment, refund: Refund, day: date) -> None:
    """An owner's refund out of their property account through its cash."""
    row = payment.owner
    assert row is not None
    key = owner_refund_key(refund.id)
    bank = owner_payments.where(conn, row.account).bank
    rent.post(
        conn,
        row.pmc_id,
        key,
        [(row.account, rent.cash_of(conn, bank), refund.amount)],
        owner_payments.open_day(conn, bank, day),
        {
            "key": key,
            "kind": "owner payment refunded",
            "payment_key": owner_payments.contribution_key(row.id),
            "memo": "Paid online by bank; refunded",
        },
    )


def settle_owner(
    conn: psycopg.Connection[Any], row: owner_payments.Row, on: date | None = None
) -> None:
    """Each refund of an owner's payment that succeeded and isn't in the books yet (their
    payment's settle calls it last, once the payment is their contribution)."""
    payment = payment_of(conn, row.id)
    assert payment is not None
    for refund in refunds_of(conn, row.id):
        if refund.outcome == "succeeded" and refund.outcome_at is not None:
            day = op.day_of(conn, row.pmc_id, refund.outcome_at)
            if not op.posted(conn, row.pmc_id, owner_refund_key(refund.id)):
                op.attempt(conn, lambda r=refund, d=day: book_owner(conn, payment, r, d))


def settle(conn: psycopg.Connection[Any], payment: Payment, on: date | None = None) -> None:
    if payment.tenant is not None:
        op.settle(conn, payment.tenant, on)
    else:
        assert payment.owner is not None
        owner_payments.settle(conn, payment.owner, on)


# --- what the partner says of a refund -------------------------------------------------------


def record_outcome(conn: psycopg.Connection[Any], refund: UUID, pmc_id: UUID, said: Any) -> None:
    if said.status == "pending":
        return
    conn.execute(
        "INSERT INTO trust_refund_outcomes (pmc_id, refund_id, outcome, partner_event,"
        " happened_at) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (refund_id) DO NOTHING",
        (pmc_id, refund, said.status, said.event_id, said.happened_at),
    )


def tell_tenant(
    conn: psycopg.Connection[Any], payment: Payment, refund: UUID, amount: Decimal
) -> None:
    """The tenant's email that a refund is on its way, while the server sends email."""
    if payment.tenant is None or not outbox.SENDING.get():
        return
    received = conn.execute(
        "SELECT min(event_at) FROM pgledger_transfers WHERE metadata ->> 'key' = %s",
        (payment.key,),
    ).fetchone()
    on = (
        received[0].astimezone(UTC).date()
        if received and received[0]
        else rent.today(conn, payment.pmc_id)
    )
    notices.write_refund_notices(
        conn, payment.pmc_id, payment.tenant.lease_id, refund, amount, payment.total, on
    )


def find(conn: psycopg.Connection[Any], pmc_id: UUID, said: payments.Refund) -> UUID | None:
    found = conn.execute(
        "SELECT id FROM trust_refunds WHERE pmc_id = %s AND (partner_refund = %s OR id = %s)",
        (pmc_id, said.ref, said.refund_id),
    ).fetchone()
    return None if found is None else UUID(str(found[0]))


def record(
    conn: psycopg.Connection[Any],
    said: payments.Refund,
    partner: str,
    pmc_id: UUID | None = None,
) -> bool:
    """Records the partner's report of a refund of a payment it took, and books it once it
    succeeded. A refund the PMS didn't ask for (made in Stripe's dashboard, P-028) is recorded as
    one, naming nobody. False when the payment isn't one this partner took (or, with `pmc_id`,
    not that company's). A refund of a payment not paid in the books yet is refused for now (409),
    so the partner sends it again."""
    payment = payment_of(conn, said.payment_id)
    if payment is None or payment.partner != partner:
        return False
    if pmc_id is not None and payment.pmc_id != pmc_id:
        return False
    lock(conn, payment)
    refund = find(conn, payment.pmc_id, said)
    if refund is None:
        try:
            with conn.transaction():
                made = conn.execute(
                    "INSERT INTO trust_refunds (pmc_id, online_payment_id, owner_payment_id,"
                    " amount, partner_refund) VALUES (%s, %s, %s, %s, %s) RETURNING id",
                    (
                        payment.pmc_id,
                        payment.id if payment.tenant is not None else None,
                        payment.id if payment.owner is not None else None,
                        said.amount,
                        said.ref,
                    ),
                ).fetchone()
        except psycopg.errors.CheckViolation as refused:
            if "is not paid" in str(refused):
                raise HTTPException(409, SEND_AGAIN) from None
            # More than is left to refund: the books never give back more than came in.
            log.error("a refund of payment %s can't be recorded: %s", payment.id, refused)
            return True
        assert made is not None
        refund = UUID(str(made[0]))
        tell_tenant(conn, payment, refund, said.amount)
    record_outcome(conn, refund, payment.pmc_id, said)
    settle(conn, payment)
    return True


# --- staff refund a payment --------------------------------------------------------------------


def partners_for(
    resolver: payments.Resolver, conn: psycopg.Connection[Any], payment: Payment
) -> list[Any]:
    """Who may refund a payment: the partner it went through, as it went through it. Through
    Connect, the connected account it started on; through Stripe keys, each set of the company's
    keys that opens here (newest first), then the server's; the fake partner, itself."""
    if payment.partner in connect.PARTNERS:
        platform = connect.platform_of(resolver)
        found = conn.execute(
            "SELECT account_id FROM trust_connected_payments"
            " WHERE online_payment_id = %s OR owner_payment_id = %s",
            (payment.id, payment.id),
        ).fetchone()
        if platform is None or platform.name != payment.partner or found is None:
            return []
        return [platform.bound(str(found[0]), conn)]
    chosen: list[Any] = [*resolver.every_own(conn, payment.pmc_id), resolver.server_for(conn)]
    return [p for p in chosen if isinstance(p, payments.Refunds) and p.name == payment.partner]


def ask(
    partners: list[Any], payment: Payment, amount: Decimal, refund: UUID, key: str
) -> payments.Refund:
    """The refund from the first partner that holds the payment; 502 when none answered."""
    for partner in partners:
        try:
            said: payments.Refund = partner.refund(payment.id, payment.ref, amount, refund, key)
            return said
        except payments.PartnerFailed as failed:
            # Another account's payment (404), or the partner down: the next set of keys.
            log.warning("refunding payment %s: %s", payment.id, failed)
    raise HTTPException(502, op.PARTNER_DOWN)


class NewRefund(BaseModel):
    payment_id: UUID
    amount: Amount
    request_id: UUID
    # The charges whose payment comes back first, in that order (a tenant's payment).
    charges: list[UUID] = Field(default_factory=list, max_length=50)
    # The company covers what an owner's account is short (a tenant's payment; M-060).
    cover_shortfall: bool = False


class RefundView(BaseModel):
    id: UUID
    payment_id: UUID
    amount: str
    status: Status
    # Whether it is in the books: they move only once the partner says it succeeded.
    booked: bool


def view_of(conn: psycopg.Connection[Any], payment: Payment, refund: UUID) -> RefundView:
    found = next(r for r in refunds_of(conn, payment.id) if r.id == refund)
    key = owner_refund_key(refund) if payment.owner is not None else refund_key(refund)
    return RefundView(
        id=refund,
        payment_id=payment.id,
        amount=rent.cents(found.amount),
        status=status_of(found),
        booked=op.posted(conn, payment.pmc_id, key),
    )


def refuse(conn: psycopg.Connection[Any], payment: Payment, body: NewRefund) -> None:
    """Refuses in words a refund the books couldn't take now: more than is left, an owner's
    account (or the company's fee account) short of what it gives back."""
    left = left_to_refund(conn, payment)
    if body.amount > left:
        raise HTTPException(
            409,
            f"only ${left:,.2f} of this payment is left to refund; ${body.amount:,.2f} is more",
        )
    if payment.owner is not None:
        if body.charges or body.cover_shortfall:
            raise HTTPException(422, "an owner's payment comes back out of their account alone")
        held = op.held(conn, payment.owner.account)
        if held < body.amount:
            raise HTTPException(
                409,
                f"the owner's account holds ${held:,.2f}, so ${body.amount:,.2f} can't come back"
                " out of it; the company doesn't cover an owner's own money",
            )
        return
    paid = {
        charge
        for (charge,) in conn.execute(
            "SELECT cp.charge_id FROM trust_charge_payments AS cp"
            " JOIN pgledger_transfers AS t ON t.id = cp.transfer_id"
            " WHERE t.metadata ->> 'key' = %s",
            (payment.key,),
        ).fetchall()
    }
    if any(charge not in paid for charge in body.charges) or len(set(body.charges)) < len(
        body.charges
    ):
        raise HTTPException(422, "choose each charge once, among those this payment paid")
    part = rent_part(conn, payment, body.amount)
    try:
        plan = rent.plan_take_back(conn, payment.pmc_id, payment.key, part, body.charges)
    except rent.CannotTakeBack as cannot:
        raise HTTPException(409, cannot.words) from None
    takes = plan.takes()
    short = rent.owners_short(conn, takes)
    if short > 0 and not body.cover_shortfall:
        raise HTTPException(409, rent.short_words(short))
    bank = op.bank_of(conn, payment.tenant, rent.today(conn, payment.pmc_id))  # type: ignore[arg-type]
    company = op.company_account(conn, payment.pmc_id, bank)
    owes = takes.get(company, ZERO) + (body.amount - part)
    if owes > op.held(conn, company):
        raise HTTPException(
            409,
            f"the company's fee account here holds ${op.held(conn, company):,.2f}; this refund"
            f" takes ${owes:,.2f} from it (fees the company keeps, the processing fee): record"
            " the company's deposit first",
        )


class NotYet(Exception):
    """A refund's row tried before the partner is asked, then undone."""


def key(body: NewRefund) -> str:
    """The partner's retry key of a refund: the same request asked twice is one refund."""
    return f"refund-{body.request_id}"


@router.post("", status_code=201)
def refund_payment(session: Staff, conn: Conn, request: Request, body: NewRefund) -> RefundView:
    """Staff refund a payment online, all or part: the partner is asked to refund it through the
    keys or account the payment went through, and the books move once it says it succeeded (at
    once, for the fake partner). The same request id again returns the refund asked then."""
    payment = payment_of(conn, body.payment_id)
    if payment is None or payment.pmc_id != session.pmc_id:
        raise HTTPException(404, "no such payment online")
    lock(conn, payment)
    earlier = conn.execute(
        "SELECT id, coalesce(online_payment_id, owner_payment_id), amount FROM trust_refunds"
        " WHERE pmc_id = %s AND request_id = %s",
        (session.pmc_id, body.request_id),
    ).fetchone()
    if earlier is not None:
        if (earlier[1], Decimal(earlier[2])) != (payment.id, body.amount):
            raise HTTPException(409, "this request id was used for another refund")
        return view_of(conn, payment, UUID(str(earlier[0])))
    if not in_books(conn, payment):
        raise HTTPException(409, NOT_IN_BOOKS)
    refuse(conn, payment, body)
    refund = uuid5(body.request_id, f"refund of {payment.id}")

    def asked(partner_refund: str) -> None:
        conn.execute(
            "INSERT INTO trust_refunds (id, pmc_id, online_payment_id, owner_payment_id,"
            " amount, partner_refund, request_id, charges, cover_shortfall)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                refund,
                payment.pmc_id,
                payment.id if payment.tenant is not None else None,
                payment.id if payment.owner is not None else None,
                body.amount,
                partner_refund,
                body.request_id,
                body.charges,
                body.cover_shortfall,
            ),
        )

    # The table's own checks first (the disburse role, a signer of the trust bank account, never
    # more than was paid), before the partner moves anything: the row tried, then undone.
    try:
        with conn.transaction():
            asked("not asked yet")
            raise NotYet
    except NotYet:
        pass
    except psycopg.errors.CheckViolation as refused:
        raise HTTPException(409, refusal(refused)) from None
    partners = partners_for(op.resolver_of(request), conn, payment)
    said = ask(partners, payment, body.amount, refund, key(body))
    if said.status == "failed":
        raise HTTPException(502, "the payments partner refused the refund: nothing moved")
    asked(said.ref)
    tell_tenant(conn, payment, refund, body.amount)
    record_outcome(conn, refund, payment.pmc_id, said)
    settle(conn, payment)
    return view_of(conn, payment, refund)


# --- staff: what waits for them ----------------------------------------------------------------


def waiting(conn: psycopg.Connection[Any], pmc_id: UUID) -> list[op.Waiting]:
    """Refunds that succeeded and aren't all in the books yet, as Banking lists them with the
    payments online waiting: what an owner's account is short of (the company may cover it), or
    the tenant's fee the company's fee account can't give back yet."""
    items: list[op.Waiting] = []
    rows = conn.execute(
        "SELECT r.id, coalesce(r.online_payment_id, r.owner_payment_id) FROM trust_refunds AS r"
        " JOIN trust_refund_outcomes AS o ON o.refund_id = r.id AND o.outcome = 'succeeded'"
        " WHERE r.pmc_id = %s ORDER BY o.happened_at, r.id",
        (pmc_id,),
    ).fetchall()
    for refund_id, payment_id in rows:
        payment = payment_of(conn, payment_id)
        assert payment is not None
        if not in_books(conn, payment):
            continue  # the payment waits first, listed as one
        refund = next(r for r in refunds_of(conn, payment_id) if r.id == refund_id)
        what: list[tuple[Literal["refund", "refund fee"], Decimal | None]] = []
        short: str | None = None
        cannot: rent.CannotTakeBack | None = None
        if payment.owner is not None:
            if op.posted(conn, pmc_id, owner_refund_key(refund_id)):
                continue
            place = owner_payments.where(conn, payment.owner.account)
            bank, lease_id, owner_id, memo = place.bank, None, place.owner_id, place.memo
            what.append(("refund", None))
        else:
            row = payment.tenant
            assert row is not None
            bank = op.bank_of(conn, row, rent.today(conn, pmc_id))
            lease_id, owner_id, memo = row.lease_id, None, rent.lease_memo(conn, row.lease_id)
            if not op.posted(conn, pmc_id, refund_key(refund_id)):
                what.append(("refund", None))
                short = owner_short(conn, payment, refund)
                cannot = cannot_book(conn, payment, refund)
            elif fee_part(conn, payment, refund) > 0 and not op.posted(
                conn, pmc_id, fee_key(refund_id)
            ):
                what.append(("refund fee", fee_part(conn, payment, refund)))
        holds = rent.cents(op.held(conn, op.company_account(conn, pmc_id, bank)))
        items += [
            op.Waiting(
                payment_id=payment.id,
                refund_id=refund_id,
                lease_id=lease_id,
                owner_id=owner_id,
                memo=memo,
                amount=rent.cents(refund.amount),
                what=kind,
                company_owes=None if owes is None else rent.cents(owes),
                bank_account_id=bank,
                company_holds=holds,
                owner_short=short,
                books_hold=None if cannot is None else rent.cents(cannot.left),
            )
            for kind, owes in what
        ]
    return items


def plan_of(conn: psycopg.Connection[Any], payment: Payment, refund: Refund) -> rent.TakeBackPlan:
    """How a tenant's refund would come back out of the books now (rent.plan_take_back), or
    CannotTakeBack when they hold less of the payment than it gives back."""
    return rent.plan_take_back(
        conn, payment.pmc_id, payment.key, rent_part(conn, payment, refund.amount), refund.charges
    )


def owner_short(conn: psycopg.Connection[Any], payment: Payment, refund: Refund) -> str | None:
    """What the owners' accounts would be short if a tenant's refund were booked now."""
    try:
        plan = plan_of(conn, payment, refund)
    except rent.CannotTakeBack:
        return None
    short = rent.owners_short(conn, plan.takes())
    return rent.cents(short) if short > 0 else None


def cannot_refund(conn: psycopg.Connection[Any], row: op.Row) -> rent.CannotTakeBack | None:
    """Why the first refund of a tenant's payment that succeeded and waits can't be booked at all
    now: the books hold less of the payment than it gives back, its prepaid rent given back at
    move-out since (docs/edge-cases.md P-181). Nothing covers that: None when it can be, or none
    waits."""
    refund = waiting_refund(conn, row.id)
    if refund is None:
        return None
    payment = payment_of(conn, row.id)
    assert payment is not None
    return cannot_book(conn, payment, refund)


def cannot_book(
    conn: psycopg.Connection[Any], payment: Payment, refund: Refund
) -> rent.CannotTakeBack | None:
    """Why a tenant's refund can't be booked at all now (CannotTakeBack), or None."""
    try:
        plan_of(conn, payment, refund)
    except rent.CannotTakeBack as cannot:
        return cannot
    return None


def waiting_refund(conn: psycopg.Connection[Any], payment_id: UUID) -> Refund | None:
    """A tenant's payment's first refund that succeeded and isn't in the books yet."""
    for refund in refunds_of(conn, payment_id):
        if refund.outcome == "succeeded" and not op.posted(
            conn, refund_pmc(conn, refund.id), refund_key(refund.id)
        ):
            return refund
    return None


def refund_pmc(conn: psycopg.Connection[Any], refund: UUID) -> UUID:
    found = conn.execute("SELECT pmc_id FROM trust_refunds WHERE id = %s", (refund,)).fetchone()
    assert found is not None
    return UUID(str(found[0]))


def cover(conn: psycopg.Connection[Any], row: op.Row, request_id: UUID) -> None:
    """Staff have the company cover what a waiting refund leaves an owner short (Banking, Cover
    the shortfall): the company's money in for exactly that, then the refund, in words if refused.
    The same request id again, once it is in, records nothing new."""
    payment = payment_of(conn, row.id)
    assert payment is not None
    refund = waiting_refund(conn, row.id)
    if refund is None:
        if conn.execute(
            "SELECT 1 FROM trust_company_advances WHERE pmc_id = %s AND request_key = %s",
            (row.pmc_id, cover_key(request_id)),
        ).fetchone():
            return  # a retry: covered and booked already
        raise HTTPException(409, "the payments partner hasn't said this payment came back")
    assert refund.outcome_at is not None
    try:
        with conn.transaction():
            book_tenant(
                conn,
                payment,
                refund,
                op.day_of(conn, row.pmc_id, refund.outcome_at),
                cover=cover_key(request_id),
            )
    except psycopg.errors.CheckViolation as refused:
        raise HTTPException(409, refusal(refused)) from None


# --- what the lease's page and the owner's Financials show ------------------------------------


RefundLine = rent.RefundLine
Refundable = rent.Refundable


def lines_of(conn: psycopg.Connection[Any], payment: Payment) -> list[RefundLine]:
    key: Callable[[UUID], str] = owner_refund_key if payment.owner is not None else refund_key
    return [
        RefundLine(
            id=r.id,
            amount=rent.cents(r.amount),
            status=status_of(r),
            booked=op.posted(conn, payment.pmc_id, key(r.id)),
            asked_on=r.created_at.astimezone(UTC).date(),
        )
        for r in refunds_of(conn, payment.id)
    ]


def refundable(conn: psycopg.Connection[Any], payment_id: UUID) -> Refundable | None:
    """A payment online in the books: what is left to refund of it, and its refunds."""
    payment = payment_of(conn, payment_id)
    if payment is None or not in_books(conn, payment):
        return None
    return Refundable(
        payment_id=payment.id,
        left=rent.cents(left_to_refund(conn, payment)),
        refunds=lines_of(conn, payment),
    )


class OwnerPaidOnline(Refundable):
    property: str
    paid_on: date
    amount: str


@router.get("/owners/{owner_id}")
def owner_paid_online(session: Staff, conn: Conn, owner_id: UUID) -> list[OwnerPaidOnline]:
    """An owner's payments online in the books, newest first, each with what is left to refund
    (their Financials). Another company's owner reads as not found."""
    if (
        conn.execute(
            "SELECT 1 FROM trust_owners WHERE pmc_id = %s AND id = %s", (session.pmc_id, owner_id)
        ).fetchone()
        is None
    ):
        raise HTTPException(404, "no such owner")
    found = []
    for payment_id, prop, created in conn.execute(
        "SELECT p.id, pr.display_name, p.created_at FROM trust_owner_online_payments AS p"
        " JOIN trust_ledger_accounts AS a ON a.ledger_account_id = p.ledger_account_id"
        " JOIN trust_properties AS pr ON pr.id = a.property_id"
        " WHERE p.pmc_id = %s AND a.owner_id = %s ORDER BY p.created_at DESC, p.id",
        (session.pmc_id, owner_id),
    ).fetchall():
        shown = refundable(conn, payment_id)
        if shown is None:
            continue
        payment = payment_of(conn, payment_id)
        assert payment is not None
        found.append(
            OwnerPaidOnline(
                **shown.model_dump(),
                property=prop,
                paid_on=op.day_of(conn, session.pmc_id, created),
                amount=rent.cents(payment.total),
            )
        )
    return found
