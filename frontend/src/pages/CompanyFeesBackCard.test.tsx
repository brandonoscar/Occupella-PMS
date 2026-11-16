import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../api";
import { CompanyFeesBackCard, owedBackLine, shortLine } from "./CompanyFeesBackCard";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

// GETs answer `answers[path]`; POSTs answer 201 with `answers[path]`.
function server(answers: Record<string, unknown>) {
  const fetch = vi.fn(async (path: string, init?: RequestInit) => {
    if (!(path in answers)) return new Response(JSON.stringify({ detail: `no ${path}` }), { status: 404 });
    return new Response(JSON.stringify(answers[path]), { status: init?.method === "POST" ? 201 : 200 });
  });
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

const PATH = "/api/rent/leases/l1/company-fees-back";

// The page's own recorder: posts and says what it did.
async function record<T>(path: string, body: object, done: (answer: T) => string) {
  const answer = await api.post<T>(path, body);
  document.body.dataset.said = done(answer);
  return true;
}

describe("fees the company gives back", () => {
  it("says what is owed back and what the company deposits first", () => {
    expect(owedBackLine({ owed: "15.48", held: "15.48", short: "0.00" })).toBe(
      "The company owes back $15.48 of the fees it keeps, for the days after the lease ended.",
    );
    expect(shortLine({ owed: "15.48", held: "15.48", short: "0.00" })).toBeNull();
    expect(shortLine({ owed: "15.48", held: "5.00", short: "10.48" })).toBe(
      "Its fee account holds $5.00 of it: the company deposits $10.48 of its own money first.",
    );
  });

  it("shows nothing while nothing is owed back", async () => {
    const fetch = server({ [PATH]: { owed: "0.00", held: "0.00", short: "0.00" } });
    render(<CompanyFeesBackCard leaseId="l1" version={1} record={record} />);
    await vi.waitFor(() => expect(fetch).toHaveBeenCalled());
    expect(screen.queryByText(/owes back/)).toBeNull();
  });

  it("never shows nothing when what is owed back can't load", async () => {
    server({});
    render(<CompanyFeesBackCard leaseId="l1" version={1} record={record} />);
    expect((await screen.findByRole("alert")).textContent).toBe(
      `What the company owes back couldn't load: no ${PATH}`,
    );
  });

  it("gives it back once staff confirm the amount, the company's deposit first", async () => {
    const fetch = server({ [PATH]: { owed: "15.48", held: "5.00", short: "10.48" } });
    render(<CompanyFeesBackCard leaseId="l1" version={1} record={record} />);
    expect((await screen.findByTestId("fees-back")).textContent).toBe(
      "The company owes back $15.48 of the fees it keeps, for the days after the lease ended.",
    );
    expect(screen.getByText(/the company deposits \$10\.48/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /^Give back \$15\.48/ }));
    const question = screen.getByRole("alertdialog");
    expect(question.textContent).toContain(
      "Give back $15.48 as the tenant's prepaid rent? $10.48 of the company's own money goes into trust first.",
    );
    fireEvent.click(within(question).getByRole("button", { name: "Give it back" }));

    await vi.waitFor(() => expect(document.body.dataset.said).toBe("Gave back $15.48 as prepaid rent."));
    const posts = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(posts.map(([path, init]) => [path, JSON.parse(String(init?.body))])).toEqual([
      [PATH, { request_id: expect.any(String) }],
    ]);
  });

  it("asks without the deposit when the fee account holds it all", async () => {
    server({ [PATH]: { owed: "15.48", held: "15.48", short: "0.00" } });
    render(<CompanyFeesBackCard leaseId="l1" version={1} record={record} />);
    fireEvent.click(await screen.findByRole("button", { name: /^Give back \$15\.48/ }));
    expect(screen.getByRole("alertdialog").textContent).not.toContain("own money");
  });
});
