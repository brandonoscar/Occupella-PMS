// Stripe Connect as the API sends it (src/pms/api/connect.py, docs/adr/0014-stripe-connect.md),
// and how it reads.
import { money } from "./money";

export type Method = "ach" | "card";
export type FeePayer = "company" | "tenant";

export const CONNECT = "/api/payments/connect";

// An operating trust bank account's Stripe account (docs/edge-cases.md P-034, P-169): one Stripe
// account pays out to one bank account, so each has its own.
export type BankConnection = {
  bank_account_id: string;
  bank_account: string;
  // The last four of the trust bank account's own number, as the company recorded it.
  bank_last4: string | null;
  connected: boolean;
  account_ends: string | null;
  charges_enabled: boolean;
  payouts_enabled: boolean;
  details_submitted: boolean;
  requirements_due: string[];
  // Where Stripe pays out, as Stripe said it ("stripe") or an admin typed it ("typed").
  payout_last4: string | null;
  payout_source: "stripe" | "typed" | null;
  payout_ok: boolean;
  using: boolean;
  why_not: "off" | "no stripe account" | "payout bank doesn't match" | null;
  connected_at: string | null;
  connected_by: string | null;
};

// Company setup: the company's Stripe accounts, one per operating trust bank account.
export type ConnectView = {
  offered: boolean;
  platform: string | null;
  live: boolean;
  banks: BankConnection[];
  may_change: boolean;
  fees: { method: Method; words: string }[];
  card_fee_payer: FeePayer;
  card_fee_changed_at: string | null;
  rules: { state: string; says: string; card: "banned" | "capped" | "allowed" }[];
  card_max: string;
};

// A tenant's ways to pay a lease through Connect, and what each costs them for an amount.
export type MethodTerms = {
  method: Method;
  fee_payer: FeePayer;
  why_company: string | null;
  tenant_fee: string | null;
  total: string | null;
};
export type LeaseMethods = { connect: boolean; card_max: string; methods: MethodTerms[]; autopay: MethodTerms[] };
// Whether any of an owner's property accounts take money through Connect, and which: each through
// the Stripe account of the trust bank account it sits in.
export type OwnerMethods = { connect: boolean; accounts?: string[]; card_max: string };

// A trust bank account's Stripe pages (src/pms/api/connect.py).
export const bankPath = (bankId: string, path = "") => `${CONNECT}/banks/${bankId}${path}`;

export const METHOD_NAMES: Record<Method, string> = { ach: "Bank account", card: "Card" };

// Where a trust bank account's Stripe account stands, in a line.
export function connectLine(bank: BankConnection): string {
  if (!bank.connected) return "Not connected. Connect a Stripe account to take this account's rent by bank and card.";
  if (!bank.charges_enabled) return "Connected, but Stripe needs more before it takes payments. Continue setup.";
  if (!bank.payout_ok) return `Connected: Stripe account ending in ${bank.account_ends}. No payments online yet.`;
  if (bank.using) return `Connected: Stripe account ending in ${bank.account_ends}. Payments go through it.`;
  return `Connected: Stripe account ending in ${bank.account_ends}.`;
}

// Whether Stripe pays out to the trust account, in plain words (docs/edge-cases.md P-169).
export function payoutLine(bank: BankConnection): string {
  if (!bank.connected) return "";
  if (bank.bank_last4 === null) {
    return "Record this trust account's last four: payments go online only once Stripe pays out to it.";
  }
  if (bank.payout_last4 === null) {
    return "Stripe hasn't shown where it pays out. Check your Stripe dashboard and confirm the last four of its payout bank account.";
  }
  if (!bank.payout_ok) {
    return `Stripe pays out to an account ending in ${bank.payout_last4}, not this trust account (ending in ${bank.bank_last4}). `
      + "No payments online until it pays out here: change the payout bank in your Stripe dashboard.";
  }
  const said = bank.payout_source === "typed" ? "as you confirmed from your Stripe dashboard" : "as Stripe says";
  return `Stripe pays out to this trust account (ending in ${bank.bank_last4}), ${said}.`;
}

// "Occupella's fee: bank $0.50, card $0.50 a payment."
export function feesLine(view: ConnectView): string {
  const byMethod = view.fees.map((fee) => `${fee.method === "ach" ? "bank" : "card"} ${fee.words}`);
  return `Occupella's fee: ${byMethod.join(", ")} a payment, kept with Stripe's out of what reaches your trust account.`;
}

// What Stripe still needs, in Stripe's own words for each ("external_account", ...), or none.
export function requirementsLine(bank: BankConnection): string {
  if (bank.requirements_due.length === 0) return "";
  return `Stripe still needs: ${bank.requirements_due.join(", ")}.`;
}

// The card fee choice in words.
export function cardFeeLine(view: ConnectView): string {
  return view.card_fee_payer === "tenant"
    ? "Tenants pay the card fee by credit card, shown before they pay, where their state allows it and never on autopay."
    : "The company pays the card fee.";
}

// "$1,000.00 + $30.00 card fee = $1,030.00", "$1,000.00, no fee", or "$1,000.00; the company pays the card fee".
export function methodLine(terms: MethodTerms, amount: string): string {
  if (terms.tenant_fee === null || terms.total === null) return "";
  const kind = terms.method === "card" ? "card fee" : "processing fee";
  if (terms.tenant_fee === "0.00") return `${money(amount)}, no fee`;
  return `${money(amount)} + ${money(terms.tenant_fee)} ${kind} = ${money(terms.total)}`;
}
