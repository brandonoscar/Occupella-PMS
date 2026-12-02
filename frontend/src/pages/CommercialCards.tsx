import { useState } from "react";
import { Badge } from "../components/Badge";
import { Button } from "../components/Button";
import { Field } from "../components/Field";
import { Form } from "../components/Form";
import { Notice } from "../components/Notice";
import { Said } from "../components/Said";
import { Select } from "../components/Select";
import { Card } from "../components/Shell";
import { SidePanel } from "../components/SidePanel";
import type { DepositTerms, PropertyUse, Use } from "../commercial";
import { USE_WORDS, depositTermsLine, returnDaysOf, useLine } from "../commercial";
import { companyDay, usDate } from "../money";
import { useRecord } from "./useRecord";

// Commercial leases (migration 20261116000300, D-129): on a property's page its use from a day;
// on a lease's page what its deposit's deadline counts by, and a commercial lease's own return
// days.

export function PropertyUseCard({ propertyId, use, uses, refresh }: {
  propertyId: string;
  use: Use;
  uses: PropertyUse[];
  refresh: () => void;
}) {
  const [setting, setSetting] = useState(false);
  const { said, error, record } = useRecord(refresh);
  return (
    <Card title="Use">
      <div className="flex flex-col gap-3">
        <Said>{said}</Said>
        <p className="flex flex-wrap items-center gap-2 text-base" data-testid="property-use">
          <Badge tone={use === "commercial" ? "info" : "neutral"}>{USE_WORDS[use]}</Badge>
          <span className="text-sm text-ink-muted">
            {use === "commercial"
              ? "Its leases set their own deposit return days."
              : "Its deposits follow the strictest residential rule found."}
          </span>
        </p>
        {uses.length > 0 && (
          <ul className="text-sm text-ink-muted" aria-label="Uses from each day">
            {uses.map((u) => <li key={`${u.starts_on}-${u.recorded_at}-${u.use}`}>{useLine(u)}</li>)}
          </ul>
        )}
        <div><Button variant="secondary" onClick={() => setSetting(true)}>Set use</Button></div>
      </div>
      {setting && (
        <SidePanel title="Set use" onClose={() => setSetting(false)}>
          <UseForm current={use} onSave={async (body) => {
            const saved = await record<{ changed: boolean }>(`/api/properties/${propertyId}/use`, body,
              (answer) => (answer.changed
                ? `${USE_WORDS[body.use]} from ${usDate(body.starts_on)}.`
                : "Nothing changed."));
            if (saved) setSetting(false);
          }} />
          <Notice tone="error">{error}</Notice>
        </SidePanel>
      )}
    </Card>
  );
}

function UseForm({ current, onSave }: {
  current: Use;
  onSave: (body: { use: Use; starts_on: string }) => Promise<void>;
}) {
  const [use, setUse] = useState<Use>(current === "commercial" ? "residential" : "commercial");
  const [from, setFrom] = useState(companyDay());
  return (
    <Form className="flex flex-col gap-3" onSubmit={(event) => {
      event.preventDefault();
      return onSave({ use, starts_on: from });
    }}>
      <p className="text-sm text-ink-muted">
        A lease is commercial when its property is on the lease&apos;s last day. A commercial lease&apos;s deposit is
        due back by the days its terms set; residential deposit laws don&apos;t reach most commercial leases.
      </p>
      <Select label="Use" id="property-use" value={use} onChange={(e) => setUse(e.target.value as Use)}>
        <option value="residential">Residential</option>
        <option value="commercial">Commercial</option>
      </Select>
      <Field label="From" id="property-use-from" type="date" required value={from}
        onChange={(e) => setFrom(e.target.value)} />
      <div><Button type="submit">Save use</Button></div>
    </Form>
  );
}

export function DepositTermsCard({ leaseId, terms, refresh }: {
  leaseId: string;
  terms: DepositTerms;
  refresh: () => void;
}) {
  const [setting, setSetting] = useState(false);
  const { said, error, record } = useRecord(refresh);
  return (
    <Card title="Deposit return">
      <div className="flex flex-col gap-3">
        <Said>{said}</Said>
        <p className="text-base" data-testid="deposit-terms">{depositTermsLine(terms)}</p>
        {terms.use === "commercial" && (
          <div><Button variant="secondary" onClick={() => setSetting(true)}>Set return days</Button></div>
        )}
      </div>
      {setting && (
        <SidePanel title="Set deposit return days" onClose={() => setSetting(false)}>
          <ReturnDaysForm days={terms.return_days} onSave={async (n) => {
            const saved = await record<{ changed: boolean }>(`/api/leases/${leaseId}/deposit-return-days`,
              { return_days: n }, (answer) => (answer.changed ? `Due back ${n} days after its last day.` : "Nothing changed."));
            if (saved) setSetting(false);
          }} />
          <Notice tone="error">{error}</Notice>
        </SidePanel>
      )}
    </Card>
  );
}

function ReturnDaysForm({ days, onSave }: { days: number | null; onSave: (n: number) => Promise<void> }) {
  const [typed, setTyped] = useState(days === null ? "" : String(days));
  const [wrong, setWrong] = useState("");
  return (
    <Form className="flex flex-col gap-3" onSubmit={(event) => {
      event.preventDefault();
      const n = returnDaysOf(typed);
      if (n === null) {
        setWrong("Days are a whole number, 0 to 365.");
        return;
      }
      setWrong("");
      return onSave(n);
    }}>
      <p className="text-sm text-ink-muted">
        The days the lease&apos;s terms give to return its deposit, counted from its last day.
      </p>
      <Field label="Return days" id="deposit-return-days" inputMode="numeric" required value={typed}
        onChange={(e) => setTyped(e.target.value)} />
      <Notice tone="error">{wrong}</Notice>
      <div><Button type="submit">Save return days</Button></div>
    </Form>
  );
}
