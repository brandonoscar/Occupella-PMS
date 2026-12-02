import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Sent } from "../payouts";
import { achReturnedLine, sentPath, sentStory } from "../payouts";
import { previewQuestion } from "../reconcile";
import { SentPayouts } from "./PayoutsSent";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const sent = (over: Partial<Sent>): Sent => ({
  transfer_id: "t1", kind: "draw", paid_on: "2026-11-10", amount: "400.00", method: "EFT",
  check_number: null, payee: "Owner 1", owner_id: "o1", vendor_id: null, bill_id: null,
  detail: "Owner draw, Property 1", bank_account: "Operating", run_id: null, came_back: null,
  voided_checks: [], status: "paid", ...over,
});

const SENT: Sent[] = [
  sent({}),
  sent({
    transfer_id: "t2", kind: "bill", amount: "150.00", method: "check", check_number: "5002",
    payee: "Vendor 1", owner_id: null, vendor_id: "v1", bill_id: "b1", detail: "Bill PLB-1", run_id: "r1",
    voided_checks: [{ number: "5001", reissued_as: "5002", on: "2026-11-12", reason: "Lost in the mail", recorded_by: "Staff 1" }],
  }),
  sent({
    transfer_id: "t3", amount: "60.00", status: "returned",
    came_back: { cause: "bank return", on: "2026-11-13", reason: "Account closed", recorded_by: "Staff 1" },
  }),
];

function server(answers: Record<string, unknown> = {}, refuse: Record<string, string> = {}) {
  const fetch = vi.fn(async (path: string, init?: RequestInit) => {
    if (init?.method !== "POST") return new Response(JSON.stringify(answers.list ?? SENT), { status: 200 });
    if (path in refuse) return new Response(JSON.stringify({ detail: refuse[path] }), { status: 409 });
    return new Response(JSON.stringify(answers[path] ?? SENT[0]), { status: 201 });
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

const posted = (fetch: ReturnType<typeof server>) =>
  fetch.mock.calls
    .filter(([, init]) => init?.method === "POST")
    .map(([path, init]) => [path, JSON.parse(String(init?.body))]);

function cells(table: HTMLElement) {
  return within(table).getAllByRole("row").slice(1).map((row) =>
    within(row).getAllByRole("cell").map((cell) => cell.textContent));
}

describe("SentPayouts", () => {
  it("lists each payout with how it went, its state and what came of its check", async () => {
    const fetch = server();
    render(<SentPayouts query={{ owner_id: "o1" }} title="Draws" />);
    const table = await screen.findByRole("table", { name: "Draws" });

    expect(cells(table)).toEqual([
      ["11/10/2026", "Owner 1", "Owner draw, Property 1", "ACH", "$400.00", "Paid", ""],
      ["11/10/2026", "Vendor 1", "Bill PLB-1", "Check 5002PrintCheck 5001 voided 11/12/2026 (Lost in the mail), reissued as 5002", "$150.00", "Paid", ""],
      ["11/10/2026", "Owner 1", "Owner draw, Property 1", "ACHReturned by the bank 11/13/2026: Account closed", "$60.00", "Returned", ""],
    ]);
    expect(fetch.mock.calls[0]?.[0]).toBe("/api/payouts/sent?owner_id=o1");
    expect(within(table).getByRole("link", { name: "Print" }).getAttribute("href"))
      .toBe("/api/payouts/runs/r1/checks?number=5002");
    // A payout that came back has nothing more to do.
    expect(within(table).getAllByRole("button", { name: /Actions for/ })).toHaveLength(2);
  });

  it("records an ACH payout returned by the bank, after asking with the amount, once", async () => {
    const fetch = server({ "/api/payouts/draws/t1/returned": SENT[2] });
    render(<SentPayouts query={{ kind: "owners" }} title="Owner draws paid" />);
    fireEvent.click(await screen.findByRole("button", { name: "Actions for Owner 1, Owner draw, Property 1" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Returned by the bank" }));
    const panel = screen.getByRole("dialog", { name: "Returned by the bank" });
    fireEvent.change(within(panel).getByLabelText("Returned on"), { target: { value: "2026-11-13" } });
    fireEvent.change(within(panel).getByLabelText("Why the bank returned it"), { target: { value: "other" } });
    fireEvent.change(within(panel).getByLabelText("What the bank said"), { target: { value: "R16 account frozen" } });
    fireEvent.click(within(panel).getByRole("button", { name: "Record the $400.00 return" }));

    const asking = await screen.findByRole("alertdialog");
    expect(asking.textContent).toContain("Put $400.00 back into Owner 1's balance? The bank returned it on 11/13/2026.");
    expect(posted(fetch)).toEqual([]);
    fireEvent.click(within(asking).getByRole("button", { name: "Put it back" }));

    expect(await screen.findByText("$400.00 came back into trust: R16 account frozen.")).toBeTruthy();
    const [[path, body]] = posted(fetch) as [[string, Record<string, unknown>]];
    expect(path).toBe("/api/payouts/draws/t1/returned");
    expect(body).toMatchObject({ on: "2026-11-13", reason: "R16 account frozen" });
    expect(body.request_id).toMatch(/^[0-9a-f-]{36}$/);
    expect(screen.queryByRole("dialog", { name: "Returned by the bank" })).toBeNull();
  });

  it("voids a check and reissues it, or voids it alone, after asking", async () => {
    const fetch = server({ "/api/payouts/bill-payments/t2/void-check": { ...SENT[1], check_number: "5003" } });
    render(<SentPayouts query={{ kind: "bills" }} title="Bill payments" />);
    fireEvent.click(await screen.findByRole("button", { name: "Actions for Vendor 1, Bill PLB-1" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Void check 5002" }));
    let panel = screen.getByRole("dialog", { name: "Void check" });
    fireEvent.change(within(panel).getByLabelText("Why"), { target: { value: "Torn" } });
    fireEvent.click(within(panel).getByRole("button", { name: "Void and reissue" }));
    let asking = await screen.findByRole("alertdialog");
    expect(asking.textContent).toContain(
      "Void check 5002 and reissue it as the account's next check? The payout of $150.00 stands; no money moves.",
    );
    fireEvent.click(within(asking).getByRole("button", { name: "Void and reissue" }));
    expect(await screen.findByText("Voided check 5002: reissued as check 5003.")).toBeTruthy();
    expect((posted(fetch)[0] as [string, Record<string, unknown>])[1]).toMatchObject({ reason: "Torn", reissue: true });

    fireEvent.click(await screen.findByRole("button", { name: "Actions for Vendor 1, Bill PLB-1" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Void check 5002" }));
    panel = screen.getByRole("dialog", { name: "Void check" });
    fireEvent.change(within(panel).getByLabelText("Why"), { target: { value: "Never cashed" } });
    fireEvent.click(within(panel).getByLabelText("Void only: the money comes back into trust"));
    fireEvent.click(within(panel).getByRole("button", { name: "Void the check" }));
    asking = await screen.findByRole("alertdialog");
    expect(asking.textContent).toContain("Void check 5002 and put $150.00 back into trust? It is not paid again until staff pay it.");
    fireEvent.click(within(asking).getByRole("button", { name: "Void it" }));
    expect(await screen.findByText("Voided check 5002: $150.00 came back into trust.")).toBeTruthy();
    expect((posted(fetch)[1] as [string, Record<string, unknown>])[1]).toMatchObject({ reason: "Never cashed", reissue: false });
  });

  it("keeps a refused return's panel open with why, and says when there is nothing to list", async () => {
    server({}, { "/api/payouts/draws/t1/returned": "that day is in a period already reconciled and closed" });
    render(<SentPayouts query={{}} title="Draws" />);
    fireEvent.click(await screen.findByRole("button", { name: "Actions for Owner 1, Owner draw, Property 1" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Returned by the bank" }));
    const panel = screen.getByRole("dialog", { name: "Returned by the bank" });
    fireEvent.click(within(panel).getByRole("button", { name: "Record the $400.00 return" }));
    fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Put it back" }));
    expect((await within(panel).findByRole("alert")).textContent).toBe("that day is in a period already reconciled and closed");
    cleanup();

    server({ list: [] });
    render(<SentPayouts query={{}} title="Draws" />);
    expect(await screen.findByText("No payout yet.")).toBeTruthy();
    cleanup();
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ detail: "sign in first" }), { status: 401 })));
    render(<SentPayouts query={{}} title="Draws" />);
    expect((await screen.findByRole("alert")).textContent).toBe("sign in first");
  });

  it("says a vendor's returned payment reopens its bill, and a check recorded without a number", async () => {
    server({ list: [sent({ transfer_id: "t4", kind: "bill", payee: "Vendor 1", detail: "Bill PLB-9", amount: "20.00" }),
      sent({ transfer_id: "t5", method: "check", check_number: null, amount: "10.00" }),
      sent({ transfer_id: "t6", method: null, amount: "5.00" })] });
    render(<SentPayouts query={{}} title="Payouts" />);
    fireEvent.click(await screen.findByRole("button", { name: "Actions for Vendor 1, Bill PLB-9" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Returned by the bank" }));
    fireEvent.click(within(screen.getByRole("dialog", { name: "Returned by the bank" }))
      .getByRole("button", { name: "Record the $20.00 return" }));
    expect((await screen.findByRole("alertdialog")).textContent).toContain(
      "Put $20.00 back for Vendor 1, and Bill PLB-9 is owed again by that much?",
    );
    fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    // An unnumbered check is voided as "the check"; a payout recorded with no way has no action.
    const rows = within(screen.getByRole("table", { name: "Payouts" })).getAllByRole("row").slice(1);
    expect(within(rows[2]!).queryByRole("button")).toBeNull();
    fireEvent.click(within(rows[1]!).getByRole("button", { name: /Actions for/ }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Void check" }));
    fireEvent.change(screen.getByLabelText("Why"), { target: { value: "Lost" } });
    fireEvent.click(screen.getByRole("button", { name: "Void and reissue" }));
    expect((await screen.findByRole("alertdialog")).textContent).toContain("Void the check and reissue it");
  });
});

describe("payouts' words", () => {
  it("says what became of a payout and an owner's returned ACH, and where its actions go", () => {
    expect(sentStory({ came_back: null, voided_checks: [{ number: null, reissued_as: "7", on: "2026-11-01", reason: "Torn", recorded_by: "S" }] }))
      .toEqual(["The check voided 11/01/2026 (Torn), reissued as 7"]);
    expect(sentStory({ came_back: { cause: "check void", on: "2026-11-02", reason: "Lost", recorded_by: "S" }, voided_checks: [] }))
      .toEqual(["Check void 11/02/2026: Lost"]);
    expect(achReturnedLine("Owner 1", { on: "2026-11-14", reason: "Account closed" })).toBe(
      "The bank returned Owner 1's last ACH draw on 11/14/2026 (Account closed): check their bank account before paying them by ACH again.",
    );
    expect(sentPath("bill", "t9")).toBe("/api/payouts/bill-payments/t9");
  });

  it("asks before a statement goes in, saying when the file came in already or is out of turn", () => {
    expect(previewQuestion({
      first_day: "2026-02-02", last_day: "2026-02-28", lines: 3, opening_balance: "10.00",
      closing_balance: "40.00", money_in: "50.00", money_out: "-20.00", follows: "2026-01-31",
      in_order: false, imported_already: true,
    })).toBe(
      "Import 3 lines, 02/02/2026 to 02/28/2026: opens at $10.00, $50.00 in, ($20.00) out, closes at $40.00?"
      + " This file was imported already."
      + " The last statement ends 01/31/2026: the next one starts the day after, at its closing balance.",
    );
  });
});
