import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { InviteForm, PortalCard } from "./PortalCard";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function server(answer: unknown, status = 201) {
  const fetch = vi.fn(async () => new Response(JSON.stringify(answer), { status }));
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

const posted = (fetch: ReturnType<typeof server>) =>
  fetch.mock.calls.map((call) => {
    const [path, init] = call as unknown as [string, RequestInit];
    return [path, JSON.parse(String(init.body))];
  });

const card = (more: Partial<Parameters<typeof PortalCard>[0]> = {}) => (
  <PortalCard kind="tenant" personId="t1" name="Acme Synthetic LLC" portal="active" loginEmail="ap@example.com"
    contactEmail="ap@example.com" emailOn refresh={() => undefined} onEditContact={() => undefined} {...more} />
);

describe("PortalCard", () => {
  it("emails someone who signs in already a new invite, asked first, and never shows its link (U-014)", async () => {
    const fetch = server({ login_id: "l1", url: null, expires_at: null, emailed: true, sent_by: "pms", sent_to: "ap@example.com" });
    render(card());

    fireEvent.click(screen.getByRole("button", { name: "Send a new invite" }));
    const asked = screen.getByRole("alertdialog");
    expect(asked.textContent).toContain("They sign in already, so it goes to that address only and isn't shown here.");
    fireEvent.click(within(asked).getByRole("button", { name: "Send invite" }));

    expect(await screen.findByText("Invite emailed to ap@example.com. Acme Synthetic LLC signs in already, so its link isn't shown."))
      .toBeTruthy();
    expect(screen.queryByLabelText("Invite link, Acme Synthetic LLC")).toBeNull();
    expect(posted(fetch)).toEqual([["/api/invites", { kind: "tenant", person_id: "t1", email: "ap@example.com" }]]);
  });

  it("offers no invite to someone who signs in already while the server sends no email", () => {
    render(card({ emailOn: false }));
    expect(screen.queryByRole("button", { name: "Send a new invite" })).toBeNull();
    expect(screen.getByText(/signs in already, and this server sends no email/)).toBeTruthy();
  });

  it("says a disabled login waits for an admin to bring it back", () => {
    render(card({ portal: "disabled" }));
    expect(screen.getByText("This login is disabled: an admin brings it back from Settings, Logins.")).toBeTruthy();
  });

  it("lists a company tenant's logins and invites another, asked first", async () => {
    const fetch = server({ login_id: "l2", url: "http://x/invite#tok", expires_at: "2026-11-22T00:00:00Z", emailed: false, sent_by: null });
    render(card({
      emailOn: false,
      portal: "invited",
      logins: [
        { login_id: "l1", email: "ap@example.com", portal: "active" },
        { login_id: "l2", email: "fm@example.com", portal: "invited" },
      ],
    }));
    const listed = screen.getByRole("list", { name: "Portal logins" });
    expect(within(listed).getAllByRole("listitem").map((item) => item.textContent)).toEqual([
      "ActiveSigns in as ap@example.com",
      "InvitedSigns in as fm@example.com",
    ]);

    fireEvent.change(screen.getByLabelText("Email for another login"), { target: { value: " fm2@example.com " } });
    fireEvent.click(screen.getByRole("button", { name: "Invite another login" }));
    const asked = screen.getByRole("alertdialog");
    expect(asked.textContent).toContain("Invite fm2@example.com to sign in for Acme Synthetic LLC too?");
    fireEvent.click(within(asked).getByRole("button", { name: "Make the link" }));

    expect(await screen.findByText("Invite link made for fm2@example.com; give it to Acme Synthetic LLC.")).toBeTruthy();
    expect((screen.getByLabelText("Invite link, Acme Synthetic LLC") as HTMLInputElement).value).toBe("http://x/invite#tok");
    expect(posted(fetch)).toEqual([
      ["/api/invites", { kind: "tenant", person_id: "t1", email: "fm2@example.com", another: true }],
    ]);
  });

  it("invites no other login for an owner, nor for a tenant with none yet", () => {
    render(card({ portal: "no login", loginEmail: null }));
    expect(screen.queryByLabelText("Email for another login")).toBeNull();
    cleanup();
    render(card({ kind: "owner" }));
    expect(screen.queryByLabelText("Email for another login")).toBeNull();
  });
});

describe("InviteForm", () => {
  it("says a staff member who signs in already waits for another admin (U-015)", async () => {
    server({ login_id: "l9", url: null, expires_at: null, emailed: false, sent_by: null, sent_to: "b@example.com", waiting_for: "r1" }, 202);
    render(<InviteForm kind="staff" personId="s9" name="Broker Synthetic" portal="active" email="b@example.com" emailOn
      refresh={() => undefined} />);
    expect(screen.getByText(/another admin approves first, then it's emailed to b@example.com, never shown/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Send a new invite" }));

    expect(await screen.findByText(
      "Broker Synthetic signs in already, so another admin approves first, on Settings, Logins. Then it's emailed to b@example.com.",
    )).toBeTruthy();
    expect(screen.queryByLabelText("Invite link, Broker Synthetic")).toBeNull();
  });
});
