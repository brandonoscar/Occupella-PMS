import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { PaymentSettings, Waiting } from "../payments";
import { OnlinePaymentsCard, OnlinePaymentsWaiting } from "./OnlinePaymentsCards";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const OFF: PaymentSettings = { online: false, ach_fee_payer: "company", partner: "fake", changed_at: null };

function server(answer: unknown) {
  let now = answer;
  const fetch = vi.fn(async (_path: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      if (!Array.isArray(now)) now = { ...(now as object), ...JSON.parse(String(init.body)) };
      else now = [];
      return new Response(null, { status: 204 });
    }
    return new Response(JSON.stringify(now));
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

describe("OnlinePaymentsCard", () => {
  it("turns online payments on with the tenant paying the fee", async () => {
    const fetch = server(OFF);
    render(<OnlinePaymentsCard />);
    expect((await screen.findByTestId("online-payments")).textContent).toBe(
      "Off: tenants pay by check, money order or in person, and owners send their money by check or bank transfer.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Edit online payments" }));
    const panel = screen.getByRole("dialog", { name: "Online payments" });
    fireEvent.click(within(panel).getByLabelText("Tenants and owners may pay online"));
    fireEvent.change(within(panel).getByLabelText("Who pays the processing fee on a bank payment"), {
      target: { value: "tenant" },
    });
    fireEvent.click(within(panel).getByRole("button", { name: "Save" }));
    expect(await screen.findByText("On: tenants pay by bank and pay the processing fee, shown before they pay. Owners pay by bank for free; the company pays theirs.")).toBeTruthy();
    const post = fetch.mock.calls.find(([, init]) => init?.method === "POST");
    expect(post?.[0]).toBe("/api/payments/settings");
    expect(JSON.parse(String(post?.[1]?.body))).toEqual({ online: true, ach_fee_payer: "tenant" });
  });

  it("offers no change on a server without a partner", async () => {
    server({ ...OFF, partner: null });
    render(<OnlinePaymentsCard />);
    await screen.findByTestId("online-payments");
    expect(screen.queryByRole("button", { name: "Edit online payments" })).toBeNull();
  });
});

const FEE: Waiting = {
  payment_id: "p1",
  lease_id: "l1",
  owner_id: null,
  memo: "Morgan Demo, Birch Flats Unit A",
  amount: "500.00",
  what: "partner fee",
  company_owes: "4.00",
  bank_account_id: "b1",
  company_holds: "0.00",
  cover_needed: "4.00",
  choose_account: [],
};

describe("OnlinePaymentsWaiting", () => {
  it("shows nothing when nothing waits", async () => {
    server([]);
    const { container } = render(<OnlinePaymentsWaiting refresh={0} />);
    await vi.waitFor(() => expect(container.textContent).toBe(""));
  });

  it("records the company's deposit once staff confirm the amount", async () => {
    const fetch = server([FEE, { ...FEE, payment_id: "p2", what: "payment", company_owes: null }]);
    render(<OnlinePaymentsWaiting refresh={0} />);
    expect(await screen.findByText("The processor kept $4.00; the company's fee account holds $0.00")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Accept past the hold" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Record the company's deposit of $4.00" }));
    fireEvent.click(await screen.findByRole("button", { name: "Record the deposit" }));
    await vi.waitFor(() => expect(fetch.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true));
    const post = fetch.mock.calls.find(([, init]) => init?.method === "POST");
    expect(post?.[0]).toBe("/api/payments/partner-fees/cover");
    expect(JSON.parse(String(post?.[1]?.body))).toMatchObject({ bank_account_id: "b1", amount: "4.00" });
  });

  it("asks before recording a return again, and Cancel sends nothing", async () => {
    const fetch = server([{ ...FEE, payment_id: "p3", what: "return", company_owes: null, cover_needed: "0.00" }]);
    render(<OnlinePaymentsWaiting refresh={0} />);
    expect(await screen.findByText("Came back, not undone yet: the owner's account holds too little")).toBeTruthy();
    const question = "Record that $500.00 for Morgan Demo, Birch Flats Unit A came back?"
      + " The payment comes off the lease, and the property's NSF fee, if any, is charged.";
    const sent = () => fetch.mock.calls.filter(([, init]) => init?.method === "POST");

    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(screen.getByRole("alertdialog", { name: question }).textContent).toContain(question);
    fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(sent()).toEqual([]);

    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(sent()).toEqual([]);
    fireEvent.click(within(screen.getByRole("alertdialog", { name: question })).getByRole("button", { name: "Try again" }));
    await vi.waitFor(() => expect(sent()).toHaveLength(1));
    expect(sent()[0]?.[0]).toBe("/api/payments/p3/record");
    expect(JSON.parse(String(sent()[0]?.[1]?.body))).toEqual({});
    await vi.waitFor(() => expect(screen.getByRole("status").textContent).toBe("Recorded what came back."));
  });

  it("asks before recording a dispute won again, and shows a dispute's fee the company owes", async () => {
    const fetch = server([
      { ...FEE, payment_id: "p5", what: "dispute fee", company_owes: "15.00", cover_needed: "13.75" },
      { ...FEE, payment_id: "p6", what: "dispute won", company_owes: null, cover_needed: "13.75" },
    ]);
    render(<OnlinePaymentsWaiting refresh={0} />);
    expect(await screen.findByText(/A dispute cost a \$15\.00 fee/)).toBeTruthy();
    expect(screen.getByText(/The dispute was won and the money came back, not on the lease yet/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    const question = "Record $500.00 for Morgan Demo, Birch Flats Unit A again? The dispute was won and the money came back.";
    fireEvent.click(within(screen.getByRole("alertdialog", { name: question })).getByRole("button", { name: "Try again" }));
    await vi.waitFor(() =>
      expect(fetch.mock.calls.some(([path, init]) => path === "/api/payments/p6/record" && init?.method === "POST")).toBe(true));
  });

  it("books a refund the owner's account couldn't take, or has the company cover what it is short", async () => {
    const fetch = server([
      { ...FEE, payment_id: "p7", refund_id: "r7", what: "refund", company_owes: null, amount: "200.00", owner_short: "120.00" },
    ]);
    render(<OnlinePaymentsWaiting refresh={0} />);
    expect(await screen.findByText("Refunded to the tenant, not in the books yet: the owner's account holds too little")).toBeTruthy();
    const posts = () => fetch.mock.calls.filter(([, init]) => init?.method === "POST");
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    const again = "Book the $200.00 refund for Morgan Demo, Birch Flats Unit A? The payments partner already sent it back.";
    fireEvent.click(within(screen.getByRole("alertdialog", { name: again })).getByRole("button", { name: "Try again" }));
    await vi.waitFor(() => expect(posts()).toHaveLength(1));
    expect(JSON.parse(String(posts()[0]?.[1]?.body))).toEqual({});
    fireEvent.click(screen.getByRole("button", { name: /^Cover the refund's shortfall/ }));
    const dialog = screen.getByRole("alertdialog");
    expect(dialog.textContent).toContain("Cover the owner's $120.00 shortfall with the company's own money and book the $200.00 refund?");
    fireEvent.click(within(dialog).getByRole("button", { name: "Cover $120.00 and book" }));
    await vi.waitFor(() => expect(posts()).toHaveLength(2));
    expect(posts()[1]?.[0]).toBe("/api/payments/p7/record");
    expect(JSON.parse(String(posts()[1]?.[1]?.body))).toMatchObject({ cover_shortfall: true });
  });

  it("asks before recording an owner's payment again, never past a hold", async () => {
    const owners = { ...FEE, lease_id: null, owner_id: "o1", memo: "Demo Owner A / Birch Flats", company_owes: null };
    const fetch = server([
      { ...owners, payment_id: "p4", what: "payment" },
      { ...owners, payment_id: "p5", what: "return" },
    ]);
    render(<OnlinePaymentsWaiting refresh={0} />);
    expect(await screen.findByText("Paid online by the owner, not in the books yet: the books refused it")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Accept past the hold" })).toBeNull();
    const [payment, back] = screen.getAllByRole("button", { name: "Try again" });
    const sent = () => fetch.mock.calls.filter(([, init]) => init?.method === "POST");

    fireEvent.click(back!);
    const returned = "Record that $500.00 the owner paid into Demo Owner A / Birch Flats came back? It comes back out of their account.";
    expect(screen.getByRole("alertdialog", { name: returned })).toBeTruthy();
    fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Cancel" }));
    expect(sent()).toEqual([]);

    fireEvent.click(payment!);
    const question = "Record $500.00 the owner paid online into Demo Owner A / Birch Flats? The bank already paid it.";
    fireEvent.click(within(screen.getByRole("alertdialog", { name: question })).getByRole("button", { name: "Try again" }));
    await vi.waitFor(() => expect(sent()).toHaveLength(1));
    expect(sent()[0]?.[0]).toBe("/api/payments/p4/record");
    expect(JSON.parse(String(sent()[0]?.[1]?.body))).toEqual({});
  });

  it("asks whose a payment is when its property has several owner accounts and no shares", async () => {
    // docs/edge-cases.md P-040: Record couldn't name an account, so the payment waited for good.
    const fetch = server([{
      ...FEE, payment_id: "p6", what: "payment", company_owes: null, cover_needed: "0.00",
      choose_account: [{ account_id: "a1", owner: "Owner One" }, { account_id: "a2", owner: "Owner Two" }],
    }]);
    render(<OnlinePaymentsWaiting refresh={0} />);
    expect(await screen.findByText(
      "Paid online, not in the books yet: its property has more than one owner and no ownership shares, so choose whose it is",
    )).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Accept past the hold" })).toBeNull();
    fireEvent.change(screen.getByLabelText("Whose payment"), { target: { value: "a2" } });
    fireEvent.click(screen.getByRole("button", { name: "Record it" }));
    const question = "Record $500.00 paid online for Morgan Demo, Birch Flats Unit A into Owner Two's account? The bank already paid it.";
    fireEvent.click(within(screen.getByRole("alertdialog", { name: question })).getByRole("button", { name: "Record it" }));
    const sent = () => fetch.mock.calls.filter(([, init]) => init?.method === "POST");
    await vi.waitFor(() => expect(sent()).toHaveLength(1));
    expect(sent()[0]?.[0]).toBe("/api/payments/p6/record");
    expect(JSON.parse(String(sent()[0]?.[1]?.body))).toEqual({ account: "a2" });
  });

  it("says so when the list couldn't load, never an empty card", async () => {
    // docs/edge-cases.md P-040: a failed load showed nothing, as if nothing waited.
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ detail: "the server answered 500" }), { status: 500 })));
    render(<OnlinePaymentsWaiting refresh={0} />);
    expect((await screen.findByRole("alert")).textContent).toContain("Online payments waiting couldn't load");
  });

  it("still says what the deposit did once nothing waits", async () => {
    server([FEE]);
    render(<OnlinePaymentsWaiting refresh={0} />);
    fireEvent.click(await screen.findByRole("button", { name: "Record the company's deposit of $4.00" }));
    fireEvent.click(await screen.findByRole("button", { name: "Record the deposit" }));
    await vi.waitFor(() => expect(screen.queryByRole("list", { name: "Online payments waiting" })).toBeNull());
    expect(screen.getByRole("status").textContent).toBe("Recorded the company's $4.00.");
  });
});

// docs/edge-cases.md M-060: a return the owner's account can't take; the company covers it.
describe("OnlinePaymentsWaiting, an owner short of a return", () => {
  it("says how much is short and covers it once staff confirm the amount", async () => {
    const fetch = server([
      { ...FEE, payment_id: "p7", what: "return", company_owes: null, cover_needed: "0.00", owner_short: "110.00" },
    ]);
    render(<OnlinePaymentsWaiting refresh={0} />);
    expect(await screen.findByText(
      "The owner's account is $110.00 short. The company covers it from its own money and the owner owes it back.",
    )).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /^Cover the shortfall/ }));
    const dialog = screen.getByRole("alertdialog");
    expect(dialog.textContent).toContain(
      "Cover the owner's $110.00 shortfall with the company's own money and record the $500.00 bounce?",
    );
    fireEvent.click(within(dialog).getByRole("button", { name: "Cover $110.00 and record" }));
    await vi.waitFor(() => expect(fetch.mock.calls.some(([, init]) => init?.method === "POST")).toBe(true));
    const post = fetch.mock.calls.find(([, init]) => init?.method === "POST");
    expect(post?.[0]).toBe("/api/payments/p7/record");
    const sent = JSON.parse(String(post?.[1]?.body));
    expect(sent.cover_shortfall).toBe(true);
    expect(typeof sent.request_id).toBe("string");
  });

  it("says why a return or refund of more than the books hold can't be booked, and offers nothing that would fail", async () => {
    server([
      { ...FEE, payment_id: "p9", what: "return", company_owes: null, cover_needed: "0.00", amount: "1500.00", books_hold: "1250.00" },
      { ...FEE, payment_id: "p10", refund_id: "r10", what: "refund", company_owes: null, cover_needed: "0.00", amount: "1500.00", books_hold: "1250.00" },
    ]);
    render(<OnlinePaymentsWaiting refresh={0} />);
    const why = "the books hold only $1,250.00 of this $1,500.00 payment, as the rest of its prepaid rent went back to the tenant or was used since";
    expect(await screen.findByText(`Came back, not undone yet: ${why}`)).toBeTruthy();
    expect(screen.getByText(`Refunded to the tenant, not in the books yet: ${why}`)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Cover/ })).toBeNull();
  });

  it("offers no cover for a return the owner's account can take", async () => {
    server([{ ...FEE, payment_id: "p8", what: "return", company_owes: null, cover_needed: "0.00", owner_short: null }]);
    render(<OnlinePaymentsWaiting refresh={0} />);
    await screen.findByRole("button", { name: "Try again" });
    expect(screen.queryByRole("button", { name: /^Cover the shortfall/ })).toBeNull();
  });
});
