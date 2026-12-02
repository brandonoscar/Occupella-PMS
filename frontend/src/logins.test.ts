import { describe, expect, it } from "vitest";
import { inviteSaid } from "./logins";

describe("inviteSaid", () => {
  it("shows a first invite's link, emailed or not", () => {
    expect(inviteSaid({ url: "http://x/invite#t", emailed: true }, "a@example.com", "Ana Synthetic"))
      .toBe("Invite emailed to a@example.com. The link is below too, shown once.");
    expect(inviteSaid({ url: "http://x/invite#t", emailed: false }, "a@example.com", "Ana Synthetic"))
      .toBe("Invite link made for a@example.com; give it to Ana Synthetic.");
  });

  it("says where an invite to a login in use went, never its link (U-014)", () => {
    expect(inviteSaid({ url: null, emailed: true, sent_to: "a@example.com" }, "A@example.com", "Ana Synthetic"))
      .toBe("Invite emailed to a@example.com. Ana Synthetic signs in already, so its link isn't shown.");
    expect(inviteSaid({ url: null, emailed: false, sent_to: "a@example.com" }, "a@example.com", "Ana Synthetic"))
      .toBe("The invite to a@example.com couldn't be sent, and Ana Synthetic signs in already, so its link isn't shown. Try again.");
  });

  it("says a staff member's waits for another admin (U-015)", () => {
    expect(inviteSaid({ url: null, emailed: false, sent_to: "b@example.com", waiting_for: "r1" }, "b@example.com", "Ben Synthetic"))
      .toBe("Ben Synthetic signs in already, so another admin approves first, on Settings, Logins. Then it's emailed to b@example.com.");
  });
});
