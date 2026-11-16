import { useEffect, useState } from "react";
import { ApiError, api } from "../api";
import { Badge } from "../components/Badge";
import { Button } from "../components/Button";
import { AskFirst } from "../components/Confirm";
import { Field } from "../components/Field";
import { Form } from "../components/Form";
import { Notice } from "../components/Notice";
import { Said } from "../components/Said";
import { Card } from "../components/Shell";
import type { BankConnection } from "../connect";
import { bankPath, connectLine, payoutLine, requirementsLine } from "../connect";
import { usDate } from "../money";
import { leave } from "../router";
import { useRecord } from "./useRecord";

const FOUR = /^[0-9]{4}$/;

// A trust bank account's own Stripe account (docs/edge-cases.md P-034, P-169): one Stripe account
// pays out to one bank account, so each operating trust account connects its own, on Stripe's own
// onboarding pages, which return here. Its payments go through it only while Stripe pays out to
// this trust account: the last four of its own number, recorded here, against the payout bank's,
// as Stripe says it or, where Stripe never shows it, as an admin confirms it from the Stripe
// dashboard. Shown on the bank account's page (Payments online) and on a server that offers
// Connect.
export function StripeAccountCard({ bankId, mayChange }: { bankId: string; mayChange: boolean }) {
  const [bank, setBank] = useState<BankConnection | null>(null);
  const [error, setError] = useState("");
  const [runs, setRuns] = useState(0);
  const { said, error: refused, record } = useRecord(() => setRuns((n) => n + 1));
  const show = (failed: unknown) => setError(failed instanceof ApiError ? failed.detail : String(failed));

  useEffect(() => {
    // Back from Stripe's onboarding: ask Stripe now, as its own report may not have come yet.
    const back = new URLSearchParams(window.location.search).get("connect") === "back";
    const asked = back && runs === 0
      ? api.post<BankConnection>(bankPath(bankId, "/refresh"), {})
        .catch(() => api.get<BankConnection>(bankPath(bankId)))
      : api.get<BankConnection>(bankPath(bankId));
    asked.then(setBank).catch(show);
  }, [bankId, runs]);

  async function connect() {
    setError("");
    try {
      const link = await api.post<{ url: string }>(bankPath(bankId, "/start"), {});
      leave(link.url);
    } catch (failed) {
      show(failed);
    }
  }

  if (bank === null) {
    return error === "This server doesn't offer Stripe Connect." ? null : (
      <Card title="Stripe account">
        <Notice tone={error ? "error" : "info"}>{error || "Loading"}</Notice>
      </Card>
    );
  }
  return (
    <Card title="Stripe account">
      <Said>{said}</Said>
      <Notice tone="error">{error || refused}</Notice>
      <div className="flex flex-wrap items-center gap-2">
        <p className="text-base text-ink" data-testid="bank-connect-status">{connectLine(bank)}</p>
        {bank.connected && (
          <Badge tone={bank.using ? "positive" : "caution"}>
            {bank.using ? "Takes payments" : bank.charges_enabled ? "No payments online" : "Setup not finished"}
          </Badge>
        )}
      </div>
      {requirementsLine(bank) && (
        <p className="mt-1 text-sm text-ink-muted">{requirementsLine(bank)}</p>
      )}
      {bank.connected && (
        <div className="mt-2" data-testid="payout-bank">
          {bank.payout_ok
            ? <p className="text-base text-ink">{payoutLine(bank)}</p>
            : <Notice tone="error">{payoutLine(bank)}</Notice>}
        </div>
      )}
      {bank.connected_at && (
        <p className="mt-1 text-sm text-ink-muted">
          Connected {usDate(bank.connected_at.slice(0, 10))} by {bank.connected_by}.
        </p>
      )}
      <LastFour key={bank.bank_last4 ?? ""} bank={bank}
        save={(last4) => record(bankPath(bankId, "/last-four"), { last4 },
          () => "Saved this trust account's last four.")} />
      {mayChange && bank.connected && bank.payout_source !== "stripe" && (
        <PayoutBank save={(last4) => record(bankPath(bankId, "/payout-bank"), { last4 },
          () => "Confirmed where Stripe pays out.")} />
      )}
      {mayChange ? (
        <div className="mt-3 flex flex-wrap gap-2">
          <Button onClick={connect}
            says="Opens Stripe's own pages, where you give Stripe what it asks and the bank account it pays out to. Nothing is paid.">
            {bank.connected ? "Continue setup" : "Connect Stripe"}
          </Button>
          {bank.connected && (
            <AskFirst variant="secondary" danger
              question="Disconnect this trust account's Stripe account? Its tenants and owners can't pay online through it, and autopays saved at it stop being charged. Payments already started still report in."
              onConfirm={() => record(bankPath(bankId, "/disconnect"), {}, () => "Disconnected the Stripe account.")}>
              Disconnect
            </AskFirst>
          )}
        </div>
      ) : (
        !bank.connected && <p className="mt-2 text-sm text-ink-muted">An admin connects this trust account's Stripe account.</p>
      )}
    </Card>
  );
}

// The trust account's own number's last four: nothing more of it is kept.
function LastFour({ bank, save }: { bank: BankConnection; save: (last4: string) => unknown }) {
  const [last4, setLast4] = useState(bank.bank_last4 ?? "");
  return (
    <Form className="mt-3 flex flex-wrap items-end gap-2" onSubmit={(event) => {
      event.preventDefault();
      return save(last4);
    }}>
      <Field label="This trust account's last four" id={`bank-last4-${bank.bank_account_id}`} inputMode="numeric"
        maxLength={4} value={last4} onChange={(e) => setLast4(e.target.value.trim())} />
      <Button type="submit" variant="secondary" disabled={!FOUR.test(last4) || last4 === bank.bank_last4}>
        Save last four
      </Button>
    </Form>
  );
}

// Where Stripe doesn't show the platform its payout bank: an admin reads it from the Stripe
// dashboard and confirms it, once.
function PayoutBank({ save }: { save: (last4: string) => unknown }) {
  const [last4, setLast4] = useState("");
  return (
    <div className="mt-3 flex flex-wrap items-end gap-2">
      <Field label="Payout bank's last four, from your Stripe dashboard" id="payout-last4" inputMode="numeric"
        maxLength={4} value={last4} onChange={(e) => setLast4(e.target.value.trim())} />
      <AskFirst variant="secondary" disabled={!FOUR.test(last4)}
        question={`Confirm Stripe pays out to the bank account ending in ${last4}? Payments go online here only if it is this trust account.`}
        onConfirm={() => save(last4)}>
        Confirm payout bank
      </AskFirst>
    </div>
  );
}
