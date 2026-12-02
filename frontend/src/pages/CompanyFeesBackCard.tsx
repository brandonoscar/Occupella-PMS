import { useEffect, useState } from "react";
import { ApiError, api } from "../api";
import { Button } from "../components/Button";
import { useConfirm } from "../components/Confirm";
import { Notice } from "../components/Notice";
import { Card } from "../components/Shell";
import { money } from "../money";
import { requestId } from "../rent";
import type { Recorder } from "./LeaseForms";

// What the company owes back of the fees it keeps that a lease's end credited once the tenant had
// paid them in full (migration 20261116000220, docs/edge-cases.md M-153; src/pms/api/rent.py).
export type FeesBack = { owed: string; held: string; short: string; deposited?: string };

function feesBackPath(leaseId: string): string {
  return `/api/rent/leases/${leaseId}/company-fees-back`;
}

// "The company owes back $15.48 of the fees it keeps, for the days after the lease ended."
export function owedBackLine(back: FeesBack): string {
  return `The company owes back ${money(back.owed)} of the fees it keeps, for the days after the lease ended.`;
}

// Its fees there were taken out of trust already: the company's own money goes in first.
export function shortLine(back: FeesBack): string | null {
  if (Number(back.short) <= 0) return null;
  return `Its fee account holds ${money(back.held)} of it: the company deposits ${money(back.short)} of its own money first.`;
}

// Shown only while something is owed back: the lease's end gives it back by itself when the
// company's fee account holds it, so what is here waited for the company's own deposit.
export function CompanyFeesBackCard({ leaseId, version, record }: {
  leaseId: string;
  // Read again whenever the lease is.
  version: unknown;
  record: Recorder;
}) {
  const [back, setBack] = useState<FeesBack | null>(null);
  const [unread, setUnread] = useState("");
  const [id, setId] = useState(requestId);
  const { ask, prompt } = useConfirm();
  useEffect(() => {
    api.get<FeesBack>(feesBackPath(leaseId)).then((found) => {
      setBack(found);
      setUnread("");
    }).catch((failed) => {
      setUnread(`What the company owes back couldn't load: ${failed instanceof ApiError ? failed.detail : String(failed)}`);
    });
  }, [leaseId, version]);
  if (unread !== "") return <Notice tone="error">{unread}</Notice>;
  if (back === null || Number(back.owed) <= 0) return null;
  const short = shortLine(back);
  return (
    <Card title="Fees the company gives back">
      <p className="text-base text-ink" data-testid="fees-back">{owedBackLine(back)}</p>
      {short && <p className="mt-1 text-sm text-ink-muted">{short}</p>}
      <div className="mt-3">
        <Button variant="secondary"
          says="Moves it from the company's fee account to the tenant's prepaid rent, which pays what the lease owes or goes back at move-out."
          onClick={() => ask(
            `Give back ${money(back.owed)} as the tenant's prepaid rent?`
              + (Number(back.short) > 0 ? ` ${money(back.short)} of the company's own money goes into trust first.` : ""),
            async () => {
              const done = await record(feesBackPath(leaseId), { request_id: id },
                () => `Gave back ${money(back.owed)} as prepaid rent.`);
              if (done) setId(requestId());
            },
            "Give it back",
          )}>
          Give back {money(back.owed)}
        </Button>
      </div>
      {prompt}
    </Card>
  );
}
