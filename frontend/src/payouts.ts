import { money, usDate } from "./money";
import type { PayoutMethod } from "./payables";

// Paying owners and vendors (ADR 0010 phase 1b; src/pms/api/payouts.py): the draw day, how each
// owner is paid, payees' bank accounts (only their last four ever come back), what a trust bank
// account's bank asks in an ACH file, the draws prepared on the draw day, and the files of
// payouts recorded together: an ACH file for the bank and checks to print.

export type DrawDay = { draw_day: number | null; changed_at: string | null; changed_by: string | null };
export const DRAW_DAY = "/api/payouts/draw-day";

export type BankShown = {
  routing_number: string;
  account_type: "checking" | "savings";
  last4: string;
  holder_name: string;
  recorded_at: string;
  recorded_by: string | null;
};
// An owner's last ACH draw the bank returned, until their bank account or way of being paid is
// recorded again (migration 20261116000400): the next ACH draw asks staff to check it first.
export type AchReturned = { on: string; reason: string };
export type Payee = { method: PayoutMethod | null; bank: BankShown | null; ach_returned?: AchReturned | null };

// A payout that came back into trust: returned by the bank (ACH), or its check voided and not
// reissued.
export type CameBack = { cause: "bank return" | "check void"; on: string; reason: string; recorded_by: string };
// A check voided: the number voided and the one it was reissued as (none: void only).
export type VoidedCheck = { number: string | null; reissued_as: string | null; on: string; reason: string; recorded_by: string };
// A payout (an owner's draw or a bill's payment), how it went and what became of it.
export type Sent = {
  transfer_id: string;
  kind: "draw" | "bill";
  paid_on: string;
  amount: string;
  method: PayoutMethod | null;
  check_number: string | null;
  payee: string;
  owner_id: string | null;
  vendor_id: string | null;
  bill_id: string | null;
  detail: string;
  bank_account: string;
  run_id: string | null;
  came_back: CameBack | null;
  voided_checks: VoidedCheck[];
  status: "paid" | "returned" | "void";
};

export type BankSettings = {
  bank_account_id: string;
  bank_routing_number: string | null;
  bank_name: string | null;
  origin_id: string | null;
  origin_name: string | null;
  company_id: string | null;
  company_name: string | null;
  first_check_number: number | null;
  ach_ready: boolean;
  next_check_number: number;
  changed_at: string | null;
  changed_by: string | null;
};

export type DrawLine = {
  account: string;
  owner_id: string;
  owner: string;
  property: string;
  amount: string;
  available_now: string;
  method: PayoutMethod;
};
export type DrawRun = { id: string; month: string; prepared_on: string; lines: DrawLine[]; total: string };

export type PayoutRun = {
  id: string;
  kind: "owners" | "bills";
  method: PayoutMethod;
  bank_account_id: string;
  bank_account: string;
  paid_on: string;
  payouts: number;
  total: string;
  recorded_by: string | null;
  recorded_at: string;
  downloads: number;
};

// The path of a payout's own actions: a draw's, or a bill payment's.
export function sentPath(kind: Sent["kind"], transferId: string): string {
  return `/api/payouts/${kind === "draw" ? "draws" : "bill-payments"}/${transferId}`;
}

// "Returned by the bank 11/14/2026: Account closed", "Check void 11/14/2026: Lost", or what
// became of each check voided and reissued: a payout's story after it was paid.
export function sentStory(sent: { came_back: CameBack | null; voided_checks: VoidedCheck[] }): string[] {
  const lines = sent.voided_checks
    .filter((v) => v.reissued_as)
    .map((v) => `${v.number ? `Check ${v.number}` : "The check"} voided ${usDate(v.on)} (${v.reason}), reissued as ${v.reissued_as}`);
  if (sent.came_back) {
    const what = sent.came_back.cause === "bank return" ? "Returned by the bank" : "Check void";
    lines.push(`${what} ${usDate(sent.came_back.on)}: ${sent.came_back.reason}`);
  }
  return lines;
}

// "The bank returned their last ACH draw on 11/14/2026 (Account closed): check their bank
// account before paying them by ACH again."
export function achReturnedLine(name: string, returned: AchReturned): string {
  return `The bank returned ${name}'s last ACH draw on ${usDate(returned.on)} (${returned.reason}): check their bank account before paying them by ACH again.`;
}

// How a payout leaves, as staff read it: ACH, not EFT.
export function methodWord(method: PayoutMethod): string {
  return method === "EFT" ? "ACH" : "Check";
}

// "Checking ····6789, routing 001234561, Owner 1": a bank account as it shows, never whole.
export function bankLine(bank: BankShown): string {
  const kind = bank.account_type === "savings" ? "Savings" : "Checking";
  return `${kind} ····${bank.last4}, routing ${bank.routing_number}, ${bank.holder_name}`;
}

// "Prepared 10/15/2026 for 3 owner accounts, $1,200.00": the draws waiting on the draw day.
export function drawRunLine(run: DrawRun): string {
  const n = run.lines.length;
  return `Prepared ${usDate(run.prepared_on)} for ${n} owner account${n === 1 ? "" : "s"}, ${money(run.total)}.`;
}

// The draws prepared on the draw day, as Pay owners and the Dashboard choose them: what each had
// available then, or less if it has less now; one with nothing available now is left out.
export function drawChoices(run: DrawRun): Record<string, string> {
  const chosen: Record<string, string> = {};
  for (const line of run.lines) {
    const now = Number(line.available_now) < Number(line.amount) ? line.available_now : line.amount;
    if (Number(now) > 0) chosen[line.account] = now;
  }
  return chosen;
}

// Where a run's file downloads from.
export function runFile(run: Pick<PayoutRun, "id" | "method">): { href: string; label: string } {
  return run.method === "EFT"
    ? { href: `/api/payouts/runs/${run.id}/ach`, label: "Download the ACH file" }
    : { href: `/api/payouts/runs/${run.id}/checks`, label: "Print the checks" };
}
