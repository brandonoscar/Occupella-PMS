import { KeyRound } from "lucide-react";
import { useEffect, useState } from "react";
import type { Me } from "../api";
import { ApiError, api } from "../api";
import { Badge } from "../components/Badge";
import { Button } from "../components/Button";
import { useConfirm } from "../components/Confirm";
import { EmptyState } from "../components/EmptyState";
import { Field } from "../components/Field";
import { Form } from "../components/Form";
import { Notice } from "../components/Notice";
import { RowMenu } from "../components/RowMenu";
import type { RowAction } from "../components/RowMenu";
import { Said } from "../components/Said";
import { Card, PageHeader, Shell } from "../components/Shell";
import { SidePanel } from "../components/SidePanel";
import { Wide } from "../components/Wide";
import type { InviteRequest, Made, Person } from "../logins";
import { LOGIN, ROLE, inviteSaid, personHref } from "../logins";
import { usDate } from "../money";
import type { Portal } from "../rentals";
import { GoLink } from "./NeedsAttention";
import { STAFF_NAV } from "./staffNav";
import { useRecord } from "./useRecord";

const LINK = "font-medium text-iris hover:text-iris-hover hover:underline";
const FILTER = "h-9 rounded-sm border border-line-strong bg-canvas px-2 text-sm text-ink";
const STATUSES: Portal[] = ["active", "invited", "no login", "disabled"];

// Bringing a disabled login back (U-010): an admin says why, in a side panel; the person signs in
// again once they accept a new invite, their old password and sessions staying ended.
function EnablePanel({ person, onDone, onClose }: {
  person: Person;
  onDone: (said: string) => void;
  onClose: () => void;
}) {
  const [reason, setReason] = useState("");
  const { error, record } = useRecord(() => undefined, (said) => said && onDone(said));
  return (
    <SidePanel title={`Enable ${person.name}'s login`} onClose={onClose}>
      <p className="text-sm text-ink-muted">
        They sign in again once they accept a new invite, sent from {person.kind === "staff" ? "the staff page" : "their page"}.
        Their old password and sessions stay ended.
      </p>
      <Form className="flex flex-col gap-3" onSubmit={(event) => {
        event.preventDefault();
        return record(`/api/logins/${person.login_id}/enable`, { reason: reason.trim() },
          () => `${person.name}'s login is enabled. Send them a new invite to sign in.`);
      }}>
        <Field label="Why it comes back" id="enable-reason" required maxLength={500} value={reason}
          onChange={(event) => setReason(event.target.value)} />
        <div><Button type="submit">Enable login</Button></div>
      </Form>
      <Notice tone="error">{error}</Notice>
    </SidePanel>
  );
}

// Staff members to invite again, each waiting for a second admin (U-015): another admin approves,
// asked first, and the invite is emailed to the staff member's own address, never shown.
function WaitingInvites({ me, waiting, refresh }: { me: Me; waiting: InviteRequest[]; refresh: () => void }) {
  const { said, error, record } = useRecord(refresh);
  const { ask, prompt } = useConfirm();
  const admin = (me.roles ?? []).includes("admin");
  // What the approval did stays said once the last one leaves the list, as the card goes.
  return (
    <>
    {waiting.length > 0 && <Card title="Waiting for a second admin">
      <ul aria-label="Invites waiting for a second admin" className="flex flex-col gap-3">
        {waiting.map((request) => (
          <li key={request.id} aria-label={request.name} className="flex flex-wrap items-center justify-between gap-3">
            <span className="text-base text-ink">
              {request.name} <span className="text-ink-muted">({request.email}): {request.asked_by} asked to invite them again
              on {usDate(request.asked_at.slice(0, 10))}.</span>
            </span>
            {request.yours ? (
              <span className="text-sm text-ink-subtle">Another admin approves it.</span>
            ) : admin && (
              <Button variant="secondary" size="sm" onClick={() => ask(
                `Email ${request.name} a new invite at ${request.email}? It isn't shown here. Using it sets a new password`
                  + " and authenticator; until then, theirs still work.",
                () => record<Made>(`/api/invites/requests/${request.id}/approve`, {},
                  (made) => inviteSaid(made, request.email, request.name)),
                "Approve and email",
              )}>
                Approve
              </Button>
            )}
          </li>
        ))}
      </ul>
    </Card>}
    <Said>{said}</Said>
    <Notice tone="error">{error}</Notice>
    {prompt}
    </>
  );
}

// Settings → Logins (ADR 0006, step 12): everyone who may sign in and their login's state, by
// status. Invites are on each person's own page (an owner's, a tenant's, the staff page); here a
// login is disabled from its row's menu, and an admin brings a disabled one back (U-010), and
// approves inviting again a staff member another admin asked to (U-015).
export function LoginsPage({ me }: { me: Me }) {
  const [people, setPeople] = useState<Person[] | null>(null);
  const [waiting, setWaiting] = useState<InviteRequest[]>([]);
  const [status, setStatus] = useState<Portal | "">("");
  const [enabling, setEnabling] = useState<Person | null>(null);
  const [error, setError] = useState("");
  const { said, error: refused, record } = useRecord(refresh);
  const [enabled, setEnabled] = useState("");
  const admin = (me.roles ?? []).includes("admin");

  function refresh() {
    const failed = (reason: unknown) => setError(reason instanceof ApiError ? reason.detail : String(reason));
    api.get<Person[]>("/api/people").then(setPeople).catch(failed);
    api.get<InviteRequest[]>("/api/invites/requests").then(setWaiting).catch(failed);
  }
  useEffect(refresh, []);
  const shown = (people ?? []).filter((p) => !status || p.status === status);

  function actions(person: Person): RowAction[] {
    if (person.status === "disabled") {
      return admin ? [{ label: "Enable", onSelect: () => setEnabling(person) }] : [];
    }
    return [{
      label: "Disable", danger: true,
      confirm: `Disable ${person.name}'s login? They are signed out now and can't sign in again until an admin brings it back.`,
      onSelect: () => {
        setEnabled("");
        return record(`/api/logins/${person.login_id}/disable`, {},
          () => `${person.name}'s login is disabled; they are signed out.`);
      },
    }];
  }

  return (
    <Shell me={me} nav={STAFF_NAV}>
      <PageHeader title="Logins" />
      <WaitingInvites me={me} waiting={waiting} refresh={refresh} />
      <div className="flex flex-wrap items-center gap-3">
        <select aria-label="Status" value={status} onChange={(e) => setStatus(e.target.value as Portal | "")} className={FILTER}>
          <option value="">Every status</option>
          {STATUSES.map((s) => <option key={s} value={s}>{LOGIN[s].label}</option>)}
        </select>
      </div>
      <Said>{enabled || said}</Said>
      <Notice tone="error">{refused || error}</Notice>
      {people === null ? (
        !error && <Notice tone="info">Loading</Notice>
      ) : shown.length === 0 ? (
        <EmptyState icon={KeyRound} title="No logins here" />
      ) : (
        <Wide>
          <table className="w-full text-base" aria-label="Logins">
            <thead>
              <tr>
                <th className="text-left">Name</th>
                <th className="text-left">Role</th>
                <th className="text-left">Email</th>
                <th className="text-left">Login</th>
                <th><span className="sr-only">Actions</span></th>
              </tr>
            </thead>
            <tbody>
              {shown.map((person) => (
                <tr key={person.login_id ?? `${person.kind} ${person.person_id}`} aria-label={person.name}>
                  <td><GoLink href={personHref(person)} className={LINK}>{person.name}</GoLink></td>
                  <td className="text-ink-muted">{ROLE[person.kind]}</td>
                  <td className="break-all text-ink-muted">{person.email ?? ""}</td>
                  <td><Badge tone={LOGIN[person.status].tone}>{LOGIN[person.status].label}</Badge></td>
                  <td className="text-right">
                    {person.login_id && person.person_id !== me.person_id && actions(person).length > 0 && (
                      <RowMenu label={person.name} actions={actions(person)} />
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </Wide>
      )}
      {enabling && (
        <EnablePanel person={enabling} onClose={() => setEnabling(null)} onDone={(done) => {
          setEnabling(null);
          setEnabled(done);
          refresh();
        }} />
      )}
    </Shell>
  );
}
