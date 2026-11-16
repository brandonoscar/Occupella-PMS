import { useEffect, useState } from "react";
import { ApiError, api } from "../api";
import { Badge } from "../components/Badge";
import { Button } from "../components/Button";
import { Field } from "../components/Field";
import { Form } from "../components/Form";
import { Notice } from "../components/Notice";
import { RowMenu } from "../components/RowMenu";
import { Select } from "../components/Select";
import { Said } from "../components/Said";
import { Card } from "../components/Shell";
import { SidePanel } from "../components/SidePanel";
import { usDate } from "../money";
import { useRecord } from "./useRecord";

const PAYMENT_KEYS = "/api/payments/keys";

export type PaymentKeys = {
  using: "own" | "server" | "none" | "unreadable" | "test_refused";
  server_partner: string | null;
  mode: "test" | "live" | null;
  ends_in: string | null;
  webhook_url: string;
  // The events the endpoint must be sent (docs/edge-cases.md P-012).
  webhook_events: string[];
  changed_at: string | null;
  changed_by: string | null;
  // What Stripe says is wrong with the keys in use, in words (docs/edge-cases.md P-006, P-007).
  stripe_says: string[];
  can_keep: boolean;
  may_change: boolean;
  // The company's operating trust accounts, and the one its keys pay out to: only that one's
  // payments go through them (docs/edge-cases.md P-034).
  banks?: { id: string; name: string }[];
  pays_out_to?: string | null;
};

// What the company's payments go through now, in a line.
export function keysLine(keys: PaymentKeys): string {
  switch (keys.using) {
    case "own":
      return `Your Stripe account, key ending in ${keys.ends_in}`;
    case "server":
      return keys.server_partner === "fake" ? "Using the test payments partner." : "Using this server's Stripe account.";
    case "unreadable":
      return "Your keys can't be read on this server. Enter them again.";
    case "test_refused":
      return "Your keys are test keys, which take no payments here. Enter your live keys.";
    default:
      return "Not set. Tenants and owners can't pay online.";
  }
}

// Keys of the company's own that take no payment here: unreadable, or test keys on a live server.
const keysRefused = (keys: PaymentKeys) => keys.using === "unreadable" || keys.using === "test_refused";

// Company setup: the company's own Stripe keys (the founder's review of 11/03, item 4). An admin
// enters them; the server keeps them sealed and only ever shows the last four.
export function PaymentKeysCard() {
  const [keys, setKeys] = useState<PaymentKeys | null>(null);
  const [error, setError] = useState("");
  const [editing, setEditing] = useState(false);
  const [runs, setRuns] = useState(0);
  const refresh = () => setRuns((n) => n + 1);
  const { said, error: refused, record } = useRecord(refresh);
  useEffect(() => {
    api.get<PaymentKeys>(PAYMENT_KEYS).then(setKeys)
      .catch((failed) => setError(failed instanceof ApiError ? failed.detail : String(failed)));
  }, [runs]);

  return (
    <Card title="Stripe keys">
      <Said>{said}</Said>
      {keys === null ? (
        <Notice tone={error ? "error" : "info"}>{error || "Loading"}</Notice>
      ) : (
        <>
          {keysRefused(keys) && <Notice tone="error">{keysLine(keys)}</Notice>}
          {keys.stripe_says.map((says) => <Notice key={says} tone="error">{says}</Notice>)}
          <div className="flex flex-wrap items-center gap-2">
            {!keysRefused(keys) && <p className="text-base text-ink" data-testid="payment-keys">{keysLine(keys)}</p>}
            {keys.using === "own" && keys.mode !== null && (
              <Badge tone={keys.mode === "live" ? "positive" : "caution"}>{keys.mode === "live" ? "Live" : "Test"}</Badge>
            )}
            {(keys.using === "own" || keysRefused(keys)) && keys.may_change && (
              <RowMenu label="Stripe keys" actions={[{
                label: "Remove keys",
                danger: true,
                confirm: keys.server_partner
                  ? "Remove your Stripe keys? Payments go back to this server's account."
                  : "Remove your Stripe keys? Tenants and owners can't pay online until you add them again.",
                onSelect: () => record(`${PAYMENT_KEYS}/remove`, {}, () => "Removed your Stripe keys."),
              }]} />
            )}
          </div>
          {keys.changed_at && (
            <p className="mt-1 text-sm text-ink-muted">
              Changed {usDate(keys.changed_at.slice(0, 10))} by {keys.changed_by}.
            </p>
          )}
          <dl className="mt-3 text-sm">
            <dt className="text-ink-muted">Webhook URL</dt>
            <dd className="break-all font-mono text-ink" data-testid="webhook-url">{keys.webhook_url}</dd>
          </dl>
          <p className="mt-1 text-sm text-ink-muted">
            In Stripe, add this as a webhook endpoint and pick the events below. Without them a bank
            payment never shows as paid.
          </p>
          {/* Stripe's own names, to copy into its dashboard: a field's value, as a link to copy is. */}
          <textarea readOnly aria-label="Webhook events to send" rows={keys.webhook_events.length}
            value={keys.webhook_events.join("\n")}
            className="mt-1 w-full rounded-sm border border-line-strong bg-sunken px-2 py-1.5 text-sm text-ink" />
          {(keys.banks ?? []).length > 1
            && (keys.using === "own" || (keys.using === "server" && keys.server_partner !== "fake")) && (
            <PaysOutTo key={keys.pays_out_to ?? ""} keys={keys} save={(id) =>
              record(`${PAYMENT_KEYS}/bank`, { bank_account_id: id }, () => "Saved where your Stripe keys pay out.")} />
          )}
          {!keys.can_keep && <Notice tone="info">This server can't keep keys. Ask whoever runs it to set PMS_DATA_KEY.</Notice>}
          {keys.may_change && keys.can_keep && (
            <div className="mt-3">
              <Button variant="secondary" onClick={() => setEditing(true)}>
                {keys.using === "own" ? "Replace keys" : "Enter keys"}
              </Button>
            </div>
          )}
          {editing && (
            <SidePanel title="Stripe keys" onClose={() => setEditing(false)}>
              <KeysForm save={(body) =>
                record(PAYMENT_KEYS, body, () => "Saved your Stripe keys.").then((ok) => {
                  if (ok) setEditing(false);
                })} />
              <Notice tone="error">{refused}</Notice>
            </SidePanel>
          )}
        </>
      )}
    </Card>
  );
}

// With several operating trust accounts, one Stripe account pays out to one of them: an admin
// says which (from the Stripe dashboard), and only its payments go through the keys; the others
// take none online but through a Stripe account connected for each.
function PaysOutTo({ keys, save }: { keys: PaymentKeys; save: (id: string) => unknown }) {
  const [chosen, setChosen] = useState(keys.pays_out_to ?? "");
  const named = keys.banks?.find((bank) => bank.id === keys.pays_out_to);
  return (
    <div className="mt-3 flex flex-col gap-2">
      <p className="text-base" data-testid="keys-pay-out-to">
        {named
          ? `Your Stripe keys take the payments of ${named.name} only.`
          : "Your Stripe keys take no payments until you say which trust account Stripe pays out to."}
      </p>
      {keys.may_change && (
        <div className="flex flex-wrap items-end gap-2">
          <Select label="Stripe pays out to" id="keys-bank" value={chosen} onChange={(e) => setChosen(e.target.value)}>
            <option value="" disabled>Choose a trust account</option>
            {(keys.banks ?? []).map((bank) => <option key={bank.id} value={bank.id}>{bank.name}</option>)}
          </Select>
          <Button variant="secondary" disabled={!chosen || chosen === keys.pays_out_to} onClick={() => save(chosen)}>
            Save payout account
          </Button>
        </div>
      )}
    </div>
  );
}

function KeysForm({ save }: { save: (body: unknown) => Promise<void> }) {
  const [secretKey, setSecretKey] = useState("");
  const [webhookSecret, setWebhookSecret] = useState("");
  return (
    <Form className="flex flex-col gap-3" onSubmit={(event) => {
      event.preventDefault();
      return save({ secret_key: secretKey, webhook_secret: webhookSecret });
    }}>
      <Field label="Secret key" id="stripe-secret-key" type="password" autoComplete="off" required
        placeholder="sk_live_…" value={secretKey} onChange={(e) => setSecretKey(e.target.value)} />
      <Field label="Webhook signing secret" id="stripe-webhook-secret" type="password" autoComplete="off" required
        placeholder="whsec_…" value={webhookSecret} onChange={(e) => setWebhookSecret(e.target.value)} />
      <div>
        <Button type="submit">Save keys</Button>
      </div>
    </Form>
  );
}
