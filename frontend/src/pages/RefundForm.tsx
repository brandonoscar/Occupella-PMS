import { useEffect, useState } from "react";
import { ApiError, api } from "../api";
import { Button } from "../components/Button";
import { useConfirm } from "../components/Confirm";
import { Field } from "../components/Field";
import { Form } from "../components/Form";
import { Notice } from "../components/Notice";
import { Card } from "../components/Shell";
import { SidePanel } from "../components/SidePanel";
import { latest } from "../latest";
import { money, usDate } from "../money";
import type { Refundable, RefundView } from "../rent";
import { refundLine, refundQuestion, refundSummary, requestId } from "../rent";
import type { Recorder } from "./LeaseForms";

// Refund a payment that came in online (src/pms/api/refunds.py; the founder, 2026-11-15: refunds
// happen in Occupella, never in the partner's dashboard): all of what is left, or a part, never
// more. The payments partner sends it back the way it was paid; the books move once it says the
// refund went through. A tenant's payment may have the company cover what the owner's account is
// short, the owner owing it back (docs/edge-cases.md M-060); an owner's own money never is.
export function RefundForm({ refundable, paid, owner, record, onDone }: {
  refundable: Refundable;
  paid: string;
  owner: boolean;
  record: Recorder;
  onDone?: () => void;
}) {
  const [id, setId] = useState(requestId);
  const [amount, setAmount] = useState(refundable.left);
  const [cover, setCover] = useState(false);
  const { ask, prompt } = useConfirm();
  const asking = amount.trim() || "0";
  return (
    <Form className="flex flex-col gap-3" onSubmit={(event) => {
      event.preventDefault();
      ask(refundQuestion(asking, paid, owner), async () => {
        const body = { payment_id: refundable.payment_id, amount: asking, request_id: id, cover_shortfall: cover };
        if (await record<RefundView>("/api/payments/refunds", body, refundSummary)) {
          setId(requestId());
          onDone?.();
        }
      }, `Refund ${money(asking)}`);
    }}>
      <p className="text-sm text-ink-muted">{`Left to refund: ${money(refundable.left)} of ${money(paid)}`}</p>
      <Field label="Amount to refund" id={`refund-amount-${refundable.payment_id}`} inputMode="decimal" required
        value={amount} onChange={(e) => setAmount(e.target.value)} />
      {!owner && (
        <label className="flex items-center gap-2 text-sm text-ink">
          <input type="checkbox" checked={cover} onChange={(e) => setCover(e.target.checked)} />
          If the owner's account is short, the company covers it (the owner owes it back)
        </label>
      )}
      <div>
        <Button type="submit" variant="danger"
          says="The payments partner sends it back the way it was paid; the books move once it says the refund went through.">
          Refund {money(asking)}
        </Button>
      </div>
      {prompt}
    </Form>
  );
}

// A payment's refunds, each with where it stands.
export function RefundLines({ refundable }: { refundable: Refundable }) {
  if (refundable.refunds.length === 0) return null;
  return (
    <ul className="flex flex-col gap-1" aria-label="Refunds">
      {refundable.refunds.map((refund) => (
        <li key={refund.id} className="text-sm text-ink-muted">{refundLine(refund)}</li>
      ))}
    </ul>
  );
}

// An owner's payment online in the books (GET /api/payments/refunds/owners/{owner}), with what is
// left to refund of it.
export type OwnerPaidOnline = Refundable & { property: string; paid_on: string; amount: string };

// An owner's Financials: what they paid in online, each refunded from here (P-061), back out of
// their account. Nothing shows until they paid in online.
export function OwnerPaidOnlineCard({ ownerId, runs, record }: { ownerId: string; runs: number; record: Recorder }) {
  const [paid, setPaid] = useState<OwnerPaidOnline[]>([]);
  const [error, setError] = useState("");
  const [open, setOpen] = useState<OwnerPaidOnline | null>(null);
  useEffect(() => {
    const run = latest();
    api.get<OwnerPaidOnline[]>(`/api/payments/refunds/owners/${ownerId}`)
      .then(run.keep((found: OwnerPaidOnline[]) => { setPaid(found); setError(""); }))
      .catch(run.keep((why: unknown) => setError(why instanceof ApiError ? why.detail : String(why))));
    return run.stop;
  }, [ownerId, runs]);
  if (paid.length === 0 && error === "") return null;
  return (
    <Card title="Paid in online">
      <Notice tone="error">{error}</Notice>
      <ul className="flex flex-col divide-y divide-line text-base" aria-label="Paid in online">
        {paid.map((payment) => (
          <li key={payment.payment_id} className="flex flex-wrap items-center justify-between gap-2 py-2">
            <span>
              {`${usDate(payment.paid_on)} · ${payment.property} · ${money(payment.amount)}`}
              <RefundLines refundable={payment} />
            </span>
            {payment.left !== "0.00" && (
              <Button variant="secondary" onClick={() => setOpen(payment)}>Refund</Button>
            )}
          </li>
        ))}
      </ul>
      {open && (
        <SidePanel title="Refund" onClose={() => setOpen(null)}>
          <RefundForm refundable={open} paid={open.amount} owner record={record}
            onDone={() => setOpen(null)} />
        </SidePanel>
      )}
    </Card>
  );
}
