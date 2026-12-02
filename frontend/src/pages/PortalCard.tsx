import { useState } from "react";
import { Badge } from "../components/Badge";
import { Button } from "../components/Button";
import { useConfirm } from "../components/Confirm";
import { Field } from "../components/Field";
import { Form } from "../components/Form";
import { Notice } from "../components/Notice";
import { Said } from "../components/Said";
import { Card } from "../components/Shell";
import type { Made, TenantLogin } from "../logins";
import { inviteSaid } from "../logins";
import type { Portal } from "../rentals";
import { PORTAL } from "../rentals";
import { useRecord } from "./useRecord";

type Invitee = {
  kind: "staff" | "owner" | "tenant";
  personId: string;
  name: string;
  portal: Portal;
  // The login's email, or else the contact email to start from.
  email: string | null;
  refresh: () => void;
};

const DISABLED = "This login is disabled: an admin brings it back from Settings, Logins.";

// What an invite does, said under its button (rule 1): whom it goes to, and that a password in use
// keeps working until the new link is used. To someone who signs in already it is only emailed,
// never shown (U-014); a staff member's of those waits for another admin first (U-015).
function inviteSays(to: string, name: string, portal: Portal, emailOn: boolean, kind: Invitee["kind"]): string {
  const where = to || "that address";
  if (portal === "active") {
    return (kind === "staff"
      ? `${name} signs in already: another admin approves first, then it's emailed to ${where}, never shown.`
      : `${name} signs in already: it's emailed to ${where} only, never shown.`)
      + " Their old password works until it's used.";
  }
  const sends = emailOn
    ? `Emails ${where} a link to set a password; it shows here once too.`
    : `Shows a link here once for you to give ${name}; nothing is emailed.`;
  return sends + " It works once, within 7 days.";
}

function InviteLink({ link, name }: { link: string; name: string }) {
  return link ? (
    <input readOnly aria-label={`Invite link, ${name}`} value={link}
      className="w-full rounded-sm border border-line-strong bg-sunken px-2 py-1.5 font-mono text-sm break-all text-ink" />
  ) : null;
}

// An invite to sign in, typed to an email (staff, from the staff page): emailed when the server
// sends email (ADR 0007), and its link shown once too, to copy and send yourself if the email
// doesn't arrive. A new one resets the password; for someone who signs in already it is only
// emailed. A disabled login takes no invite until an admin brings it back. `emailOn`: whether this
// server sends email (Me.email_on), so its line says whether the invite is emailed.
export function InviteForm({ kind, personId, name, portal, email, emailOn, refresh }: Invitee & { emailOn: boolean }) {
  const [address, setAddress] = useState(email ?? "");
  const [link, setLink] = useState("");
  const { said: done, error, record } = useRecord(refresh);
  if (portal === "disabled") return <p className="text-sm text-ink-subtle">{DISABLED}</p>;
  return (
    <div className="flex flex-col gap-3">
      <Form className="flex flex-wrap items-end gap-3" onSubmit={(event) => {
        event.preventDefault();
        return record<Made>("/api/invites", { kind, person_id: personId, email: address.trim() }, (made) => {
          setLink(made.url ?? "");
          return inviteSaid(made, address.trim(), name);
        });
      }}>
        <Field label="Email to sign in with" id={`login-email-${personId}`} type="email" required value={address}
          onChange={(event) => setAddress(event.target.value)} />
        <Button type="submit" variant="secondary" says={inviteSays(address.trim(), name, portal, emailOn, kind)}>
          {portal !== "no login" ? "Send a new invite" : kind === "staff" ? "Invite to sign in" : "Invite to the portal"}
        </Button>
      </Form>
      <InviteLink link={link} name={name} />
      <Said>{done}</Said>
      <Notice tone="error">{error}</Notice>
    </div>
  );
}

// Another login for a tenant that is a company (its accounts payable, its facilities people; the
// founder, 11/15): its own email and invite, signing in to the same leases. Named before it goes.
function AnotherLogin({ personId, name, emailOn, refresh, onLink }: {
  personId: string;
  name: string;
  emailOn: boolean;
  refresh: () => void;
  onLink: (link: string) => void;
}) {
  const [address, setAddress] = useState("");
  const { said: done, error, record } = useRecord(refresh);
  const { ask, prompt } = useConfirm();
  return (
    <div className="flex flex-col gap-2">
      <Form className="flex flex-wrap items-end gap-3" onSubmit={(event) => {
        event.preventDefault();
        const to = address.trim();
        ask(
          `Invite ${to} to sign in for ${name} too? They see ${name}'s leases, payments and repairs.`
            + (emailOn ? " The invite is emailed to them." : " Nothing is emailed: you give them the link shown here."),
          () => record<Made>("/api/invites", { kind: "tenant", person_id: personId, email: to, another: true }, (made) => {
            onLink(made.url ?? "");
            setAddress("");
            return inviteSaid(made, to, name);
          }),
          emailOn ? "Send invite" : "Make the link",
        );
      }}>
        <Field label="Email for another login" id={`another-login-${personId}`} type="email" required value={address}
          onChange={(event) => setAddress(event.target.value)} />
        <Button type="submit" variant="secondary">Invite another login</Button>
      </Form>
      <Said>{done}</Said>
      <Notice tone="error">{error}</Notice>
      {prompt}
    </div>
  );
}

// An owner's or a tenant's portal login on their page (ADR 0010 phase 3): its state and, in one
// click, an invite to the email in their contact details, named before it goes (rule 3): emailed
// while this server, or the app it is part of, emails invites (`emailOn`, Me.invites_on), else a
// link shown once for staff to give. To someone who signs in already it is only emailed, never
// shown (U-014). With no email on file it says so and opens their contact details to add one. A
// tenant's lists every login of theirs and invites another (`logins`).
export function PortalCard({ kind, personId, name, portal, loginEmail, contactEmail, emailOn, refresh, onEditContact, logins }: {
  kind: "owner" | "tenant";
  personId: string;
  name: string;
  portal: Portal;
  loginEmail: string | null;
  contactEmail: string | null;
  emailOn: boolean;
  refresh: () => void;
  onEditContact: () => void;
  logins?: TenantLogin[];
}) {
  const [link, setLink] = useState("");
  const { said: done, error, record } = useRecord(refresh);
  const { ask, prompt } = useConfirm();
  const again = portal !== "no login";
  const label = again ? "Send a new invite" : "Invite to the portal";
  const several = (logins ?? []).length > 1;
  return (
    <Card title="Portal">
      <div className="flex flex-col gap-3">
        {several ? (
          <ul aria-label="Portal logins" className="flex flex-col gap-1.5">
            {(logins ?? []).map((login) => (
              <li key={login.login_id} className="flex flex-wrap items-center gap-2 text-base">
                <Badge tone={PORTAL[login.portal].tone}>{PORTAL[login.portal].word}</Badge>
                <span className="text-ink-muted">Signs in as {login.email}</span>
              </li>
            ))}
          </ul>
        ) : (
          <p className="flex flex-wrap items-center gap-2 text-base">
            <Badge tone={PORTAL[portal].tone}>{PORTAL[portal].word}</Badge>
            {loginEmail && <span className="text-ink-muted">Signs in as {loginEmail}</span>}
          </p>
        )}
        {portal === "disabled" ? (
          <p className="text-sm text-ink-subtle">{DISABLED}</p>
        ) : contactEmail === null ? (
          <div className="flex flex-wrap items-center gap-3">
            <p className="text-sm text-ink-muted">No email on file, so no invite can go to {name}.</p>
            <Button variant="secondary" size="sm" onClick={onEditContact}>Edit contact details</Button>
          </div>
        ) : portal === "active" && !emailOn ? (
          <p className="text-sm text-ink-subtle">
            {name} signs in already, and this server sends no email: a new invite would go only by email. They keep
            their password, or reset it themselves once this server sends email.
          </p>
        ) : (
          <>
            <div>
              <Button variant="secondary" onClick={() => ask(
                portal === "active"
                  ? `Email ${name} a new invite at ${contactEmail}? They sign in already, so it goes to that address only`
                    + " and isn't shown here. Using it sets a new password; until then, the one they have still works."
                  : (emailOn
                    ? `Email ${name} an invite to the portal at ${contactEmail}?`
                    : `Make ${name} an invite link for ${contactEmail}? Nothing is emailed: you give them the link shown here.`)
                    + " They set their own password with it; the link works once, within 7 days.",
                () => record<Made>("/api/invites", { kind, person_id: personId, email: contactEmail }, (made) => {
                  setLink(made.url ?? "");
                  return inviteSaid(made, contactEmail, name);
                }), emailOn ? "Send invite" : "Make the link")}>
                {label}
              </Button>
            </div>
            <p className="text-sm text-ink-subtle">
              {emailOn
                ? `Goes to ${contactEmail}, the email in their contact details. The link works once.`
                : `For ${contactEmail}, the email in their contact details. This server sends no email, so you give them the link; it works once.`}
            </p>
          </>
        )}
        {kind === "tenant" && again && (
          <AnotherLogin personId={personId} name={name} emailOn={emailOn} refresh={refresh} onLink={setLink} />
        )}
        <InviteLink link={link} name={name} />
        <Said>{done}</Said>
        <Notice tone="error">{error}</Notice>
        {prompt}
      </div>
    </Card>
  );
}
