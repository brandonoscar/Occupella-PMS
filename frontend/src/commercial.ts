// Commercial leases (migration 20261116000300, the founder's decisions of 11/15, D-129): a
// property's use from a day, and a lease's deposit terms as src/pms/api/commercial.py sends them.
import { usDate } from "./money";

export type Use = "residential" | "commercial";
export type PropertyUse = { use: Use; starts_on: string; recorded_by: string | null; recorded_at: string };
// What a lease's deposit deadline counts by: its property's use on its last day (today while it
// has none), a commercial lease's own return days, the day staff recorded its tenants left.
export type DepositTerms = { use: Use; return_days: number | null; vacated_on: string | null };

export const USE_WORDS: Record<Use, string> = { residential: "Residential", commercial: "Commercial" };

// "Commercial from 01/01/2026, set by Manager 1".
export function useLine(use: PropertyUse): string {
  const by = use.recorded_by ? `, set by ${use.recorded_by}` : "";
  return `${USE_WORDS[use.use]} from ${usDate(use.starts_on)}${by}`;
}

function days(n: number): string {
  return `${n} day${n === 1 ? "" : "s"}`;
}

// How a lease's deposit is due back, in a line on its page.
export function depositTermsLine(terms: DepositTerms): string {
  const left = terms.vacated_on ? ` The tenants left on ${usDate(terms.vacated_on)}.` : "";
  if (terms.use === "commercial") {
    return terms.return_days === null
      ? "A commercial lease with no deposit return days on file: the strictest rule found holds, 14 days" +
          " after its last day, 10 while it owes nothing."
      : `A commercial lease: its deposit is due back ${days(terms.return_days)} after its last day, as its` +
          " terms set.";
  }
  return "A residential lease: its deposit is due back 14 days after the tenants left, 10 while it owes" +
    ` nothing, the strictest rule found.${left}`;
}

// The return days typed in, as the API takes them: a whole number of days, 0 to 365.
export function returnDaysOf(typed: string): number | null {
  const text = typed.trim();
  if (!/^\d{1,3}$/.test(text)) return null;
  const n = Number(text);
  return n <= 365 ? n : null;
}
