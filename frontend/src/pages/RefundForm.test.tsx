import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Paid, RefundLine } from "../rent";
import { refundLine, refundQuestion, refundSummary } from "../rent";
import { PaymentRow } from "./LeaseForms";
import { OwnerPaidOnlineCard, RefundForm } from "./RefundForm";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

type Body = Record<string, unknown>;

function recorder() {
  return vi.fn(async (_path: string, _body: object, _done: (answer: never) => string) => true);
}

// A payment online, $1,250.00, with $300.00 of it refunded already (src/pms/api/refunds.py).
const ONLINE: Paid = {
  transfer_id: "tr1", received_on: "2026-11-01", amount: "1250.00", reference: "cs_1", method: "online",
  bounced: false, note: null, attachments: [], short_by: null,
  refund: {
    payment_id: "p1",
    left: "950.00",
    refunds: [{ id: "r1", amount: "300.00", status: "succeeded", booked: true, asked_on: "2026-11-10" }],
  },
};

describe("refunds in words", () => {
  it("says where each refund stands", () => {
    const line = (refund: Partial<RefundLine>) => refundLine({
      id: "r", amount: "10.00", status: "pending", booked: false, asked_on: "2026-11-15", ...refund,
    });
    expect(line({})).toBe(
      "Refund of $10.00 asked 11/15/2026: on its way: the books move once the payments partner says it went through",
    );
    expect(line({ status: "succeeded", booked: true })).toBe("Refund of $10.00 asked 11/15/2026: refunded");
    expect(line({ status: "succeeded" })).toContain("waiting on Banking for the books");
    expect(line({ status: "failed" })).toContain("it failed; nothing moved");
  });

  it("asks naming the amount and where it comes from, and says what it did", () => {
    expect(refundQuestion("100.00", "1250.00", false)).toBe(
      "Refund $100.00 of the $1,250.00 payment? The payments partner sends it back the way it was paid."
        + " It comes off the tenant's prepaid rent first, then what the payment paid, so those charges are owed again.",
    );
    expect(refundQuestion("5.00", "80.00", true)).toContain("It comes back out of the owner's account.");
    expect(refundSummary({ id: "r", payment_id: "p", amount: "5.00", status: "succeeded", booked: true }))
      .toBe("Refunded $5.00: it is in the books.");
    expect(refundSummary({ id: "r", payment_id: "p", amount: "5.00", status: "pending", booked: false }))
      .toContain("the books move once the payments partner says it went through");
  });
});

describe("Refund on a payment's row", () => {
  it("refunds part of a payment online from its menu once staff confirm the amount", async () => {
    const record = recorder();
    render(<table><tbody><PaymentRow payment={ONLINE} record={record} /></tbody></table>);
    expect(screen.getByText("Refund of $300.00 asked 11/10/2026: refunded")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Actions for 11/01/2026 payment of $1,250.00" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Refund" }));
    expect(screen.getByText("Left to refund: $950.00 of $1,250.00")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Amount to refund"), { target: { value: "200.00" } });
    fireEvent.click(screen.getByLabelText(/the company covers it/));
    const button = screen.getByRole("button", { name: /^Refund \$200\.00/ });
    expect(document.getElementById(button.getAttribute("aria-describedby") ?? "")?.textContent).toBe(
      "The payments partner sends it back the way it was paid; the books move once it says the refund went through.",
    );
    fireEvent.click(button);
    expect(record).not.toHaveBeenCalled();
    const dialog = screen.getByRole("alertdialog");
    expect(dialog.textContent).toContain("Refund $200.00 of the $1,250.00 payment?");
    fireEvent.click(within(dialog).getByRole("button", { name: "Refund $200.00" }));
    await vi.waitFor(() => expect(record).toHaveBeenCalledTimes(1));
    const [path, body] = record.mock.calls[0] as unknown as [string, Body];
    expect(path).toBe("/api/payments/refunds");
    expect(body).toMatchObject({ payment_id: "p1", amount: "200.00", cover_shortfall: true });
    expect(typeof body.request_id).toBe("string");
    // Recorded, the form closes.
    await vi.waitFor(() => expect(screen.queryByLabelText("Amount to refund")).toBeNull());
  });

  it("offers no refund of a payment that didn't come in online, or of one refunded in full", () => {
    const record = recorder();
    const paidOff = { ...ONLINE, refund: { ...ONLINE.refund!, left: "0.00" } };
    for (const payment of [{ ...ONLINE, refund: null, method: "check" as const }, paidOff]) {
      render(<table><tbody><PaymentRow payment={payment} record={record} /></tbody></table>);
      fireEvent.click(screen.getByRole("button", { name: "Actions for 11/01/2026 payment of $1,250.00" }));
      expect(screen.getByRole("menuitem", { name: "It bounced" })).toBeTruthy();
      expect(screen.queryByRole("menuitem", { name: "Refund" })).toBeNull();
      cleanup();
    }
  });

  it("closes again on Cancel", () => {
    render(<table><tbody><PaymentRow payment={ONLINE} record={recorder()} /></tbody></table>);
    fireEvent.click(screen.getByRole("button", { name: "Actions for 11/01/2026 payment of $1,250.00" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Refund" }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByLabelText("Amount to refund")).toBeNull();
  });
});

describe("an owner's payments online", () => {
  function serve(answer: unknown, status = 200) {
    const fetch = vi.fn(async (_path: string) => new Response(JSON.stringify(answer), {
      status, headers: { "Content-Type": "application/json" },
    }));
    vi.stubGlobal("fetch", fetch);
    return fetch;
  }

  it("lists what the owner paid in online and refunds it back out of their account, never covered", async () => {
    const fetch = serve([{
      payment_id: "op1", property: "Property 1", paid_on: "2026-11-03", amount: "400.00", left: "250.00",
      refunds: [{ id: "r2", amount: "150.00", status: "succeeded", booked: true, asked_on: "2026-11-04" }],
    }, {
      payment_id: "op2", property: "Property 2", paid_on: "2026-11-01", amount: "20.00", left: "0.00", refunds: [],
    }]);
    const record = recorder();
    render(<OwnerPaidOnlineCard ownerId="o1" runs={0} record={record} />);
    const list = await screen.findByRole("list", { name: "Paid in online" });
    expect(fetch.mock.calls[0]?.[0]).toBe("/api/payments/refunds/owners/o1");
    expect(within(list).getByText("Refund of $150.00 asked 11/04/2026: refunded")).toBeTruthy();
    expect(within(list).getAllByRole("button", { name: "Refund" })).toHaveLength(1);
    fireEvent.click(within(list).getByRole("button", { name: "Refund" }));
    const panel = screen.getByRole("dialog", { name: "Refund" });
    expect(within(panel).queryByLabelText(/the company covers it/)).toBeNull();
    fireEvent.click(within(panel).getByRole("button", { name: /^Refund \$250\.00/ }));
    fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Refund $250.00" }));
    await vi.waitFor(() => expect(record).toHaveBeenCalledTimes(1));
    expect(record.mock.calls[0]![1]).toMatchObject({ payment_id: "op1", amount: "250.00", cover_shortfall: false });
    await vi.waitFor(() => expect(screen.queryByRole("dialog", { name: "Refund" })).toBeNull());
  });

  it("shows nothing until the owner paid in online, and why it couldn't load", async () => {
    serve([]);
    const { container } = render(<OwnerPaidOnlineCard ownerId="o1" runs={0} record={recorder()} />);
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(container.textContent).toBe("");
    cleanup();
    serve({ detail: "no such owner" }, 404);
    render(<OwnerPaidOnlineCard ownerId="o2" runs={0} record={recorder()} />);
    expect(await screen.findByText("no such owner")).toBeTruthy();
  });

  it("refunds from its own form a part of what is left", async () => {
    const record = recorder();
    const done = vi.fn();
    render(<RefundForm refundable={{ payment_id: "op3", left: "90.00", refunds: [] }} paid="90.00" owner
      record={record} onDone={done} />);
    fireEvent.change(screen.getByLabelText("Amount to refund"), { target: { value: "" } });
    expect(screen.getByRole("button", { name: /^Refund \$0\.00/ })).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Amount to refund"), { target: { value: "40.00" } });
    fireEvent.click(screen.getByRole("button", { name: /^Refund \$40\.00/ }));
    fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Refund $40.00" }));
    await vi.waitFor(() => expect(done).toHaveBeenCalledTimes(1));
  });
});
