import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import { Button } from "../components/Button";
import { useConfirm } from "../components/Confirm";
import { Field } from "../components/Field";
import { Form } from "../components/Form";
import { RowMenu } from "../components/RowMenu";
import { Select } from "../components/Select";
import { Badge } from "../components/Badge";
import { Notice } from "../components/Notice";
import type { ContentType } from "../documents";
import { MAX_BYTES, titleOf, toBase64, typeOf } from "../documents";
import { companyDate, companyDay, money, usDate } from "../money";
import type { Bounce, DepositKind, Hold, OpenCharge, Payment, PaymentMethod, RecurringCharge, RentChange, RentLease } from "../rent";
import {
  DEPOSIT_KINDS,
  PAYMENT_METHODS,
  alikePayment,
  bounceSummary,
  coverQuestion,
  chargeLabel,
  chosenCharges,
  earliestRentChange,
  methodLabel,
  nextMonthFirst,
  onlineAlike,
  ordinal,
  partsTotal,
  paymentSummary,
  recurringLabel,
  requestId,
  shortLine,
  withPart,
} from "../rent";
import { sharesLine } from "../rentals";
import type { Named, Portfolio } from "../setup";
import { ChargeTypeSelect, useChargeTypes } from "./ChargeTypes";
import { latest } from "../latest";
import { withBase } from "../base";
import { RefundForm, RefundLines } from "./RefundForm";

// The forms of a lease's rent work (pages/LeasePage.tsx), each one thing recorded: a payment, a
// fee or credit, one every month, a new rent, a deposit; and a payment's row, which can bounce,
// and a monthly charge's, which can stop.

export type Recorder = <T>(path: string, body: object, done: (answer: T) => string) => Promise<boolean>;

// A payment as a row; It bounced is in its ⋯ menu and asks for the day it came back, naming the
// amount, before it is recorded, since it moves the money back and charges the property's NSF fee.
// One the owner's account can't take back (docs/edge-cases.md M-060) says how much it is short;
// recording it then has the company cover that from its own money, the owner owing it back, once
// staff confirm a question naming both amounts. A payment that came in online is refunded from the
// same menu (Refund, src/pms/api/refunds.py), all or part, and lists its refunds.
export function PaymentRow({ payment, record }: { payment: RentLease["payments"][number]; record: Recorder }) {
  const [asking, setAsking] = useState(false);
  const [refunding, setRefunding] = useState(false);
  const refund = payment.refund ?? null;
  const refundable = refund !== null && refund.left !== "0.00";
  const [on, setOn] = useState(companyDay());
  const [coverId] = useState(requestId);
  const { ask, prompt } = useConfirm();
  const short = payment.short_by ?? null;
  const send = (cover: boolean) => record<Bounce>(`/api/rent/payments/${payment.transfer_id}/bounce`,
    cover ? { on, cover_shortfall: true, request_id: coverId } : { on },
    (answer) => bounceSummary(payment.amount, answer));
  return (
    <tr>
      <td>
        <span className="whitespace-nowrap">{usDate(payment.received_on)}</span>
        {(payment.reference || payment.method) && (
          <span className="block text-ink-muted">
            {[payment.method && methodLabel(payment.method), payment.reference].filter(Boolean).join(" · ")}
          </span>
        )}
        {payment.note && <span className="block text-sm text-ink-muted">{`Note: ${payment.note}`}</span>}
        {refund && <RefundLines refundable={refund} />}
        <span className="flex flex-wrap gap-3">
          <a href={withBase(`/api/rent/payments/${encodeURIComponent(payment.transfer_id)}/receipt`)}
            className="text-sm text-iris hover:text-iris-hover hover:underline">Receipt (PDF)</a>
          {(payment.attachments ?? []).map((file) => (
            <a key={file} href={withBase(`/api/documents/${file}/file`)}
              className="text-sm text-iris hover:text-iris-hover hover:underline">Check photo or PDF</a>
          ))}
        </span>
      </td>
      <td className="text-right">{money(payment.amount)}</td>
      <td className="text-right">
        {payment.bounced ? (
          <Badge tone="danger">Bounced</Badge>
        ) : refunding && refund ? (
          <div className="flex flex-col items-end gap-2">
            <RefundForm refundable={refund} paid={payment.amount} owner={false} record={record}
              onDone={() => setRefunding(false)} />
            <Button type="button" variant="ghost" size="sm" onClick={() => setRefunding(false)}>
              Cancel
            </Button>
          </div>
        ) : asking ? (
          <Form
            className="flex flex-wrap items-center justify-end gap-2"
            onSubmit={async (event) => {
              event.preventDefault();
              if (short !== null) {
                ask(coverQuestion(short, payment.amount), async () => {
                  if (await send(true)) setAsking(false);
                }, `Cover ${money(short)} and record`);
                return;
              }
              if (await send(false)) setAsking(false);
            }}
          >
            {short !== null && <p className="w-full text-right text-sm text-ink">{shortLine(short)}</p>}
            <input type="date" aria-label={`Bounced on, ${usDate(payment.received_on)} payment`} value={on}
              onChange={(e) => setOn(e.target.value)} required
              className="h-8 rounded-sm border border-line-strong bg-sunken px-2 text-sm text-ink" />
            {short !== null ? (
              <Button type="submit" variant="danger" size="sm"
                says="The company's own money goes into trust for the owner's shortfall, and the owner owes it back; what the payment paid is owed again and the property's NSF fee, if any, is charged.">
                Cover {money(short)} and record the bounce
              </Button>
            ) : (
              <Button type="submit" variant="danger" size="sm"
                says="What it paid is owed again and the money it brought in comes back out; the property's NSF fee, if any, is charged.">
                Record the {money(payment.amount)} bounce
              </Button>
            )}
            <Button type="button" variant="ghost" size="sm" onClick={() => setAsking(false)}>
              Cancel
            </Button>
            {prompt}
          </Form>
        ) : (
          <RowMenu label={`${usDate(payment.received_on)} payment of ${money(payment.amount)}`}
            actions={[
              { label: "It bounced", danger: true, onSelect: () => setAsking(true) },
              ...(refundable ? [{ label: "Refund", danger: true, onSelect: () => setRefunding(true) }] : []),
            ]} />
        )}
      </td>
    </tr>
  );
}

type PaymentFile = { title: string; type: ContentType | null; size: number; base64: string };

// Receive payment (ADR 0010 phase 1c): what came, when and how; what staff write about it and its
// file (a check's photo, a PDF), both kept with it; and what it pays: what is owed, oldest first
// (rent first), or the open charges staff choose first, the rest of it as before. Save and add
// another keeps the panel open for the next one (`onRecorded` says which was pressed).
export function PaymentForm({ lease, record, onRecorded }: {
  lease: RentLease;
  record: Recorder;
  onRecorded?: (another: boolean) => void;
}) {
  const [id, setId] = useState(requestId);
  const [amount, setAmount] = useState("");
  const [on, setOn] = useState(companyDay());
  const [reference, setReference] = useState("");
  const [method, setMethod] = useState<PaymentMethod>("check");
  const [pastHold, setPastHold] = useState(false);
  const [notDuplicate, setNotDuplicate] = useState(false);
  const [note, setNote] = useState("");
  const [file, setFile] = useState<PaymentFile | null>(null);
  const [picker, setPicker] = useState(0);
  const [choosing, setChoosing] = useState(false);
  const [picked, setPicked] = useState<Record<string, string>>({});
  const another = useRef(false);
  const hasPrepaid = lease.tenants.some((t) => Number(t.prepaid) > 0);
  // Its property's owners split each payment by their shares (migration 0094); without shares,
  // staff choose the account when there are several.
  const shares = lease.owners.filter((o) => o.percent !== null);
  const choose = shares.length === 0 && lease.owners.length > 1;
  const [account, setAccount] = useState(lease.owners[0]?.account ?? "");
  const chosen = choose ? { account } : {};
  // A lease its tenants moved to pays what each lease owes, oldest lease first: no choosing.
  const canChoose = lease.open_charges.length > 0 && lease.moved_from === null;
  const charges = choosing ? chosenCharges(picked) : [];
  const problem = file === null ? "" : file.type === null
    ? "A file is a PDF, a JPEG or a PNG." : file.size > MAX_BYTES ? "A file is at most 5 MB." : "";
  // One of this amount received this day is recorded already: the answer lost and the panel
  // opened again, or the same check from another tab (H-008, U-138). Staff say it is another.
  const alike = alikePayment(lease.payments ?? [], amount, on, method, reference);
  // One of this amount paid online that the payments partner hasn't reported yet goes in by its
  // report: staff say this is another (C-090).
  const online = onlineAlike(lease.online_waiting ?? [], amount);
  const asks = alike !== null || online !== null;
  const waiting = problem !== "" || (asks && !notDuplicate);
  return (
    <div className="flex flex-col gap-4">
      <Form
        className="flex flex-col gap-3"
        onSubmit={async (event) => {
          event.preventDefault();
          if (waiting) return;
          const body = {
            request_id: id, amount, received_on: on, method, reference: reference || null, ...chosen,
            ...(lease.on_hold && pastHold ? { past_hold: true } : {}),
            ...(asks && notDuplicate ? { not_a_duplicate: true } : {}),
            ...(note.trim() ? { note: note.trim() } : {}),
            ...(file ? { attachment: { title: file.title, content_type: file.type, content_base64: file.base64 } } : {}),
            ...(charges.length > 0 ? { charges } : {}),
          };
          if (await record<Payment>(`/api/rent/leases/${lease.id}/payments`, body, paymentSummary)) {
            setId(requestId());
            setAmount("");
            setReference("");
            setNotDuplicate(false);
            setNote("");
            setFile(null);
            setPicker((n) => n + 1);
            setPicked({});
            setChoosing(false);
            onRecorded?.(another.current);
          }
        }}
      >
        <div className="flex flex-wrap items-end gap-3">
          <Field label="Payment received" id={`pay-${lease.id}`} inputMode="decimal" required
            value={amount} onChange={(e) => setAmount(e.target.value)} />
          <Field label="Received on" id={`pay-on-${lease.id}`} type="date" required value={on}
            onChange={(e) => setOn(e.target.value)} />
          <Select label="Method" id={`pay-method-${lease.id}`} value={method}
            onChange={(e) => setMethod(e.target.value as PaymentMethod)}>
            {PAYMENT_METHODS.map((m) => <option key={m.value} value={m.value}>{m.label}</option>)}
          </Select>
          <Field label="Check or reference" id={`pay-ref-${lease.id}`} maxLength={200}
            value={reference} onChange={(e) => setReference(e.target.value)} />
          {choose && (
            <Select label="Owner's account" id={`pay-account-${lease.id}`} value={account}
              onChange={(e) => setAccount(e.target.value)}>
              {lease.owners.map((o) => <option key={o.account} value={o.account}>{o.owner}</option>)}
            </Select>
          )}
        </div>
        {shares.length > 0 && (
          <p className="text-sm text-ink-muted" data-testid="split-by-ownership">
            Split by ownership: {sharesLine(shares)}
          </p>
        )}
        {canChoose && (
          <Select label="It pays" id={`pay-pays-${lease.id}`} value={choosing ? "chosen" : "oldest"}
            onChange={(e) => setChoosing(e.target.value === "chosen")}>
            <option value="oldest">What is owed, rent first, oldest first</option>
            <option value="chosen">The charges I choose first</option>
          </Select>
        )}
        {choosing && (
          <fieldset className="flex flex-col gap-2" aria-label="Charges it pays first">
            {lease.open_charges.map((charge) => (
              <ChargeChoice key={charge.id} charge={charge} amount={picked[charge.id]}
                onChange={(part) => setPicked((was) => withPart(was, charge.id, part))} />
            ))}
            <p className="text-sm text-ink-muted">
              {charges.length === 0
                ? "Choose the charges it pays first. What is left of it pays the rest as usual."
                : `${money(partsTotal(charges))} to the charges chosen; what is left of it pays the rest as usual.`}
            </p>
          </fieldset>
        )}
        <label htmlFor={`pay-note-${lease.id}`} className="flex flex-col gap-1.5 text-sm text-ink-muted">
          Note (staff only)
          <textarea id={`pay-note-${lease.id}`} maxLength={2000} rows={2} value={note}
            onChange={(e) => setNote(e.target.value)}
            className="rounded-sm border border-line-strong bg-sunken px-2 py-1.5 text-base text-ink" />
        </label>
        <label htmlFor={`pay-file-${lease.id}`} className="flex flex-col gap-1.5 text-sm text-ink-muted">
          Check photo or PDF
          <input key={picker} id={`pay-file-${lease.id}`} type="file" accept=".pdf,.jpg,.jpeg,.png"
            className="text-sm text-ink"
            onChange={async (e) => {
              const chosenFile = e.target.files?.[0];
              if (!chosenFile) return setFile(null);
              const bytes = new Uint8Array(await chosenFile.arrayBuffer());
              setFile({ title: titleOf(chosenFile.name), type: typeOf(chosenFile), size: chosenFile.size, base64: toBase64(bytes) });
            }} />
        </label>
        <Notice tone="error">{problem}</Notice>
        {lease.on_hold && (
          <label className="flex items-center gap-2 text-sm text-ink">
            <input type="checkbox" checked={pastHold} onChange={(e) => setPastHold(e.target.checked)} />
            Accept this payment past the payment hold
          </label>
        )}
        {asks && (
          <div className="flex flex-col gap-2">
            {alike && (
              <Notice tone="info">
                {`A payment of ${money(alike.amount)} received ${usDate(alike.received_on)} is recorded on this lease already.`}
              </Notice>
            )}
            {online && (
              <Notice tone="info">
                {`A payment of ${money(online.amount)} online, started ${usDate(online.started_on)}, isn't in the books yet: it goes in once the payments partner reports it.`}
              </Notice>
            )}
            <label className="flex items-center gap-2 text-sm text-ink">
              <input type="checkbox" checked={notDuplicate} onChange={(e) => setNotDuplicate(e.target.checked)} />
              This is another payment, not that one again
            </label>
          </div>
        )}
        <div className="flex flex-wrap gap-2">
          <Button type="submit" disabled={waiting} onClick={() => { another.current = false; }}
            says={`${charges.length > 0 ? "Pays the charges chosen first, then the rest owed" : "Pays what is owed, rent first"}; any extra is held as prepaid rent. Each tenant with an email on file is emailed a receipt.`}>
            Record payment
          </Button>
          {onRecorded && (
            <Button type="submit" variant="secondary" disabled={waiting}
              onClick={() => { another.current = true; }}>
              Save and add another
            </Button>
          )}
        </div>
      </Form>
      {hasPrepaid && (
        <div>
          <Button
            variant="secondary"
            onClick={async () => {
              if (await record<Payment>(`/api/rent/leases/${lease.id}/use-prepaid`,
                { request_id: requestId(), on: companyDay(), ...chosen }, paymentSummary)) onRecorded?.(false);
            }}
          >
            Use prepaid rent
          </Button>
        </div>
      )}
    </div>
  );
}

// One open charge to pay first: ticked, it pays what is open of it unless staff type less.
function ChargeChoice({ charge, amount, onChange }: {
  charge: OpenCharge;
  amount: string | undefined;
  onChange: (part: string | undefined) => void;
}) {
  const label = chargeLabel(charge);
  return (
    <div className="flex flex-wrap items-center gap-3">
      <label className="flex items-center gap-2 text-sm text-ink">
        <input type="checkbox" checked={amount !== undefined}
          onChange={(e) => onChange(e.target.checked ? charge.open : undefined)} />
        {label}
      </label>
      {amount !== undefined && (
        <input aria-label={`Pays of ${label}`} inputMode="decimal" value={amount}
          onChange={(e) => onChange(e.target.value)}
          className="h-8 w-28 rounded-sm border border-line-strong bg-sunken px-2 text-sm text-ink" />
      )}
    </div>
  );
}

export function ChargeForm({ lease, record }: { lease: RentLease; record: Recorder }) {
  // Sent again (its answer lost), the same request id charges nothing new (C-025).
  const [id, setId] = useState(requestId);
  const [kind, setKind] = useState<"fee" | "credit">("fee");
  const [amount, setAmount] = useState("");
  const [due, setDue] = useState(companyDay());
  const [memo, setMemo] = useState("");
  const [types] = useChargeTypes();
  const [type, setType] = useState("");
  const [concession, setConcession] = useState(false);
  return (
    <Form
      className="flex flex-wrap items-end gap-3"
      onSubmit={async (event) => {
        event.preventDefault();
        const typed = kind === "fee" && type ? { charge_type_id: type } : {};
        const given = kind === "credit" && concession ? { concession: true } : {};
        const body = { request_id: id, kind, amount, due_on: due, memo, ...typed, ...given };
        const word = kind === "fee" ? "Fee" : given.concession ? "Concession" : "Credit";
        const said = () => `${word} of ${money(amount)} added.`;
        if (await record(`/api/rent/leases/${lease.id}/charges`, body, said)) {
          setId(requestId());
          setAmount("");
          setMemo("");
        }
      }}
    >
      <Select label="Add a" id={`charge-kind-${lease.id}`} value={kind}
        onChange={(e) => setKind(e.target.value as "fee" | "credit")}>
        <option value="fee">Fee</option>
        <option value="credit">Credit</option>
      </Select>
      <Field label="Amount" id={`charge-amount-${lease.id}`} inputMode="decimal" required
        value={amount} onChange={(e) => setAmount(e.target.value)} />
      <Field label="Due on" id={`charge-due-${lease.id}`} type="date" required value={due}
        onChange={(e) => setDue(e.target.value)} />
      <Field label="What for" id={`charge-memo-${lease.id}`} required maxLength={200} value={memo}
        onChange={(e) => setMemo(e.target.value)} />
      {kind === "fee" && (
        <ChargeTypeSelect id={`charge-type-${lease.id}`} types={types} value={type} onChange={setType} />
      )}
      {kind === "credit" && <ConcessionBox id={`charge-concession-${lease.id}`} checked={concession} onChange={setConcession} />}
      <Button type="submit" variant="secondary">
        Add
      </Button>
    </Form>
  );
}

// A recurring charge; Stop is in its ⋯ menu and asks for the day it stops first.
export function RecurringLine({ recurring, record }: { recurring: RecurringCharge; record: Recorder }) {
  const [asking, setAsking] = useState(false);
  const [on, setOn] = useState(companyDay());
  return (
    <li className="flex min-h-8 flex-wrap items-center gap-3">
      <span>{recurringLabel(recurring)}</span>
      {recurring.ends_on === null &&
        (asking ? (
          <Form
            className="flex items-center gap-2"
            onSubmit={async (event) => {
              event.preventDefault();
              const done = await record(`/api/rent/recurring-charges/${recurring.id}/stop`,
                { ends_on: on }, () => `${recurring.memo} stops ${usDate(on)}.`);
              if (done) setAsking(false);
            }}
          >
            <input type="date" aria-label={`Stops on, ${recurring.memo}`} value={on}
              onChange={(e) => setOn(e.target.value)} required
              className="h-8 rounded-sm border border-line-strong bg-sunken px-2 text-sm text-ink" />
            <Button type="submit" variant="secondary" size="sm">
              Stop it
            </Button>
            <Button type="button" variant="ghost" size="sm" onClick={() => setAsking(false)}>
              Cancel
            </Button>
          </Form>
        ) : (
          <RowMenu label={recurring.memo} actions={[{ label: "Stop", danger: true, onSelect: () => setAsking(true) }]} />
        ))}
    </li>
  );
}

// A credit given as a concession, a discount on rent: the owner's accrual income statement counts it
// on a line of its own, Concessions (migration 20261106000242).
function ConcessionBox({ id, checked, onChange }: { id: string; checked: boolean; onChange: (on: boolean) => void }) {
  return (
    <label htmlFor={id} className="flex items-center gap-2 text-sm text-ink">
      <input id={id} type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} />
      A concession (a discount on rent, on its own line)
    </label>
  );
}

export function RecurringForm({ lease, record }: { lease: RentLease; record: Recorder }) {
  const [id, setId] = useState(requestId);  // as Enter charge's (C-026)
  const [kind, setKind] = useState<"fee" | "credit">("fee");
  const [amount, setAmount] = useState("");
  const [from, setFrom] = useState(companyDay());
  const [memo, setMemo] = useState("");
  const [types] = useChargeTypes();
  const [type, setType] = useState("");
  const [concession, setConcession] = useState(false);
  return (
    <Form
      className="flex flex-wrap items-end gap-3"
      onSubmit={async (event) => {
        event.preventDefault();
        const typed = kind === "fee" && type ? { charge_type_id: type } : {};
        const given = kind === "credit" && concession ? { concession: true } : {};
        const body = { request_id: id, kind, amount, memo, starts_on: from, ...typed, ...given };
        const said = () => `${memo} of ${money(amount)} added every month.`;
        if (await record(`/api/rent/leases/${lease.id}/recurring-charges`, body, said)) {
          setId(requestId());
          setAmount("");
          setMemo("");
        }
      }}
    >
      <Select label="Every month, a" id={`recurring-kind-${lease.id}`} value={kind}
        onChange={(e) => setKind(e.target.value as "fee" | "credit")}>
        <option value="fee">Fee</option>
        <option value="credit">Credit</option>
      </Select>
      <Field label="Monthly amount" id={`recurring-amount-${lease.id}`} inputMode="decimal" required
        value={amount} onChange={(e) => setAmount(e.target.value)} />
      <Field label="First due on" id={`recurring-from-${lease.id}`} type="date" required value={from}
        onChange={(e) => setFrom(e.target.value)} />
      <Field label="Monthly, for" id={`recurring-memo-${lease.id}`} required maxLength={200}
        value={memo} onChange={(e) => setMemo(e.target.value)} />
      {kind === "fee" && (
        <ChargeTypeSelect id={`recurring-type-${lease.id}`} types={types} value={type} onChange={setType} />
      )}
      {kind === "credit" && <ConcessionBox id={`recurring-concession-${lease.id}`} checked={concession} onChange={setConcession} />}
      <Button type="submit" variant="secondary">
        Add every month
      </Button>
    </Form>
  );
}

// A new monthly rent from the first of a month, after written notice of a full month. A lease
// with an end date names the term that lets its rent change during it. Where the property's state
// asks more notice before an increase (src/pms/rent_notice.py, docs/law.md), the panel says so,
// counted from the day notice was given (docs/edge-cases.md D-065, D-066): a warning, not a
// refusal. A cap, or a city's rule, stays the company's to check.
export function RentChangeForm({ lease, record }: { lease: RentLease; record: Recorder }) {
  const [from, setFrom] = useState(earliestRentChange(companyDate()));
  const [amount, setAmount] = useState("");
  const [notice, setNotice] = useState(companyDay());
  const [served, setServed] = useState<RentChange["served_by"]>("mail");
  const [terms, setTerms] = useState("");
  const [warning, setWarning] = useState("");
  useEffect(() => {
    const day = /^\d{4}-\d{2}-\d{2}$/;
    setWarning("");
    if (!/^\d+(\.\d{1,2})?$/.test(amount.trim()) || Number(amount) <= 0 || !day.test(from) || !day.test(notice)) return;
    const run = latest();
    // How it was served counts: California adds five days for notice by mail (D-069).
    const asked = new URLSearchParams({
      effective_on: from, monthly_rent: amount.trim(), notice_given_on: notice, served_by: served,
    });
    api.get<{ warning: string | null } | null>(`/api/leasing/renewals/${lease.id}/rent-change-notice?${asked}`)
      .then(run.keep((rule) => setWarning(rule?.warning ?? "")))
      .catch(() => {});  // the API refuses an unfinished one; the save says why
    return run.stop;
  }, [lease.id, amount, from, notice, served]);
  return (
    <Form
      className="flex flex-wrap items-end gap-3"
      onSubmit={async (event) => {
        event.preventDefault();
        const body = {
          effective_on: from, monthly_rent: amount, notice_given_on: notice, served_by: served,
          lease_terms: terms || null,
        };
        const said = () => `Rent of ${money(amount)} a month from ${usDate(from)} recorded.`;
        if (await record(`/api/rent/leases/${lease.id}/rent-changes`, body, said)) {
          setAmount("");
          setTerms("");
        }
      }}
    >
      <Field label="New monthly rent" id={`rent-change-amount-${lease.id}`} inputMode="decimal" required
        value={amount} onChange={(e) => setAmount(e.target.value)} />
      <Field label="From (the first of a month)" id={`rent-change-from-${lease.id}`} type="date" required
        value={from} onChange={(e) => setFrom(e.target.value)} />
      <Field label="Written notice given on" id={`rent-change-notice-${lease.id}`} type="date" required
        value={notice} onChange={(e) => setNotice(e.target.value)} />
      <Select label="Served" id={`rent-change-served-${lease.id}`} value={served}
        onChange={(e) => setServed(e.target.value as RentChange["served_by"])}>
        <option value="mail">by mail</option>
        <option value="in person">in person</option>
        <option value="posted">posted at the unit</option>
        <option value="email">by email</option>
        <option value="other">another way</option>
      </Select>
      {lease.ends_on !== null && (
        <Field label="The lease term that allows it" id={`rent-change-terms-${lease.id}`} required
          maxLength={500} value={terms} onChange={(e) => setTerms(e.target.value)} />
      )}
      <Notice tone="info">{warning}</Notice>
      <Button type="submit" variant="secondary">
        Change rent
      </Button>
    </Form>
  );
}

// The day of the month the lease's rent is due, from the first of a month (the founder's review,
// q013): the rent run charges it on that day. A month whose rent is charged keeps its due date.
export function DueDayForm({ lease, record }: { lease: RentLease; record: Recorder }) {
  const [from, setFrom] = useState(nextMonthFirst(companyDate()));
  const [due, setDue] = useState(String(lease.rent_due_day));
  return (
    <Form
      className="flex flex-wrap items-end gap-3"
      onSubmit={async (event) => {
        event.preventDefault();
        const said = () => `Rent due on the ${ordinal(Number(due))} from ${usDate(from)}.`;
        await record(`/api/rent/leases/${lease.id}/due-day`, { starts_on: from, due_day: Number(due) }, said);
      }}
    >
      <Field label="Rent due on day" id={`due-day-${lease.id}`} type="number" min={1} max={28} required
        value={due} onChange={(e) => setDue(e.target.value)} />
      <Field label="From (the first of a month)" id={`due-day-from-${lease.id}`} type="date" required
        value={from} onChange={(e) => setFrom(e.target.value)} />
      <Button type="submit" variant="secondary">
        Change due day
      </Button>
    </Form>
  );
}

// The company's security-deposit trust bank accounts: with more than one, staff pick the one a
// deposit goes in (the API takes the only one when there is one).
function useDepositAccounts(): Named[] {
  const [accounts, setAccounts] = useState<Named[]>([]);
  useEffect(() => {
    api.get<Portfolio>("/api/setup")
      .then((books) => setAccounts(books.bank_accounts.filter((b) => b.kind === "security_deposit")))
      .catch(() => setAccounts([]));
  }, []);
  return accounts;
}

export function DepositForm({ lease, record }: { lease: RentLease; record: Recorder }) {
  const accounts = useDepositAccounts();
  const [bank, setBank] = useState("");
  const [id, setId] = useState(requestId);
  const [tenant, setTenant] = useState(lease.tenants[0]?.id ?? "");
  // What the signed lease asked and is not held yet, to start from (q036).
  const owing = lease.deposit_asked && Number(lease.deposit_asked.to_receive) > 0 ? lease.deposit_asked.to_receive : "";
  const [amount, setAmount] = useState(owing);
  const [on, setOn] = useState(companyDay());
  const [kind, setKind] = useState<DepositKind>("security");
  const label = DEPOSIT_KINDS.find((k) => k.value === kind)?.label ?? "Deposit";
  return (
    <Form
      className="flex flex-wrap items-end gap-3"
      onSubmit={async (event) => {
        event.preventDefault();
        const chosen = accounts.length > 1 ? { bank_account_id: bank || accounts[0]!.id } : {};
        const body = { request_id: id, tenant_id: tenant, amount, received_on: on, kind, ...chosen };
        if (await record("/api/rent/deposits", body, () => `${label} of ${money(amount)} held.`)) {
          setId(requestId());
          setAmount("");
        }
      }}
    >
      <Select label="Deposit from" id={`deposit-tenant-${lease.id}`} value={tenant}
        onChange={(e) => setTenant(e.target.value)}>
        {lease.tenants.map((t) => (
          <option key={t.id} value={t.id}>
            {t.name}
          </option>
        ))}
      </Select>
      {/* A pet or key deposit is held apart from the security deposit (migration 0092); an
          assistance animal takes no pet deposit, which the API refuses. */}
      <Select label="Kind of deposit" id={`deposit-kind-${lease.id}`} value={kind}
        onChange={(e) => setKind(e.target.value as DepositKind)}>
        {DEPOSIT_KINDS.map((k) => <option key={k.value} value={k.value}>{k.label}</option>)}
      </Select>
      {accounts.length > 1 && (
        <Select label="Deposit account" id={`deposit-bank-${lease.id}`} value={bank || accounts[0]!.id}
          onChange={(e) => setBank(e.target.value)}>
          {accounts.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
        </Select>
      )}
      <Field label="Deposit received" id={`deposit-${lease.id}`} inputMode="decimal" required
        value={amount} onChange={(e) => setAmount(e.target.value)} />
      <Field label="Deposit received on" id={`deposit-on-${lease.id}`} type="date" required value={on}
        onChange={(e) => setOn(e.target.value)} />
      <Button type="submit" variant="secondary">
        Record deposit
      </Button>
    </Form>
  );
}

// A payment hold placed when an eviction is filed: from its first day a payment is refused unless
// staff accept it past the hold.
export function HoldForm({ lease, record }: { lease: RentLease; record: Recorder }) {
  const [since, setSince] = useState(companyDay());
  const [reason, setReason] = useState("Eviction filed");
  return (
    <Form className="flex flex-col gap-3" onSubmit={(event) => {
      event.preventDefault();
      return record<Hold>(`/api/rent/leases/${lease.id}/holds`, { starts_on: since, reason },
        (hold) => `On a payment hold since ${usDate(hold.starts_on)}.`).then(() => undefined);
    }}>
      <Field label="Hold payments from" id={`hold-since-${lease.id}`} type="date" required value={since}
        onChange={(e) => setSince(e.target.value)} />
      <Field label="Why" id={`hold-why-${lease.id}`} required maxLength={500} value={reason}
        onChange={(e) => setReason(e.target.value)} />
      <p className="text-sm text-ink-muted">From then on a payment is refused unless you accept it past the hold.</p>
      <div>
        <Button type="submit" says="Rent and late fees are still charged, but no rent reminder or late notice is emailed while it holds.">
          Place hold
        </Button>
      </div>
    </Form>
  );
}

export function ReleaseForm({ hold, record }: { hold: Hold; record: Recorder }) {
  const [ends, setEnds] = useState(companyDay());
  return (
    <Form className="flex flex-col gap-3" onSubmit={(event) => {
      event.preventDefault();
      return record<Hold>(`/api/rent/holds/${hold.id}/release`, { ends_on: ends },
        (released) => `The payment hold is released from ${usDate(released.ends_on ?? ends)}.`).then(() => undefined);
    }}>
      <p className="text-base text-ink">On hold since {usDate(hold.starts_on)}: {hold.reason}</p>
      <Field label="Accept payments again from" id={`release-${hold.id}`} type="date" required value={ends}
        onChange={(e) => setEnds(e.target.value)} />
      <div>
        <Button type="submit">
          Release hold
        </Button>
      </div>
    </Form>
  );
}

// An open charge as a row; Waive is in its ⋯ menu and asks how much (all that is open, at first)
// and why before it is recorded, since it takes the charge off what the lease owes for good.
export function OpenChargeRow({ charge, record }: { charge: OpenCharge; record: Recorder }) {
  const [asking, setAsking] = useState(false);
  const [amount, setAmount] = useState(charge.open);
  const [reason, setReason] = useState("");
  const what = charge.memo ?? (charge.kind === "rent" ? "Rent" : "Fee");
  return (
    <li className="flex flex-wrap items-center justify-between gap-2 py-1">
      <span>{chargeLabel(charge)}</span>
      {asking ? (
        <Form className="flex flex-wrap items-end gap-2" onSubmit={async (event) => {
          event.preventDefault();
          const done = await record<{ amount: string }>(`/api/rent/charges/${charge.id}/waive`,
            { amount, reason }, (answer) => `Waived ${money(answer.amount)} of ${what}.`);
          if (done) setAsking(false);
        }}>
          <Field label="Amount to waive" id={`waive-${charge.id}`} inputMode="decimal" required
            value={amount} onChange={(e) => setAmount(e.target.value)} />
          <Field label="Why" id={`waive-why-${charge.id}`} required maxLength={500}
            value={reason} onChange={(e) => setReason(e.target.value)} />
          <Button type="submit" variant="danger" size="sm"
            says="Takes it off what the lease owes for good, as a credit; your reason is kept with it. No money moves.">
            Waive {money(amount)}
          </Button>
          <Button type="button" variant="ghost" size="sm" onClick={() => setAsking(false)}>Cancel</Button>
        </Form>
      ) : (
        <RowMenu label={`${what} due ${usDate(charge.due_on)}`}
          actions={[{ label: "Waive", danger: true, onSelect: () => setAsking(true) }]} />
      )}
    </li>
  );
}
