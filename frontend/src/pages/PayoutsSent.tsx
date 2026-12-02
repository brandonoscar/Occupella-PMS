import { useEffect, useState } from "react";
import { ApiError, api } from "../api";
import { withBase } from "../base";
import { Badge } from "../components/Badge";
import { Button } from "../components/Button";
import { useConfirm } from "../components/Confirm";
import { Field } from "../components/Field";
import { Form } from "../components/Form";
import { Notice } from "../components/Notice";
import { RowMenu } from "../components/RowMenu";
import { Said } from "../components/Said";
import { Select } from "../components/Select";
import { Card } from "../components/Shell";
import { SidePanel } from "../components/SidePanel";
import { Wide } from "../components/Wide";
import { latest } from "../latest";
import { companyDay, money, usDate } from "../money";
import type { PayoutMethod } from "../payables";
import { paymentHow } from "../payables";
import type { CameBack, Sent } from "../payouts";
import { sentPath, sentStory } from "../payouts";
import { requestId } from "../rent";
import type { Recorder } from "./useRecord";
import { useRecord } from "./useRecord";

const LINK = "font-medium text-iris hover:text-iris-hover hover:underline";

// What the bank says when it returns an ACH payment, in words (NACHA's return reasons a company
// most often sees), and anything else staff write.
const RETURN_REASONS = [
  "Account closed",
  "No account, or the account can't be found",
  "Invalid account number",
  "Payment stopped by the account holder",
] as const;

// A payout as the actions on it need it: an owner's draw or a bill's payment.
export type Payout = {
  kind: Sent["kind"];
  transfer_id: string;
  paid_on: string;
  amount: string;
  method: PayoutMethod | null;
  check_number: string | null;
  payee: string;
  detail: string;
  came_back?: CameBack | null;
};

// The actions a payout's ⋯ menu offers: returned by the bank for one sent by ACH, a check voided
// for one paid by check, while its money hasn't come back.
export function payoutActions(payout: Payout, open: (step: "returned" | "void") => void) {
  if (payout.came_back) return [];
  if (payout.method === "EFT") return [{ label: "Returned by the bank", onSelect: () => open("returned") }];
  if (payout.method === "check") {
    return [{ label: payout.check_number ? `Void check ${payout.check_number}` : "Void check", onSelect: () => open("void") }];
  }
  return [];
}

// The latest payouts (docs/edge-cases.md P-115, P-116, P-121): an owner's draws, Pay owners' or
// Pay bills' history, or a payout run's, each with how it went (its check's number today), its
// state, and in its ⋯ menu what the bank or a lost check made of it. A reissued check of a run
// whose checks the PMS printed prints again from its row.
export function SentPayouts({ query, title, runs = 0, onChange }: {
  query: Record<string, string>;
  title: string;
  runs?: number;
  onChange?: () => void;
}) {
  const [found, setFound] = useState<Sent[] | null>(null);
  const [error, setError] = useState("");
  const [mine, setMine] = useState(0);
  const [acting, setActing] = useState<{ payout: Sent; step: "returned" | "void" } | null>(null);
  const { said, error: refused, record } = useRecord(() => { setMine((n) => n + 1); onChange?.(); });
  const search = new URLSearchParams(query).toString();
  useEffect(() => {
    const run = latest();
    api.get<Sent[]>(`/api/payouts/sent${search ? `?${search}` : ""}`)
      .then(run.keep(setFound))
      .catch(run.keep((why) => setError(why instanceof ApiError ? why.detail : String(why))));
    return run.stop;
  }, [search, runs, mine]);

  const recordThenClose: Recorder = async (path, body, done) => {
    const recorded = await record(path, body, done);
    if (recorded) setActing(null);
    return recorded;
  };

  return (
    <Card title={title}>
      <Said>{said}</Said>
      {!acting && <Notice tone="error">{refused}</Notice>}
      {found === null ? (
        <Notice tone={error ? "error" : "info"}>{error || "Loading"}</Notice>
      ) : found.length === 0 ? (
        <p className="text-sm text-ink-subtle">No payout yet.</p>
      ) : (
        <Wide>
          <table className="w-full text-base" aria-label={title}>
            <thead>
              <tr>
                <th className="text-left">Paid on</th>
                <th className="text-left">To</th>
                <th className="text-left">For</th>
                <th className="text-left">How</th>
                <th className="text-right">Amount</th>
                <th className="text-left">Status</th>
                <th><span className="sr-only">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {found.map((sent) => (
                <tr key={sent.transfer_id} aria-label={`${sent.payee}, ${sent.detail}, ${usDate(sent.paid_on)}`}>
                  <td className="whitespace-nowrap">{usDate(sent.paid_on)}</td>
                  <td>{sent.payee}</td>
                  <td>{sent.detail}</td>
                  <td>
                    {paymentHow(sent)}
                    {sent.run_id && sent.check_number && sent.status === "paid" && (
                      <a className={`${LINK} ml-2`}
                        href={withBase(`/api/payouts/runs/${sent.run_id}/checks?number=${sent.check_number}`)}>
                        Print
                      </a>
                    )}
                    {sentStory(sent).map((line) => (
                      <span key={line} className="block text-sm text-ink-muted">{line}</span>
                    ))}
                  </td>
                  <td className="text-right">{money(sent.amount)}</td>
                  <td><SentBadge status={sent.status} /></td>
                  <td className="text-right">
                    {payoutActions(sent, (step) => setActing({ payout: sent, step })).length > 0 && (
                      <RowMenu label={`${sent.payee}, ${sent.detail}`}
                        actions={payoutActions(sent, (step) => setActing({ payout: sent, step }))} />
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </Wide>
      )}
      {acting && (
        <PayoutPanel payout={acting.payout} step={acting.step} record={recordThenClose}
          refused={refused} onClose={() => setActing(null)} />
      )}
    </Card>
  );
}

export function SentBadge({ status }: { status: Sent["status"] }) {
  if (status === "returned") return <Badge tone="danger">Returned</Badge>;
  if (status === "void") return <Badge tone="caution">Check void</Badge>;
  return <Badge tone="positive">Paid</Badge>;
}

// A payout's side panel: returned by the bank, or its check voided.
export function PayoutPanel({ payout, step, record, refused, onClose }: {
  payout: Payout;
  step: "returned" | "void";
  record: Recorder;
  refused: string;
  onClose: () => void;
}) {
  return (
    <SidePanel title={step === "returned" ? "Returned by the bank" : "Void check"} onClose={onClose}>
      <p className="text-base text-ink">
        {payout.payee}, {payout.detail}: {money(payout.amount)} by {paymentHow(payout)} on {usDate(payout.paid_on)}
      </p>
      {step === "returned" ? <ReturnedForm payout={payout} record={record} /> : <VoidForm payout={payout} record={record} />}
      <Notice tone="error">{refused}</Notice>
    </SidePanel>
  );
}

// The bank returned an ACH payout: its money comes back from the trust bank account's cash to the
// owner's balance (a draw) or to the vendor's account, the bill owed again (a bill's payment), on
// the day the bank returned it, once.
function ReturnedForm({ payout, record }: { payout: Payout; record: Recorder }) {
  const [id, setId] = useState(requestId);
  const [on, setOn] = useState(companyDay());
  const [reason, setReason] = useState<string>(RETURN_REASONS[0]);
  const [other, setOther] = useState("");
  const { ask, prompt } = useConfirm();
  const why = reason === "other" ? other : reason;
  const back = payout.kind === "draw"
    ? `back into ${payout.payee}'s balance`
    : `back for ${payout.payee}, and ${payout.detail} is owed again by that much`;
  return (
    <Form className="flex flex-col gap-3" onSubmit={(event) => {
      event.preventDefault();
      ask(`Put ${money(payout.amount)} ${back}? The bank returned it on ${usDate(on)}.`, async () => {
        if (await record(`${sentPath(payout.kind, payout.transfer_id)}/returned`, { request_id: id, on, reason: why },
          () => `${money(payout.amount)} came back into trust: ${why}.`)) setId(requestId());
      }, "Put it back");
    }}>
      <Field label="Returned on" id="returned-on" type="date" required value={on}
        onChange={(event) => setOn(event.target.value)} />
      <Select label="Why the bank returned it" id="returned-why" value={reason}
        onChange={(event) => setReason(event.target.value)}>
        {RETURN_REASONS.map((r) => <option key={r} value={r}>{r}</option>)}
        <option value="other">Something else</option>
      </Select>
      {reason === "other" && (
        <Field label="What the bank said" id="returned-other" required maxLength={500} value={other}
          onChange={(event) => setOther(event.target.value)} />
      )}
      <div>
        <Button type="submit"
          says={payout.kind === "draw"
            ? "Records the money back in the owner's balance, and asks staff to check their bank account before the next ACH draw."
            : "Records the money back in trust for the vendor: the bill is owed again and shows on Pay bills."}>
          Record the {money(payout.amount)} return
        </Button>
      </div>
      {prompt}
    </Form>
  );
}

// A check voided (lost, never cashed, written wrong): reissued, the trust bank account's next
// check number pays the same payout and no money moves; void only, its money comes back into
// trust as a return's does.
function VoidForm({ payout, record }: { payout: Payout; record: Recorder }) {
  const [id, setId] = useState(requestId);
  const [on, setOn] = useState(companyDay());
  const [why, setWhy] = useState("");
  const [reissue, setReissue] = useState(true);
  const { ask, prompt } = useConfirm();
  const check = payout.check_number ? `check ${payout.check_number}` : "the check";
  return (
    <Form className="flex flex-col gap-3" onSubmit={(event) => {
      event.preventDefault();
      const question = reissue
        ? `Void ${check} and reissue it as the account's next check? The payout of ${money(payout.amount)} stands; no money moves.`
        : `Void ${check} and put ${money(payout.amount)} back into trust? It is not paid again until staff pay it.`;
      ask(question, async () => {
        if (await record(`${sentPath(payout.kind, payout.transfer_id)}/void-check`,
          { request_id: id, on, reason: why, reissue },
          (sent: { check_number: string | null }) => reissue
            ? `Voided ${check}: reissued as check ${sent.check_number ?? ""}.`
            : `Voided ${check}: ${money(payout.amount)} came back into trust.`)) setId(requestId());
      }, reissue ? "Void and reissue" : "Void it");
    }}>
      <Field label="Voided on" id="void-on" type="date" required value={on}
        onChange={(event) => setOn(event.target.value)} />
      <Field label="Why" id="void-why" required maxLength={500} value={why}
        placeholder="Lost in the mail" onChange={(event) => setWhy(event.target.value)} />
      <fieldset className="flex flex-col gap-1 text-base">
        <legend className="text-sm text-ink-muted">Then</legend>
        <label className="flex items-center gap-2">
          <input type="radio" name="void-then" checked={reissue} onChange={() => setReissue(true)} />
          Reissue it as the next check
        </label>
        <label className="flex items-center gap-2">
          <input type="radio" name="void-then" checked={!reissue} onChange={() => setReissue(false)} />
          Void only: the money comes back into trust
        </label>
      </fieldset>
      <div>
        <Button type="submit"
          says={reissue
            ? "Voids the old number for good and prints the same payout under the next check number."
            : "Voids the check for good and records its money back in trust; the payee isn't paid until staff pay again."}>
          {reissue ? "Void and reissue" : "Void the check"}
        </Button>
      </div>
      {prompt}
    </Form>
  );
}
