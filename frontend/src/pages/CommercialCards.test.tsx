import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DepositTermsCard, PropertyUseCard } from "./CommercialCards";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function server(answer: unknown, status = 201) {
  const fetch = vi.fn(async (_path: string, _init?: RequestInit) => new Response(JSON.stringify(answer), { status }));
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

const sent = (fetch: ReturnType<typeof server>) =>
  fetch.mock.calls.map(([path, init]) => [path, JSON.parse(String(init?.body))]);

describe("PropertyUseCard", () => {
  it("shows the use today and from each day, and sets another from a day", async () => {
    const fetch = server({ changed: true });
    const refresh = vi.fn();
    render(<PropertyUseCard propertyId="p1" use="residential" refresh={refresh}
      uses={[{ use: "residential", starts_on: "2026-01-01", recorded_by: "Manager 1", recorded_at: "2026-01-02" }]} />);
    expect(screen.getByTestId("property-use").textContent).toContain("Residential");
    expect(screen.getByLabelText("Uses from each day").textContent).toBe("Residential from 01/01/2026, set by Manager 1");

    fireEvent.click(screen.getByRole("button", { name: "Set use" }));
    const form = screen.getByRole("dialog", { name: "Set use" });
    expect((within(form).getByLabelText("Use") as HTMLSelectElement).value).toBe("commercial");
    fireEvent.change(within(form).getByLabelText("From"), { target: { value: "2026-11-01" } });
    fireEvent.click(within(form).getByRole("button", { name: "Save use" }));

    expect(await screen.findByText("Commercial from 11/01/2026.")).toBeTruthy();
    expect(sent(fetch)).toEqual([["/api/properties/p1/use", { use: "commercial", starts_on: "2026-11-01" }]]);
    expect(refresh).toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("says when nothing changed, and why a save was refused", async () => {
    server({ changed: false });
    render(<PropertyUseCard propertyId="p1" use="commercial" uses={[]} refresh={() => {}} />);
    expect(screen.getByTestId("property-use").textContent).toContain("set their own deposit return days");
    fireEvent.click(screen.getByRole("button", { name: "Set use" }));
    const form = screen.getByRole("dialog", { name: "Set use" });
    expect((within(form).getByLabelText("Use") as HTMLSelectElement).value).toBe("residential");
    fireEvent.change(within(form).getByLabelText("Use"), { target: { value: "commercial" } });
    fireEvent.click(within(form).getByRole("button", { name: "Save use" }));
    expect(await screen.findByText("Nothing changed.")).toBeTruthy();
    cleanup();

    server({ detail: "no such property" }, 404);
    render(<PropertyUseCard propertyId="p1" use="commercial" uses={[]} refresh={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: "Set use" }));
    fireEvent.click(screen.getByRole("button", { name: "Save use" }));
    expect(await screen.findByText("no such property")).toBeTruthy();
  });
});

describe("DepositTermsCard", () => {
  it("sets a commercial lease's return days", async () => {
    const fetch = server({ changed: true });
    render(<DepositTermsCard leaseId="l1" terms={{ use: "commercial", return_days: null, vacated_on: null }}
      refresh={() => {}} />);
    expect(screen.getByTestId("deposit-terms").textContent).toContain("no deposit return days on file");
    fireEvent.click(screen.getByRole("button", { name: "Set return days" }));
    const form = screen.getByRole("dialog", { name: "Set deposit return days" });
    fireEvent.change(within(form).getByLabelText("Return days"), { target: { value: "400" } });
    fireEvent.click(within(form).getByRole("button", { name: "Save return days" }));
    expect(await within(form).findByText("Days are a whole number, 0 to 365.")).toBeTruthy();
    expect(fetch).not.toHaveBeenCalled();

    fireEvent.change(within(form).getByLabelText("Return days"), { target: { value: "30" } });
    fireEvent.click(within(form).getByRole("button", { name: "Save return days" }));
    expect(await screen.findByText("Due back 30 days after its last day.")).toBeTruthy();
    expect(sent(fetch)).toEqual([["/api/leases/l1/deposit-return-days", { return_days: 30 }]]);
  });

  it("keeps the days on file and says when nothing changed; a residential lease takes none", async () => {
    server({ changed: false });
    render(<DepositTermsCard leaseId="l1" terms={{ use: "commercial", return_days: 45, vacated_on: null }}
      refresh={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: "Set return days" }));
    expect((screen.getByLabelText("Return days") as HTMLInputElement).value).toBe("45");
    fireEvent.click(screen.getByRole("button", { name: "Save return days" }));
    expect(await screen.findByText("Nothing changed.")).toBeTruthy();
    cleanup();

    render(<DepositTermsCard leaseId="l1" terms={{ use: "residential", return_days: null, vacated_on: "2026-10-20" }}
      refresh={() => {}} />);
    expect(screen.getByTestId("deposit-terms").textContent).toContain("The tenants left on 10/20/2026.");
    expect(screen.queryByRole("button", { name: "Set return days" })).toBeNull();
  });
});
