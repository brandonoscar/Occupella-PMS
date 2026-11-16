import { useEffect, useState } from "react";
import { ApiError, api } from "../api";
import { Badge } from "../components/Badge";
import { Button } from "../components/Button";
import { Notice } from "../components/Notice";
import { Said } from "../components/Said";
import { Select } from "../components/Select";
import { Card } from "../components/Shell";
import type { ConnectView, FeePayer } from "../connect";
import { CONNECT, cardFeeLine, connectLine, feesLine, payoutLine, requirementsLine } from "../connect";
import { GoLink } from "./NeedsAttention";
import { useRecord } from "./useRecord";

// Company setup: the company's Stripe accounts, connected to Occupella's platform (docs/adr/
// 0014-stripe-connect.md), one for each operating trust bank account, as each pays out to one
// (docs/edge-cases.md P-034). Each is connected on its bank account's own page, on Stripe's own
// onboarding pages, which return there; this lists each with where it stands, saying so in plain
// words where Stripe pays out to another bank (P-169). Tenants and owners pay by bank or card
// through the Stripe account of the trust account their money goes to, Occupella's fee kept with
// Stripe's out of what reaches it. Staff choose who pays the card fee, warned where a state's
// rule restricts it. Shown only on a server that offers Connect.
export function ConnectCard() {
  const [view, setView] = useState<ConnectView | null>(null);
  const [error, setError] = useState("");
  const [runs, setRuns] = useState(0);
  const { said, error: refused, record } = useRecord(() => setRuns((n) => n + 1));

  useEffect(() => {
    api.get<ConnectView>(CONNECT).then(setView)
      .catch((failed) => setError(failed instanceof ApiError ? failed.detail : String(failed)));
  }, [runs]);

  if (view !== null && !view.offered) return null;
  return (
    <Card title="Stripe Connect">
      <Said>{said}</Said>
      <Notice tone="error">{error || refused}</Notice>
      {view === null ? (
        !error && <Notice tone="info">Loading</Notice>
      ) : (
        <>
          <p className="text-sm text-ink-muted">
            Each operating trust account connects its own Stripe account, which pays out to it, from its own page.
          </p>
          {view.banks.length === 0 ? (
            <p className="mt-2 text-base text-ink-muted" data-testid="connect-status">
              Add an operating trust account on Banking first: each connects its own Stripe account.
            </p>
          ) : (
            <ul className="mt-2 flex flex-col divide-y divide-line" aria-label="Stripe accounts">
              {view.banks.map((bank) => (
                <li key={bank.bank_account_id} className="flex flex-col gap-1 py-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <GoLink href={`/bank-accounts/${bank.bank_account_id}?tab=online`}
                      className="font-medium text-iris hover:underline">{bank.bank_account}</GoLink>
                    {bank.connected && (
                      <Badge tone={bank.using ? "positive" : "caution"}>
                        {bank.using ? "Takes payments" : bank.charges_enabled ? "No payments online" : "Setup not finished"}
                      </Badge>
                    )}
                    {bank.connected && !view.live && <Badge tone="neutral">Test mode</Badge>}
                  </div>
                  <p className="text-base text-ink" data-testid="connect-status">{connectLine(bank)}</p>
                  {requirementsLine(bank) && (
                    <p className="text-sm text-ink-muted" data-testid="connect-requirements">{requirementsLine(bank)}</p>
                  )}
                  {bank.connected && !bank.payout_ok && <Notice tone="error">{payoutLine(bank)}</Notice>}
                </li>
              ))}
            </ul>
          )}
          <p className="mt-2 text-sm text-ink-muted" data-testid="connect-fees">{feesLine(view)}</p>
          {/* Keyed by what the server holds, so a change there starts the choice again: never an
              effect copying it in, which on a slow machine landed after staff picked (CI, 11/15). */}
          <CardFees key={view.card_fee_payer} view={view} save={(payer) =>
            record(`${CONNECT}/card-fees`, { card_fee_payer: payer }, () => "Saved who pays the card fee.")} />
        </>
      )}
    </Card>
  );
}

function CardFees({ view, save }: { view: ConnectView; save: (payer: FeePayer) => unknown }) {
  const [payer, setPayer] = useState<FeePayer>(view.card_fee_payer);
  return (
    <div className="mt-4 flex flex-col gap-2">
      <p className="text-base" data-testid="card-fees">{cardFeeLine(view)}</p>
      <div className="flex flex-wrap items-end gap-2">
        <Select label="Who pays the card fee" id="card-fee-payer" value={payer}
          onChange={(e) => setPayer(e.target.value as FeePayer)}>
          <option value="company">The company, from its fees in trust</option>
          <option value="tenant">The tenant, by credit card only, where their state allows</option>
        </Select>
        <Button variant="secondary" disabled={payer === view.card_fee_payer} onClick={() => save(payer)}>
          Save card fee
        </Button>
      </div>
      <p className="text-sm text-ink-muted">
        Card networks cap a card fee at 3% and never allow one on a debit or prepaid card, so a tenant paying it pays
        by credit card. An owner's payment, and a card fee on autopay, are always the company's.
      </p>
      {view.rules.length > 0 && (
        <div className="text-sm text-ink-muted" data-testid="card-fee-rules">
          <p>State rules where your properties are, as researched (not legal advice: confirm them):</p>
          <ul className="mt-1 list-disc pl-5" aria-label="State rules on card fees">
            {view.rules.map((rule) => (
              <li key={rule.state}>
                {rule.state}: {rule.says}
                {rule.card === "banned" && ". Card fees there are the company's."}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
