import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { BankConnection, ConnectView } from "../connect";
import { ConnectCard } from "./ConnectCard";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const BANK: BankConnection = {
  bank_account_id: "b1",
  bank_account: "LLC one trust",
  bank_last4: null,
  connected: false,
  account_ends: null,
  charges_enabled: false,
  payouts_enabled: false,
  details_submitted: false,
  requirements_due: [],
  payout_last4: null,
  payout_source: null,
  payout_ok: false,
  using: false,
  why_not: "off",
  connected_at: null,
  connected_by: null,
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

function server(...views: ConnectView[]) {
  const fetch = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.endsWith("/card-fees")) return new Response(null, { status: 204 });
    if (init?.method === "POST") return new Response(null, { status: 204 });
    return new Response(JSON.stringify(views.length > 1 ? views.shift() : views[0]));
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

describe("ConnectCard", () => {
  it("shows nothing on a server that doesn't offer Connect", async () => {
    const fetch = server({ ...VIEW, offered: false });
    const { container } = render(<ConnectCard />);
    await vi.waitFor(() => expect(fetch).toHaveBeenCalled());
    await vi.waitFor(() => expect(container.textContent).toBe(""));
  });

  it("lists each operating trust account's Stripe account, each connected from its own page", async () => {
    server({
      ...VIEW,
      banks: [
        { ...BANK, bank_account_id: "b1", bank_account: "LLC one trust", connected: true, account_ends: "c3d4",
          charges_enabled: true, payouts_enabled: true, bank_last4: "1111", payout_last4: "1111",
          payout_source: "stripe", payout_ok: true, using: true, why_not: null },
        { ...BANK, bank_account_id: "b2", bank_account: "LLC two trust" },
      ],
    });
    render(<ConnectCard />);
    const list = await screen.findByRole("list", { name: "Stripe accounts" });
    const rows = within(list).getAllByRole("listitem");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]!).getByRole("link", { name: "LLC one trust" }).getAttribute("href"))
      .toBe("/bank-accounts/b1?tab=online");
    expect(within(rows[0]!).getByTestId("connect-status").textContent)
      .toBe("Connected: Stripe account ending in c3d4. Payments go through it.");
    expect(within(rows[0]!).getByText("Takes payments")).toBeTruthy();
    expect(within(rows[1]!).getByTestId("connect-status").textContent)
      .toBe("Not connected. Connect a Stripe account to take this account's rent by bank and card.");
    expect(screen.getByTestId("connect-fees").textContent).toContain("bank $0.50, card $0.50");
    // Connecting happens on each bank account's page, not here.
    expect(screen.queryByRole("button", { name: "Connect Stripe" })).toBeNull();
  });

  it("says in plain words where Stripe pays out to another bank, and what Stripe still needs", async () => {
    server({
      ...VIEW,
      banks: [{ ...BANK, connected: true, account_ends: "c3d4", charges_enabled: true, bank_last4: "1111",
        payout_last4: "9999", payout_source: "stripe", why_not: "payout bank doesn't match",
        requirements_due: ["external_account"] }],
    });
    render(<ConnectCard />);
    expect((await screen.findByRole("alert")).textContent).toContain(
      "Stripe pays out to an account ending in 9999, not this trust account (ending in 1111).",
    );
    expect(screen.getByText("No payments online")).toBeTruthy();
    expect(screen.getByTestId("connect-requirements").textContent).toBe("Stripe still needs: external_account.");
  });

  it("says to add an operating trust account first when there is none", async () => {
    server({ ...VIEW, banks: [] });
    render(<ConnectCard />);
    expect((await screen.findByTestId("connect-status")).textContent).toContain("Add an operating trust account");
  });

  it("saves who pays the card fee and shows each state's rule", async () => {
    const fetch = server({
      ...VIEW,
      rules: [{ state: "CT", says: "Connecticut General Statutes 42-133ff bans a card surcharge", card: "banned" }],
    });
    render(<ConnectCard />);
    const rules = await screen.findByRole("list", { name: "State rules on card fees" });
    expect(within(rules).getByText(/CT: Connecticut General Statutes 42-133ff bans a card surcharge/)).toBeTruthy();
    expect(within(rules).getByText(/Card fees there are the company's/)).toBeTruthy();
    const save = screen.getByRole("button", { name: "Save card fee" }) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Who pays the card fee"), { target: { value: "tenant" } });
    fireEvent.click(save);
    await vi.waitFor(() => expect(screen.getByText("Saved who pays the card fee.")).toBeTruthy());
    const post = fetch.mock.calls.find(([path]) => path === "/api/payments/connect/card-fees");
    expect(JSON.parse(String(post?.[1]?.body))).toEqual({ card_fee_payer: "tenant" });
  });

  it("shows what the server holds once the save comes back, and keeps a choice not yet saved", async () => {
    server(VIEW, { ...VIEW, card_fee_payer: "tenant" });
    render(<ConnectCard />);
    const choice = (await screen.findByLabelText("Who pays the card fee")) as HTMLSelectElement;
    fireEvent.change(choice, { target: { value: "tenant" } });
    expect(choice.value).toBe("tenant");
    fireEvent.click(screen.getByRole("button", { name: "Save card fee" }));
    await vi.waitFor(() => expect(screen.getByTestId("card-fees").textContent).not.toBe("The company pays the card fee."));
    const saved = screen.getByLabelText("Who pays the card fee") as HTMLSelectElement;
    expect(saved.value).toBe("tenant");
    expect((screen.getByRole("button", { name: "Save card fee" }) as HTMLButtonElement).disabled).toBe(true);
  });
});
