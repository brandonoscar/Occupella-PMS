import { describe, expect, it } from "vitest";
import { depositTermsLine, returnDaysOf, useLine } from "./commercial";

describe("commercial leases", () => {
  it("reads a property's use from a day, and who set it", () => {
    expect(useLine({ use: "commercial", starts_on: "2026-01-01", recorded_by: "Manager 1", recorded_at: "2026-11-15" }))
      .toBe("Commercial from 01/01/2026, set by Manager 1");
    expect(useLine({ use: "residential", starts_on: "2026-12-01", recorded_by: null, recorded_at: "2026-11-15" }))
      .toBe("Residential from 12/01/2026");
  });

  it("says how a lease's deposit is due back", () => {
    expect(depositTermsLine({ use: "commercial", return_days: 30, vacated_on: null }))
      .toBe("A commercial lease: its deposit is due back 30 days after its last day, as its terms set.");
    expect(depositTermsLine({ use: "commercial", return_days: 1, vacated_on: null }))
      .toContain("due back 1 day after");
    expect(depositTermsLine({ use: "commercial", return_days: null, vacated_on: "2026-10-01" }))
      .toContain("no deposit return days on file: the strictest rule found holds");
    expect(depositTermsLine({ use: "residential", return_days: null, vacated_on: "2026-10-20" }))
      .toBe("A residential lease: its deposit is due back 14 days after the tenants left, 10 while it owes"
        + " nothing, the strictest rule found. The tenants left on 10/20/2026.");
    expect(depositTermsLine({ use: "residential", return_days: 30, vacated_on: null }))
      .toMatch(/strictest rule found\.$/);
  });

  it("takes return days as a whole number from 0 to 365", () => {
    expect(returnDaysOf(" 45 ")).toBe(45);
    expect(returnDaysOf("0")).toBe(0);
    expect(returnDaysOf("365")).toBe(365);
    expect(returnDaysOf("366")).toBeNull();
    expect(returnDaysOf("4.5")).toBeNull();
    expect(returnDaysOf("")).toBeNull();
    expect(returnDaysOf("thirty")).toBeNull();
  });
});
