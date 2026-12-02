import { describe, expect, it } from "vitest";
import type { BankConnection, ConnectView } from "./connect";
import { bankPath, cardFeeLine, connectLine, feesLine, methodLine, payoutLine, requirementsLine } from "./connect";

const BANK: BankConnection = {
  bank_account_id: "b1",
  bank_account: "Operating trust",
  bank_last4: "1111",
  connected: true,
  account_ends: "a1b2",
  charges_enabled: true,
  payouts_enabled: true,
  details_submitted: true,
  requirements_due: [],
  payout_last4: "1111",
  payout_source: "stripe",
  payout_ok: true,
  using: true,
  why_not: null,
  connected_at: "2026-11-13T15:00:00Z",
  connected_by: "Staff 1",
};

const VIEW: ConnectView = {
  offered: true,
  platform: "fake_connect",
  live: false,
  banks: [BANK],
  may_change: true,
  fees: [
    { method: "ach", words: "$0.50" },
    { method: "card", words: "$0.50" },
  ],
  card_fee_payer: "company",
  card_fee_changed_at: null,
  rules: [],
  card_max: "10000.00",
};

describe("Stripe Connect in words", () => {
  it("says where a trust account's Stripe account stands", () => {
    expect(connectLine(BANK)).toBe("Connected: Stripe account ending in a1b2. Payments go through it.");
    expect(connectLine({ ...BANK, using: false, charges_enabled: false })).toBe(
      "Connected, but Stripe needs more before it takes payments. Continue setup.",
    );
    expect(connectLine({ ...BANK, connected: false, using: false })).toBe(
      "Not connected. Connect a Stripe account to take this account's rent by bank and card.",
    );
    expect(connectLine({ ...BANK, payout_ok: false, using: false })).toBe(
      "Connected: Stripe account ending in a1b2. No payments online yet.",
    );
    expect(connectLine({ ...BANK, using: false })).toBe("Connected: Stripe account ending in a1b2.");
    expect(bankPath("b1", "/start")).toBe("/api/payments/connect/banks/b1/start");
  });

  it("says in plain words whether Stripe pays out to the trust account (P-169)", () => {
    expect(payoutLine(BANK)).toBe("Stripe pays out to this trust account (ending in 1111), as Stripe says.");
    expect(payoutLine({ ...BANK, payout_source: "typed" })).toBe(
      "Stripe pays out to this trust account (ending in 1111), as you confirmed from your Stripe dashboard.",
    );
    expect(payoutLine({ ...BANK, payout_last4: "9999", payout_ok: false })).toBe(
      "Stripe pays out to an account ending in 9999, not this trust account (ending in 1111). "
        + "No payments online until it pays out here: change the payout bank in your Stripe dashboard.",
    );
    expect(payoutLine({ ...BANK, payout_last4: null, payout_source: null, payout_ok: false })).toContain(
      "Stripe hasn't shown where it pays out",
    );
    expect(payoutLine({ ...BANK, bank_last4: null, payout_ok: false })).toBe(
      "Record this trust account's last four: payments go online only once Stripe pays out to it.",
    );
    expect(payoutLine({ ...BANK, connected: false })).toBe("");
  });

  it("says Occupella's fee, what Stripe still needs and who pays the card fee", () => {
    expect(feesLine(VIEW)).toBe(
      "Occupella's fee: bank $0.50, card $0.50 a payment, kept with Stripe's out of what reaches your trust account.",
    );
    expect(requirementsLine(BANK)).toBe("");
    expect(requirementsLine({ ...BANK, requirements_due: ["external_account"] })).toBe(
      "Stripe still needs: external_account.",
    );
    expect(cardFeeLine(VIEW)).toBe("The company pays the card fee.");
    expect(cardFeeLine({ ...VIEW, card_fee_payer: "tenant" })).toContain("by credit card");
  });

  it("shows what a tenant pays by each way before they go", () => {
    const card = { method: "card" as const, fee_payer: "tenant" as const, why_company: null, tenant_fee: "30.00", total: "1030.00" };
    expect(methodLine(card, "1000.00")).toBe("$1,000.00 + $30.00 card fee = $1,030.00");
    expect(methodLine({ ...card, method: "ach", tenant_fee: "5.50", total: "1005.50" }, "1000.00")).toBe(
      "$1,000.00 + $5.50 processing fee = $1,005.50",
    );
    expect(methodLine({ ...card, fee_payer: "company", tenant_fee: "0.00", total: "1000.00" }, "1000.00")).toBe(
      "$1,000.00, no fee",
    );
    expect(methodLine({ ...card, tenant_fee: null, total: null }, "1000.00")).toBe("");
  });
});
