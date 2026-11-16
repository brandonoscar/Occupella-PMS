import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { BankConnection } from "../connect";
import { StripeAccountCard } from "./StripeAccountCard";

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
const PATH = "/api/payments/connect/banks/b1";

function server(...banks: (BankConnection | { status: number; detail: string })[]) {
  const fetch = vi.fn(async (path: string, init?: RequestInit) => {
    if (path.endsWith("/start")) return new Response(JSON.stringify({ url: "/pay/fake-connect#fake_acct_a1b2c3" }));
    if (path.endsWith("/disconnect")) return new Response(null, { status: 204 });
    const next = banks.length > 1 ? banks.shift() : banks[0];
    if (next && "status" in next) return new Response(JSON.stringify({ detail: next.detail }), { status: next.status });
    void init;
    return new Response(JSON.stringify(next));
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

describe("StripeAccountCard", () => {
  it("lets an admin record the trust account's last four and connect its Stripe account", async () => {
    const fetch = server(BANK, { ...BANK, bank_last4: "1111" });
    const assign = vi.fn();
    vi.stubGlobal("location", { ...window.location, assign });
    render(<StripeAccountCard bankId="b1" mayChange />);
    expect((await screen.findByTestId("bank-connect-status")).textContent).toBe(
      "Not connected. Connect a Stripe account to take this account's rent by bank and card.",
    );
    const save = screen.getByRole("button", { name: "Save last four" }) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("This trust account's last four"), { target: { value: "11a1" } });
    expect(save.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("This trust account's last four"), { target: { value: "1111" } });
    fireEvent.click(save);
    await vi.waitFor(() => expect(screen.getByText("Saved this trust account's last four.")).toBeTruthy());
    const posted = fetch.mock.calls.find(([path]) => path === `${PATH}/last-four`);
    expect(JSON.parse(String(posted?.[1]?.body))).toEqual({ last4: "1111" });
    fireEvent.click(screen.getByRole("button", { name: "Connect Stripe" }));
    await vi.waitFor(() => expect(assign).toHaveBeenCalledWith("/pay/fake-connect#fake_acct_a1b2c3"));
    expect(fetch.mock.calls.some(([path, init]) => path === `${PATH}/start` && init?.method === "POST")).toBe(true);
  });

  it("says Stripe pays out to another bank, and Stripe's word holds over typing one", async () => {
    server({ ...BANK, connected: true, account_ends: "c3d4", charges_enabled: true, bank_last4: "1111",
      payout_last4: "9999", payout_source: "stripe", why_not: "payout bank doesn't match" });
    render(<StripeAccountCard bankId="b1" mayChange />);
    const said = await screen.findByTestId("payout-bank");
    expect(within(said).getByRole("alert").textContent).toContain("Stripe pays out to an account ending in 9999");
    expect(screen.getByText("No payments online")).toBeTruthy();
    expect(screen.queryByLabelText(/Payout bank's last four/)).toBeNull();
    expect(screen.getByRole("button", { name: "Continue setup" })).toBeTruthy();
  });

  it("lets an admin confirm the payout bank from the Stripe dashboard where Stripe doesn't show it", async () => {
    const fetch = server(
      { ...BANK, connected: true, account_ends: "c3d4", charges_enabled: true, bank_last4: "1111" },
      { ...BANK, connected: true, account_ends: "c3d4", charges_enabled: true, bank_last4: "1111",
        payout_last4: "1111", payout_source: "typed", payout_ok: true, using: true, why_not: null },
    );
    render(<StripeAccountCard bankId="b1" mayChange />);
    expect((await screen.findByTestId("payout-bank")).textContent).toContain("Stripe hasn't shown where it pays out");
    fireEvent.change(screen.getByLabelText(/Payout bank's last four/), { target: { value: "1111" } });
    fireEvent.click(screen.getByRole("button", { name: "Confirm payout bank" }));
    const dialog = await screen.findByRole("alertdialog");
    expect(dialog.textContent).toContain("ending in 1111");
    fireEvent.click(within(dialog).getByRole("button", { name: "Confirm payout bank" }));
    await vi.waitFor(() => expect(screen.getByText("Confirmed where Stripe pays out.")).toBeTruthy());
    const posted = fetch.mock.calls.find(([path]) => path === `${PATH}/payout-bank`);
    expect(JSON.parse(String(posted?.[1]?.body))).toEqual({ last4: "1111" });
    await vi.waitFor(() => expect(screen.getByTestId("payout-bank").textContent).toContain(
      "as you confirmed from your Stripe dashboard",
    ));
  });

  it("asks Stripe on the admin's return from onboarding, and a clerk only sees", async () => {
    vi.stubGlobal("location", { ...window.location, search: "?connect=back" });
    const fetch = server({ ...BANK, connected: true, account_ends: "a1b2", charges_enabled: true, bank_last4: "1111",
      payout_last4: "1111", payout_source: "stripe", payout_ok: true, using: true, why_not: null,
      connected_at: "2026-11-15T12:00:00Z", connected_by: "Admin 1" });
    render(<StripeAccountCard bankId="b1" mayChange={false} />);
    expect((await screen.findByTestId("bank-connect-status")).textContent).toContain("Payments go through it");
    expect(fetch.mock.calls[0]?.[0]).toBe(`${PATH}/refresh`);
    expect(screen.getByText("Connected 11/15/2026 by Admin 1.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Continue setup" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Disconnect" })).toBeNull();
  });

  it("disconnects after asking first", async () => {
    const fetch = server({ ...BANK, connected: true, account_ends: "a1b2", charges_enabled: true });
    render(<StripeAccountCard bankId="b1" mayChange />);
    fireEvent.click(await screen.findByRole("button", { name: "Disconnect" }));
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Disconnect" }));
    await vi.waitFor(() => expect(screen.getByText("Disconnected the Stripe account.")).toBeTruthy());
    expect(fetch.mock.calls.some(([path]) => path === `${PATH}/disconnect`)).toBe(true);
  });

  it("shows nothing on a server that doesn't offer Connect, and any other refusal in words", async () => {
    server({ status: 404, detail: "This server doesn't offer Stripe Connect." });
    const { container } = render(<StripeAccountCard bankId="b1" mayChange />);
    await vi.waitFor(() => expect(container.textContent).toBe(""));
    cleanup();
    server({ status: 404, detail: "no such operating trust bank account" });
    render(<StripeAccountCard bankId="b1" mayChange />);
    expect((await screen.findByRole("alert")).textContent).toContain("no such operating trust bank account");
  });
});
