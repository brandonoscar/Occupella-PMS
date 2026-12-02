// Everyone who may sign in, as Settings, Logins lists them (src/pms/api/people.py).
import type { BadgeTone } from "./components/Badge";
import type { Portal } from "./rentals";

export type Person = {
  kind: "staff" | "owner" | "tenant";
  person_id: string;
  name: string;
  email: string | null;
  login_id: string | null;
  status: Portal;
};

export const ROLE: Record<Person["kind"], string> = { staff: "Staff", owner: "Owner", tenant: "Tenant" };

// Where a person's own page is: an owner's or tenant's, or the staff page for staff.
export function personHref(person: Person): string {
  return person.kind === "owner" ? `/owners/${person.person_id}`
    : person.kind === "tenant" ? `/tenants/${person.person_id}`
    : "/settings/staff";
}

// A login's state as a badge: signed in is fine, an invite out is news, none yet is neutral, and
// a disabled one waits for an admin to bring it back.
export const LOGIN: Record<Portal, { label: string; tone: BadgeTone }> = {
  "no login": { label: "No login", tone: "neutral" },
  invited: { label: "Invited", tone: "info" },
  active: { label: "Active", tone: "positive" },
  disabled: { label: "Disabled", tone: "caution" },
};

// An invite as the API answers it (src/pms/api/app.py, InviteLink): its link, shown once; none
// for a login that signs in already, whose invite only goes by email (docs/edge-cases.md U-014),
// and for a staff member of those, a request a second admin approves first (U-015).
export type Made = {
  url: string | null;
  emailed: boolean;
  sent_to?: string | null;
  waiting_for?: string | null;
};

// What an invite did, in a line.
export function inviteSaid(made: Made, address: string, name: string): string {
  const to = made.sent_to ?? address;
  if (made.waiting_for) {
    return `${name} signs in already, so another admin approves first, on Settings, Logins. Then it's emailed to ${to}.`;
  }
  if (made.url === null) {
    return made.emailed
      ? `Invite emailed to ${to}. ${name} signs in already, so its link isn't shown.`
      : `The invite to ${to} couldn't be sent, and ${name} signs in already, so its link isn't shown. Try again.`;
  }
  return made.emailed
    ? `Invite emailed to ${address}. The link is below too, shown once.`
    : `Invite link made for ${address}; give it to ${name}.`;
}

// A staff member to invite again, waiting for a second admin (src/pms/api/staff_invites.py).
export type InviteRequest = {
  id: string;
  login_id: string;
  staff_id: string;
  name: string;
  email: string;
  asked_by: string;
  asked_at: string;
  // Whether the signed-in admin asked it: they can't approve it.
  yours: boolean;
};

// A tenant's portal logins: a company signs in with several, each its own email.
export type TenantLogin = { login_id: string; email: string; portal: Portal };
