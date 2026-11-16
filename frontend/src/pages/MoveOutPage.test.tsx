import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Me } from "../api";
import type { MoveOut } from "../moveout";
import { MoveOutPage } from "./MoveOutPage";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

const ME: Me = {
  kind: "staff", email: "staff@example.com", name: "Staff 1", person_id: "s1", pmc_id: "p1",
  pmc_name: "Synthetic PMC", roles: ["disburse"],
};

const ENDED: MoveOut = {
  lease_id: "l1", property: "Property 1", unit: "Unit 1", tenants: ["Tenant 1"], tenant_ids: ["t1"],
  starts_on: "2026-01-01", ends_on: "2026-06-30", owed: "350.00", carried: "0.00", held: "1200.00",
  open_charges: [{ id: "c1", due_on: "2026-06-30", kind: "fee", memo: "Broken window", open: "350.00" }],
  owner_accounts: [{ id: "a1", owner: "Owner 1", percent: null }, { id: "a2", owner: "Owner 2", percent: null }],
  settled: null, return_by: "2026-07-14",
  fees: [{ id: "c1", due_on: "2026-06-30", memo: "Broken window", amount: "350.00", receipts: [] }],
};
const OPEN: MoveOut = { ...ENDED, lease_id: "l2", unit: "Unit 2", ends_on: null, open_charges: [], owner_accounts: [{ id: "a1", owner: "Owner 1", percent: null }] };
const DONE: MoveOut = {
  ...ENDED, lease_id: "l3", unit: "Unit 3", held: "0.00", return_by: null,
  settled: { held: "1200.00", kept: "350.00", returned: "850.00", returned_on: "2026-07-05" },
  fees: [{ id: "c3", due_on: "2026-06-30", memo: "Carpet cleaning", amount: "350.00",
    receipts: [{ id: "d1", title: "CleanCo invoice" }] }],
};

function server(refuse: Record<string, string> = {}, leases: MoveOut[] = [ENDED, OPEN, DONE]) {
  const fetch = vi.fn(async (path: string, init?: RequestInit) => {
    if (init?.method !== "POST") return new Response(JSON.stringify(leases), { status: 200 });
    if (path in refuse) return new Response(JSON.stringify({ detail: refuse[path] }), { status: 409 });
    if (path.endsWith("/end")) return new Response(null, { status: 204 });
    if (path.endsWith("/return")) return new Response(JSON.stringify({ returned: "850.00" }), { status: 201 });
    if (path.endsWith("/statement/send")) {
      return new Response(JSON.stringify({ emailed: [{ name: "Tenant 1", to: "t1@example.com" }], without_email: [] }), { status: 201 });
    }
    return new Response(JSON.stringify({ id: "c9" }), { status: 201 });
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

const posted = (fetch: ReturnType<typeof server>) =>
  fetch.mock.calls
    .filter(([, init]) => init?.method === "POST")
    .map(([path, init]) => [path, JSON.parse(String(init?.body))]);

describe("MoveOutPage", () => {
  it("counts what the lease its tenants moved from still owes, naming its home", async () => {
    server({}, [{
      ...ENDED, carried: "500.00",
      open_charges: [
        { id: "c0", due_on: "2026-03-01", kind: "rent", memo: "March rent", open: "500.00", home: "Property 0, Unit 0" },
        ...ENDED.open_charges,
      ],
    }]);
    render(<MoveOutPage me={ME} />);
    expect((await screen.findByLabelText("Owed, Property 1 / Unit 1: Tenant 1")).textContent).toBe(
      "03/01/2026 rent: March rent (Property 0, Unit 0): $500.00" + "06/30/2026 fee: Broken window: $350.00",
    );
    expect(document.body.textContent).toContain("owes $350.00 and $500.00 at the home they moved from");
    expect(screen.getByText(/Keeps \$850.00 for what the lease owes; \$350.00 goes back/)).toBeTruthy();
  });

  it("returns an ended lease's deposit, keeping what it owes for the chosen owner's account", async () => {
    const fetch = server();
    render(<MoveOutPage me={ME} />);
    expect((await screen.findByLabelText("Owed, Property 1 / Unit 1: Tenant 1")).textContent)
      .toBe("06/30/2026 fee: Broken window: $350.00");
    expect(screen.getByText(/Keeps \$350.00 for what the lease owes; \$850.00 goes back/)).toBeTruthy();

    fireEvent.change(screen.getAllByLabelText("Paid on")[0]!, { target: { value: "2026-07-05" } });
    fireEvent.change(screen.getByLabelText("Kept money to"), { target: { value: "a2" } });
    fireEvent.click(screen.getByRole("button", { name: "Return the deposit" }));
    const ask = screen.getByRole("alertdialog");
    expect(ask.getAttribute("aria-label")).toBe(
      "Return the deposit on 07/05/2026: keep $350.00 for what the lease owes and pay $850.00 back to the tenants?"
        + " This records what you paid at the bank; it sends no money or email.",
    );
    expect(posted(fetch)).toHaveLength(0);
    fireEvent.click(within(ask).getByRole("button", { name: "Confirm" }));

    expect(await screen.findByText("Returned $850.00 to the tenants; the rest paid what the lease owed.")).toBeTruthy();
    const [[path, body]] = posted(fetch) as [[string, { request_id: string; on: string; owner_account: string }]];
    expect(path).toBe("/api/move-out/l1/return");
    expect(body.on).toBe("2026-07-05");
    expect(body.owner_account).toBe("a2");
    expect(body.request_id).toMatch(/^[0-9a-f-]{36}$/);
  });

  it("keeps what a co-owned property's lease owes for its owners by their shares, choosing no account", async () => {
    const fetch = server({}, [{
      ...ENDED, owner_accounts: [{ id: "a1", owner: "Owner 1", percent: "60" }, { id: "a2", owner: "Owner 2", percent: "40" }],
    }]);
    render(<MoveOutPage me={ME} />);
    expect((await screen.findByTestId("kept-by-ownership")).textContent)
      .toBe("Kept money goes to the owners by their shares: Owner 1 60% · Owner 2 40%");
    expect(screen.queryByLabelText("Kept money to")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Return the deposit" }));
    fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Confirm" }));
    await vi.waitFor(() => expect(posted(fetch)).toHaveLength(1));
    expect((posted(fetch)[0]![1] as { owner_account: string | null }).owner_account).toBe(null);
  });

  it("ends a lease and charges cleaning or damage", async () => {
    const fetch = server();
    render(<MoveOutPage me={ME} />);
    const open = await screen.findByRole("region", { name: "Property 1 / Unit 2: Tenant 1" });
    expect(within(open).getByText("The deposit goes back once the lease has ended.")).toBeTruthy();
    // Each lease says where its move-out stands; a running lease folds its forms away.
    expect(within(open).getByText("In effect").closest("[data-tone]")?.getAttribute("data-tone")).toBe("neutral");
    expect(within(open).getByText("Move-out for Unit 2").tagName).toBe("SUMMARY");
    const ended = screen.getByRole("region", { name: "Property 1 / Unit 1: Tenant 1" });
    expect(within(ended).getByText("Ended, deposit to return")).toBeTruthy();
    expect(within(ended).queryByText("Move-out for Unit 1")).toBeNull();
    const done = screen.getByRole("region", { name: "Property 1 / Unit 3: Tenant 1" });
    expect(within(done).getByText("Deposit returned").closest("[data-tone]")?.getAttribute("data-tone")).toBe("positive");

    fireEvent.change(screen.getAllByLabelText("Last day")[1]!, { target: { value: "2026-07-31" } });
    // Ending the lease asks first; Cancel sends nothing.
    const question = "End Property 1, Unit 2's lease on 07/31/2026? Rent is charged only through that day.";
    fireEvent.click(screen.getAllByRole("button", { name: "End the lease" })[1]!);
    expect(screen.getByRole("alertdialog", { name: question }).textContent).toContain(question);
    fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("alertdialog")).toBeNull();
    expect(posted(fetch)).toEqual([]);
    fireEvent.click(screen.getAllByRole("button", { name: "End the lease" })[1]!);
    expect(posted(fetch)).toEqual([]);
    fireEvent.click(within(screen.getByRole("alertdialog", { name: question })).getByRole("button", { name: "End the lease" }));
    expect(await screen.findByText("The lease ends on 07/31/2026.")).toBeTruthy();
    fireEvent.change(screen.getAllByLabelText("Cleaning or damage")[0]!, { target: { value: " Carpet cleaning " } });
    fireEvent.change(screen.getAllByLabelText("Amount")[0]!, { target: { value: "120.00" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Charge it" })[0]!);
    expect(await screen.findByText("Charged $120.00: Carpet cleaning.")).toBeTruthy();

    expect(posted(fetch)).toEqual([
      ["/api/move-out/l2/end", { ends_on: "2026-07-31" }],
      ["/api/move-out/l1/deductions", { amount: "120.00", due_on: "2026-06-30", memo: " Carpet cleaning " }],
    ]);
    expect((screen.getAllByLabelText("Amount")[0] as HTMLInputElement).value).toBe("");
  });

  it("ends a residential lease with the day its tenants left, and says how the deadline counts", async () => {
    const fetch = server({}, [
      { ...OPEN, use: "residential", vacated_on: null },
      { ...ENDED, lease_id: "l4", unit: "Unit 4", use: "commercial", return_days: 45, left_on: "2026-06-30",
        return_by: "2026-08-14", return_rule: "45 days after 06/30/2026, the lease's last day, as its terms set" },
      { ...ENDED, lease_id: "l5", unit: "Unit 5", return_rule: "14 days after 06/20/2026, the day the tenants left" },
    ]);
    render(<MoveOutPage me={ME} />);
    const commercial = await screen.findByRole("region", { name: "Property 1 / Unit 4: Tenant 1" });
    expect(within(commercial).getByTestId("return-rule").textContent)
      .toBe("Commercial lease: Due back 45 days after 06/30/2026, the lease's last day, as its terms set.");
    expect(within(commercial).queryByLabelText("Day they left (if earlier)")).toBeNull();
    const left = screen.getByRole("region", { name: "Property 1 / Unit 5: Tenant 1" });
    expect(within(left).getByTestId("return-rule").textContent)
      .toBe("Due back 14 days after 06/20/2026, the day the tenants left.");

    const open = screen.getByRole("region", { name: "Property 1 / Unit 2: Tenant 1" });
    fireEvent.change(within(open).getByLabelText("Last day"), { target: { value: "2026-07-31" } });
    fireEvent.change(within(open).getByLabelText("Day they left (if earlier)"), { target: { value: "2026-07-20" } });
    fireEvent.click(within(open).getByRole("button", { name: "End the lease" }));
    fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "End the lease" }));
    expect(await screen.findByText("The lease ends on 07/31/2026.")).toBeTruthy();
    expect(posted(fetch)).toEqual([["/api/move-out/l2/end", { ends_on: "2026-07-31", vacated_on: "2026-07-20" }]]);
  });

  it("shows a returned deposit with its statement, a refusal, and an empty or unreadable page", async () => {
    server({ "/api/move-out/l1/return": "Clerk 1 may not pay out money (the disburse role)" });
    render(<MoveOutPage me={ME} />);
    expect((await screen.findByLabelText("Returned, Property 1 / Unit 3: Tenant 1")).textContent)
      .toBe("Returned on 07/05/2026: kept $350.00 of $1,200.00, $850.00 back to the tenants.");
    expect(screen.getByRole("link", { name: "Statement for Tenant 1 (PDF)" }).getAttribute("href"))
      .toBe("/api/move-out/l3/statement?tenant_id=t1");
    fireEvent.click(screen.getByRole("button", { name: "Return the deposit" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("Clerk 1 may not pay out money (the disburse role)")).toBeTruthy();
    cleanup();

    vi.stubGlobal("fetch", vi.fn(async () => new Response("[]", { status: 200 })));
    render(<MoveOutPage me={ME} />);
    expect(await screen.findByText("No lease holds a security deposit.")).toBeTruthy();
    cleanup();

    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ detail: "sign in first" }), { status: 401 })));
    render(<MoveOutPage me={ME} />);
    expect((await screen.findAllByRole("alert"))[0]?.textContent).toBe("sign in first");
  });

  it("shows when a deposit is due back and keeps a receipt for a fee that needs one", async () => {
    const fetch = server({}, [ENDED]);
    render(<MoveOutPage me={ME} />);
    // Its day passed: the badge says it was due.
    expect(await screen.findByText("Was due back 07/14/2026")).toBeTruthy();
    const fees = screen.getByRole("list", { name: "Fees and receipts, Property 1 / Unit 1: Tenant 1" });
    expect(within(fees).getByText("Receipt needed")).toBeTruthy();
    expect(within(fees).getByText("Broken window, due 06/30/2026: $350.00")).toBeTruthy();

    const add = within(fees).getByRole("button", { name: "Add receipt" });
    expect((add as HTMLButtonElement).disabled).toBe(true);
    const picked = new File([new Uint8Array([0x25, 0x50, 0x44, 0x46, 0x2d])], "glazier-invoice.pdf", { type: "application/pdf" });
    fireEvent.change(within(fees).getByLabelText("Receipt for Broken window"), { target: { files: [picked] } });
    await vi.waitFor(() => expect((add as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(add);

    expect(await screen.findByText("Kept glazier-invoice as a receipt for Broken window.")).toBeTruthy();
    expect(posted(fetch)).toEqual([["/api/move-out/l1/fees/c1/receipts",
      { title: "glazier-invoice", content_type: "application/pdf", content_base64: "JVBERi0=" }]]);
  });

  it("refuses a receipt that isn't a PDF, JPEG or PNG before sending it", async () => {
    server({}, [ENDED]);
    render(<MoveOutPage me={ME} />);
    const input = await screen.findByLabelText("Receipt for Broken window");
    fireEvent.change(input, { target: { files: [new File(["x"], "note.txt", { type: "text/plain" })] } });
    expect(await screen.findByText("A receipt is a PDF, JPEG or PNG.")).toBeTruthy();
  });

  it("emails a returned deposit's statement and links each receipt", async () => {
    const fetch = server({}, [DONE]);
    render(<MoveOutPage me={ME} />);
    expect((await screen.findByRole("link", { name: "CleanCo invoice" })).getAttribute("href")).toBe("/api/documents/d1/file");
    expect(screen.queryByText("Receipt needed")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Email the statement" }));
    expect(await screen.findByText("Emailed Tenant 1 at t1@example.com.")).toBeTruthy();
    expect(posted(fetch)).toEqual([["/api/move-out/l3/statement/send", {}]]);
  });
});

// A deposit the owner holds, outside trust (migration 20261106000241): shown beside what trust
// holds; once the lease has ended, staff record what the owner returned and kept.
describe("a deposit the owner holds at move-out", () => {
  const HELD = {
    id: "h1", tenant_id: "t1", tenant: "Tenant 1", kind: "security" as const, amount: "1500.00",
    held_since: "2026-01-01", memo: null, settled: null,
  };

  it("says the owner returns it, and records what the owner returned and kept", async () => {
    const fetch = server({}, [{ ...ENDED, owner_held: [HELD] }]);
    render(<MoveOutPage me={ME} />);
    const part = await screen.findByRole("group", { name: "Held by the owner, Property 1 / Unit 1: Tenant 1" });
    expect(within(part).getByTestId("owner-held").textContent).toBe("Held by owner: $1,500.00 — the owner returns it");
    fireEvent.change(within(part).getByLabelText("Kept by the owner"), { target: { value: "300.00" } });
    fireEvent.change(within(part).getByLabelText("On"), { target: { value: "2026-07-01" } });
    fireEvent.click(within(part).getByRole("button", { name: "Record what the owner did" }));

    expect(await screen.findByText("Recorded: the owner returned $1,200.00 and kept $300.00.")).toBeTruthy();
    expect(posted(fetch)).toEqual([["/api/move-out/l1/owner-held-deposits/h1/settle", {
      returned: "1200.00", kept: "300.00", on: "2026-07-01",
    }]]);
  });

  it("asks nothing before the lease has ended, and says what the owner did once recorded", async () => {
    server({}, [
      { ...OPEN, owner_held: [HELD] },
      { ...DONE, owner_held: [{ ...HELD, id: "h3", settled: { returned: "1500.00", kept: "0.00", on: "2026-07-05", memo: null } }] },
    ]);
    render(<MoveOutPage me={ME} />);
    const open = await screen.findByRole("group", { name: "Held by the owner, Property 1 / Unit 2: Tenant 1" });
    expect(within(open).getByTestId("owner-held")).toBeTruthy();
    expect(within(open).queryByRole("button", { name: "Record what the owner did" })).toBeNull();
    const done = screen.getByRole("group", { name: "Held by the owner, Property 1 / Unit 3: Tenant 1" });
    expect(within(done).queryByTestId("owner-held")).toBeNull();
    expect(done.textContent).toContain("The owner returned $1,500.00 and kept $0.00 on 07/05/2026.");
  });
});
