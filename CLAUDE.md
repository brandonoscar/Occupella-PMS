# CLAUDE.md

Free trust-accounting PMS for property management companies (PMCs), and since 2026-11-05 the
core of the hosted product: Occupella is built from a copy of this repo inside AgenticHelixis
(`pms/`, by git subtree; AgenticHelixis `docs/decisions/ADR-one-product.md`), while this repo
stays the free self-hosted PMS. The package keeps its name and layout so a commit applies to
both. Phase 0 built the ledger schema and its tests; the app (exports, portals, leasing) grew on
top of it. Background: AgenticHelixis `docs/decisions/ADR-free-pms-placement.md` and
`docs/research/free-pms-gaps.md`. CI: `docs/CI.md`. The law each feature follows, the floor
every state shares and the strictest state found: `docs/law.md` (founder, 2026-10-15).

## Hard rules

1. Nothing is copied from AgenticHelixis's connector code (`src/helixis/buildium`, `rentvine`,
   `rentmanager`, `propertyware`, `doorloop`, `pms`), and no vendor data ever enters this repo
   (rule 29).
2. Synthetic data only, everywhere: fixtures, logs and CI artifacts. No real PMC, owner, tenant
   or bank data, and no real names, addresses, bank numbers or tax IDs.
   `tools/check_synthetic_data.py` lists the never-issued forms to use instead.
3. The repo is public under Apache-2.0 (`LICENSE`). Every dependency's license must be on the
   allowlist in `ci/licenses.toml`; never a non-commercial or source-available one.
4. No hosted database, Supabase project, Render service or deploy from this repo. CI uses a
   throwaway Postgres. Hosted companies run from the private AgenticHelixis repo's copy of this
   one (`pms/`), under that repo's rules (the founder, 2026-11-05; `docs/adr/0011-ai-link.md`).
5. No secrets exist in Phase 0. Never put a credential on a command line or print one. No secret
   in any workflow a PR can trigger, and never `pull_request_target`.
6. Say what you measured and what you didn't. Write NOT VERIFIED when that's the truth.

Carried over from Occupella: the AI never moves money. The API key Occupella will hold must not
be able to move money in this system either: its role, `trust_ai_agent`, can't (see below).

In scope since 2026-10-11 (founder, `docs/adr/0002-portals-and-exports.md`): exports, the owner
portal, the tenant portal and leasing basics, with the API and logins they need. Since
2026-10-12 (`docs/adr/0003-staff-back-office.md`): the staff back office for the accounting,
bank statement import, a switching tool, staff roles, move-out and documents. Since
2026-10-13 (`docs/adr/0004-email.md`): one email, to a rental owner when a bill waits for
their approval; since 2026-10-17 (`docs/adr/0007-email.md`) invites, password resets, what
staff write to tenants, owners and vendors, and the emails the PMS writes by itself once a company
turns them on. Since 2026-10-20 (`docs/adr/0008-esign-in-house.md`): leases signed on the
PMS's own page instead of an outside e-sign partner. Since 2026-10-15
(`docs/adr/0005-property-management-pages.md`): pages built
around properties, units, leases, tenants, owners and vendors, with paged lists, edits (never
deletes: archive) and contact details the AI never reads. Since 2026-10-16
(`docs/adr/0006-buildium-punch-list.md`): the founder's punch list, built in its order (property
groups first; rent, recurring charges, late fees and recurring bills to post by themselves each
night; fees still move only when staff ask, unless a company turns on taking its monthly
management fees by itself, the founder's amendment of 2026-10-18). Since 2026-10-22 (founder,
split between two sessions): an email to an owner whose property account falls below its reserve
(q054; owners pay online since 2026-11-02, under ADR 0009), emails to a company's admins when its nightly run
fails or emails keep failing, with a written support process (q149, `docs/support.md`), two-step
sign-in for owners and tenants, and state rules as warnings where staff set terms (q142; no
attorney has reviewed them); and a deposit's return deadline and statement (q040, q039), filling
a company's own lease, deposit interest (q041) and HUD forms (q143); the strictest deposit rules
found are in `docs/law.md`. Since 2026-10-23 (`docs/adr/0009-buildium-parity.md`, the founder's
rule: what Buildium has, we have): rent, owners' money and application fees paid online through
a payments provider (each company's own keys, or the hosted version's Stripe Connect), autopay,
owners and vendors paid by ACH file and printed check, state and city rules from a property's
address, balance notices, announcements, staff to-dos, texts, listing syndication and homeowner
associations, built in three lanes with their own migration numbers (the ADR). Since 2026-10-31
(`docs/adr/0011-ai-link.md`): the link the AI plugs into, through this API alone: API keys that
run as `trust_ai_agent`, drafts that staff approve before the PMS acts, events and an MCP server,
for any AI. Enable AI is not built (the founder, 2026-11-05): Occupella's AI comes with the
hosted product. The AI itself (prompts, models, connectors, billing, chat) is not open source and
never ships here.
Since 2026-11-03 (`docs/adr/0012-portals-two.md`): the portals' second version, in sections, with
an owner's units, tenants and repairs, messages, notices to move out, announcements and a tenant's
own documents. Still out of scope: 1099 filing, a mailing service, selling renters insurance, reporting rent to credit
bureaus, and the AI moving money. If one of these looks needed, stop and ask the founder.

## The standing rule: tests come with the code

1. Every PR that adds or changes code adds the tests that cover it. No "tests later".
2. New money-moving or ledger logic gets a new invariant or property test
   (`tests/properties/`), not just an example test.
3. A new migration is covered by db.yml (squawk, apply from empty, down/up, drift, and an
   upgrade of a database that already holds money).
4. A new report or statement gets a golden case (`tests/golden/cases/<function>/`).
5. A new API endpoint gets API tests for the success path, auth failure and bad input, and a
   feature in `ci/features.toml` claims it with a browser test that calls it. Portal code
   (`frontend/src`) gets a vitest test next to it or a browser test in `frontend/e2e/`.
6. A new feature area that no workflow covers gets a workflow added or extended in the same PR.
7. Never weaken a check, lower a threshold or skip a test to get green. If something can't pass
   yet, open an issue and link it: in `ci/registry.toml` (`pending`), or as a strict xfail whose
   reason is the issue URL. Skips fail the run.
8. A test that depends on threads, lock waits or timeouts gets `@pytest.mark.timing`; nightly CI
   runs those 50 times. A flaky test is fixed, never retried until green.

CI enforces most of this (`docs/CI.md`): diff coverage on changed lines, `tools/check_pr_rules.py`
for tests-with-code, `tools/check_thresholds.py` for floors, `tools/check_registry.py` for every
required invariant, report and self-host step, and `tools/check_features.py` for every feature:
each API operation belongs to one, and e2e fails a feature whose browser tests stop calling it.

## Conventions

- Python 3.11, Postgres 16, plain SQL and functions. `pgcrypto` is the only extension the schema
  may use; nothing a Supabase project couldn't run. (plpgsql_check is loaded only in CI's
  coverage database, never by a migration.)
- App code is the `pms` package in `src/pms/` (Occupella keeps `src/helixis`); pytest and mypy
  find it, and a shell needs `PYTHONPATH=src`. It reads the ledger and never moves money
  except through the `trust_*` write paths.
- Exports: `src/pms/exports.py` turns any `trust_report_*` (named through the catalog, run
  under the caller's role) into CSV, Excel or PDF, and a PMC's ledger into a zip of CSV.
  Text a spreadsheet would run as a formula is never a formula, and a cell a file can't hold is
  cut, ending in "…" (a PDF's at 48 lines, an Excel cell's at 32,767 characters; the CSV keeps
  it whole); the audit report reads a file's bytes as their size (migration 20261105000900). A download, Reports on screen
  and the general ledger page read in plain words from one word list (`src/pms/wording.py`,
  founder 2026-10-26): "Owner: ..." for `owner_property: ...`, "Company" for "PMC", days as
  MM/DD/YYYY, columns as headings. The report functions, their golden cases, what the portals
  parse (`deps.Rows`) and the audit log's rows keep the ledger's own words. Every PDF prints in
  IBM Plex Sans, embedded (`src/pms/pdf_fonts.py`): names as people wrote them (Nguyễn, O’Brien,
  Дмитрий); a letter it lacks (Arabic, Chinese...) reads "?".
- The API (`src/pms/api`, `python -m pms.api`, FastAPI; its settings from the environment, or
  from the one an app it is mounted in hands it, `Settings.from_env`) runs every request in one
  transaction as `trust_app` (the planner's JIT off: it cost more than it saved), on a pooled
  connection checked as the request takes it, so one a database restart dropped is replaced
  (H-005), committed before the answer is sent; a staff member's request names them to the audit log. Behind a proxy it trusts
  (`PMS_TRUSTED_PROXIES`, as `compose.selfhost.yaml` sets it) a visitor's address is the one the
  proxy names, as a signature's evidence keeps it (trusting "*", the last X-Forwarded-For
  address, the one the proxy wrote: `app.NearestProxy`). It refuses to start at `.env.example`'s
  `PMS_PUBLIC_URL` or one that isn't an http(s) address (`pms.deployment`): it may carry a plain
  path where an app mounts the PMS (Occupella's hosted app at `/books`), never a query or a
  fragment, and every link the server writes starts with it. Mounted, every rule that reads a
  request's path reads it within the PMS (`deps.app_path`: the custom roles' areas, the API's
  no-store; `tests/api/test_under_a_path.py`). It logs each origin a
  change was refused from once. How fast it answers ten staff
  at once on a 1,000-unit company is timed nightly (`tools/speed.py`, `[speed]` ceilings). Every endpoint gets tests in `tests/api/` for success, a caller who isn't
  allowed and bad input. A report's PMC always comes from the session (every report takes
  `p_pmc_id` first; a test pins it). Changes must be JSON from the app's own origin (a browser's
  Sec-Fetch-Site of another site refuses one whatever its Origin), the session cookie is HttpOnly
  and SameSite=Strict, and every answer forbids being framed or opened by another site (COOP)
  or loaded into one's page (CORP), the camera and the like, and over https anything but https (HSTS). A refusal from the database
  reaches people in words, without internal ids (`deps.refusal`: an account short of money, a
  draw over what is available, the last admin), and a request that finds every database connection
  busy for 30 s is told so (503, `deps.BUSY`), never a server error, as is a full disk
  (`deps.DISK_FULL`, logged). An address that failed 20
  sign-ins in 15 minutes is refused (429, Retry-After) whatever email it tries, and an address asks
  for at most 10 password resets an hour (`src/pms/api/throttle.py`, counted per process; an IPv6
  address counts as its whole /64, and a request from a proxy not in `PMS_TRUSTED_PROXIES` is
  logged once per proxy and shown to admins on the Dashboard while heard from in the last hour,
  `throttle.ProxiesSeen`, in the process's memory; U-032, H-067). No
  request sends more than 10 MB (`app.MAX_BODY`, 413, counted as it streams too): a 5 MB file as
  base64 fits. A comma in an amount from a file only separates thousands (`statements.read_amount`:
  "1234,56" is refused, never 123,456.00; a bank CSV whose amounts are all positive reads each
  line's way from its Type column, Debit or Credit), a file's dates read in the order the file
  proves (13/01/2026 is day first) else the company's (`days.date_order`, Company setup, migration
  20261105001200: month first until it picks day first; a file mixing both is refused), and a switching file's lines are matched to what came
  over already one to one (two alike in one file are two; the file again adds nothing).
- Logins (`src/pms/accounts.py`, migration 0028): staff invite a staff member, owner or tenant
  by email; the link carries a token kept only as its SHA-256, in the URL fragment. A session
  lasts 12 hours, and ends sooner when left alone for an hour (`accounts.IDLE_MINUTES`;
  `trust_session_activity`, migration 20261105000200: its last use, moved at most every five
  minutes, updated in place and never audited, like `trust_login_secrets`). Accepting
  sets an argon2id password (and for staff an authenticator, TOTP); a new invite resets a
  password. Staff invite from the person's own page (staff from the staff page) and disable a
  login from Settings, Logins: its sessions end. An admin brings one back there (Enable, saying
  why: `trust_login_enablings`, migration 20261116000500, U-010): its sessions stay ended, an
  invite made before never opens and its old password signs in no more (`trust_login_in_use`:
  a password accepted since, or a host's link), so it takes a new invite. An invite to a login
  in use is only emailed or handed to the host, never returned (`InviteLink.url` none,
  `sent_to`; with no email, refused in words; U-014), and accepting one emails its person
  `password_changed`. Inviting again a staff member who signs in takes a second admin: the
  first asks (`trust_staff_invite_requests`, 202), another approves once within seven days on
  Logins or from the Dashboard's note (`trust_staff_invite_approvals`,
  `src/pms/api/staff_invites.py`), and the invite, made then, names the approval
  (`trust_invites.approval_id`, the database's check; the command line names nobody; U-015). A
  tenant that is a company signs in with several logins, each its own email and invite
  (`another`, from the tenant's Portal card), each seeing its leases; owners and staff keep one.
  The AI role reads none of these. `trust_login_secrets` is never audited.
  Since migration 20261106000200 (the founder's scope of 2026-10-22) an owner or a tenant turns
  two-step sign-in on from their Profile (`src/pms/api/two_step.py`, `pages/TwoStepCard.tsx`): an
  authenticator of their own, on once its first code proves it, which ends their other sessions;
  then signing in asks for its code and turning it off takes one (a wrong code counts as a failed
  sign-in). A reset they ask for keeps it (`trust_invites.asked_for`) and takes its code before
  the password changes; any other invite, staff's or the operator's, turns it off. Opt-in; no
  backup codes.
  Since migration 20261107000200 (`docs/adr/0013-sign-in-through-a-host.md`, the founder,
  11/07) an app that mounts the PMS may sign people in for it: it hands `Settings.verifier`
  (`src/pms/external.py`: a `Person`, the host's id of them, a checked email, the companies they
  are staff of and admin of, and whether a staff member passed its second step), and its
  frontend sends its token to `POST /api/external-sign-in` (404 with no verifier; a token it
  doesn't know is a wrong password, counted toward the same limit; a verifier that fails is a
  503 naming only its failure's kind). The PMS still checks the company is one the host says
  they are staff of today, after its second step, the login not disabled and the company
  active; an owner or a tenant joins only through their invite, at its own email, which it uses
  up, with the phone and texts answer the host's sign-up page asked (`phone`, `texts_ok`; a bad
  phone a 422 leaving the invite unused), kept as accepting an invite keeps them (U-171). A person is linked to one login per company (`trust_external_identities`, append-only,
  audited; the AI role never reads it), which has no password. Staff join on their first
  sign-in as the staff login with their email or a new staff member; an admin's first sign-in
  opens the company's books (the host's id, the starting chart and kinds of fee); and each
  staff sign-in gives or takes the admin role as the host says (`trust_staff_roles.host_issuer`,
  the admin role alone, of staff it signs in), never the company's last admin. Every page and
  email asking whether a login signs in counts a host's link as a password
  (`tests/test_external_identities.py` reads every query). `PMS_PASSWORD_SIGN_IN=off` (on unless
  set; any other word refuses to start) turns off password sign-in, resets, accepting an invite
  by password, staff authenticators, owners' and tenants' own two-step sign-in and staff
  invites (403), and the sign-in page says to sign in through the app instead; `PMS_INVITE_URL`
  (an http(s) address with no query or fragment) is where owners' and tenants' invite links go.
  The app may send owners' and tenants' invites itself (`Settings.inviter`, `external.Inviter`):
  each is handed to it once the invite's transaction commits (the route commits first), never
  written to the outbox, and the answer says who sent it (`sent_by`: "host", "pms" or none;
  `/api/me`'s `invites_on`); one it fails to take stands, its link shown to staff to give, and
  is logged by the failure's kind alone, never the token. Staff invites are never the app's.
  Since migration 20261104000700 (the founder's review of 11/03, item 14) an owner or a tenant
  setting their password gives a phone, kept as E.164 (`src/pms/phones.py`) and as their contact
  phone, and says whether the company may text them, unchecked unless they check it
  (`trust_text_consents`: append-only, the exact words shown and when, of the login's own
  person; a new password records a new answer, the latest holding). Staff are asked neither. It
  records consent for A2P 10DLC and sends no text; the AI role never reads it. The first staff member, their first admin
  role and their invite come from `python -m pms.admin` (`setup` also gives the company its
  starting expense accounts and kinds of fee, `pms.api.setup.STARTING_CHART` and
  `STARTING_CHARGE_TYPES`; `starting-chart` adds what a company made before lacks). A self-hosted install's app logs in as
  `pms_app` (`python -m pms.app_login`, run after the migrations), which holds nothing of its own
  and may only act as trust_app, never as the database's owner. A demo PMC to show the PMS with
  comes from `python -m pms.demo` (`src/pms/demo.py`): synthetic, built through the API's own
  route functions as its staff, with last month's reconciliation waiting for approval and
  something on every other page, the founder's seed among it (six properties, one of 48 units,
  two groups, applicants, offers, bills, work orders and files at every step; ADR 0006).
  `demo.books` is its books alone, for the feature tests. `docker compose -f compose.demo.yaml up`
  runs it in Docker at http://localhost:8100 with the test partners (`--if-empty`: once per volume).
  Payments and a real screening partner are still out
  (`docs/adr/0002-portals-and-exports.md`).
- Email (`src/pms/email.py`, migration 0042, `docs/adr/0004-email.md`): entering a bill over
  the owner's approval limit writes, in the same transaction, an email to the owner's active
  portal login (`trust_emails`, once per bill) naming the bill and linking to the portal; it
  decides nothing and carries no token. After the request commits, the app hands what waits to
  the server's `PMS_EMAIL_SENDER` ("fake" keeps it in the outbox and sends it nowhere, for
  development and CI; "smtp" with `PMS_SMTP_*` and `PMS_EMAIL_FROM` from the environment, over
  STARTTLS; none by default) and records each attempt (`trust_email_deliveries`, delivered at
  most once, given up after five failures), one delivery at a time in a process (a write while
  one runs makes it run once more; autopay's submissions the same, `outbox.OneAtATime`), so a
  hung mail server holds one pooled connection, never the pool. `python -m pms.email deliver` delivers what waits.
  Staff see each bill's email, and whether it went, on the bill's page (`/bills/<id>`). Since
  migration 0152 (`docs/adr/0010-design-pass.md`) a Short bill's page also asks its owner for the
  money (`bill_funds_needed`: to their contact email, else their login's, once a day per bill,
  after staff see who gets it and how much). Emails are not audited, and the AI never reads them. Since migration 0076 (`docs/adr/0007-email.md`)
  the outbox also carries portal invites (emailed when the server sends email; the page still
  shows the link once), password resets an owner or a tenant asks for at sign-in (`/forgot-password`,
  `POST /api/password-reset`: the same answer whether or not the email has a login, three an hour
  at most; staff reset through an admin's invite, keeping their authenticator) and what staff
  write (`src/pms/api/emails.py`): a tenant's, owner's or vendor's Email tab
  (`components/EmailsCard.tsx`) writes to them and lists every email the PMS wrote them with
  whether it went, and a property's Email tenants writes to the tenants living there today staff
  tick, each named with their email first, and who has none (ADR 0010; `GET
  /api/emails/property/<id>`); a past-due lease's rent reminder goes from Needs attention, once a
  day (`/api/emails/rent-reminders/<lease>`). An
  email goes to the person's contact email, else their login's, its Reply-To the company's own
  email when Company setup has one (`trust_company_profiles.reply_to`, migration 0096; q086). An invite's or a reset's link is
  never written to the outbox: it waits in the writing process's memory until sent, ten minutes at
  most, then the email is given up on once. Writing email is the custom roles' area 'email'.
  Each email goes as its text and as HTML made from it when sent (`src/pms/email_html.py`, one
  Jinja2 template, `src/pms/templates/email.html`, in the portal's tokens): the text escaped, its
  web addresses links, its figures a table, one button for the kinds that ask one thing, and the
  company's name and mailing address; the outbox keeps the text alone. `pytest -m mailpit`
  (ci.yml's email job; left out of the default run) sends each kind to Mailpit over STARTTLS and
  checks what arrived, and Mailpit's HTML check against `ci/thresholds.toml [email]`.
  Since migration 0077 the PMS also writes emails by itself (`src/pms/notices.py`), each one a
  company turns on in Company setup (`trust_email_settings`: append-only, the latest row holding,
  naming who changed it; `/api/emails/settings`, area 'email'), and only while the server sends
  email (`outbox.SENDING`; the nightly run's `sending`): a rent reminder to each tenant of a lease
  in effect on its next due day (the first unless it picked another), from 1 to 15 days before it; a late notice to each tenant when the
  run charges a late fee; last month's statement in brief to each owner with a property account,
  from a day of the month (1 to 28); a vendor's work order when assigned or scheduled; the
  adverse action notice to each applicant when a decision rests on a screening (the PDF's text,
  shown on the applicant's page); and, since migration 0111 (q029), a payment's receipt to each
  tenant on its lease (`payment_receipt`, once per tenant and payment), since ADR 0010 phase 1c
  for every payment, staff's, a payment file's, online and autopay, with no switch. Each
  names what it is about and is written once (a unique index per kind); a lease under a payment
  hold gets no reminder or late notice. The nightly run and an admin's Run rent now write the
  first three, after the run, in its transaction. A receipt carries the receipt's PDF and an owner's
  statement the whole month's statement as a PDF (`src/pms/attachments.py`, q045, q055), made when
  the email is handed to the sender from what the database holds then (the outbox keeps no file);
  one whose file can't be made is a failed delivery saying why.
  Since migration 0150 (the founder, 2026-10-22) they also look at each owner's property account
  for a company that turned on its low balance alerts (`reserve_alerts`): one that fell below the
  reserve of the agreement in force since the last look is a drop (`trust_reserve_events`: drops
  and returns, one after the other, append-only; the AI role reads them), and its owner is emailed
  once per drop (`reserve_low`, q054). And each of a company's admins with an active login is
  emailed what failed (`email.write_admin_alert`, `trust_admin_alerts`, once per admin, kind and
  day; the AI role never reads them; q149): its nightly run (`nightly.run_all`, after logging it)
  or an email given up on after its fifth failed attempt (`email.deliver_pending`; an alert's own
  email aside), or no good backup in 26 hours (`backup_failing`, by the nightly run; H-031:
  `scripts/backup-daily.sh` records each run for every company in `trust_backup_runs` over psql
  as the owner it dumps with, migration 20261116000510, `src/pms/backups.py`; a server that
  records none says nothing; the Dashboard's For admins says so too). No setting turns those
  off; nothing is written while the server sends no email.
  Who looks, where the logs are and how to restore: `docs/support.md`.
- The portal (`frontend/`): React 19, Vite and Tailwind v4, following Occupella's `DESIGN.md`
  and looking like Occupella's app (founder, 2026-10-14): its light theme, a full-height
  light-blue left sidebar with the wordmark, the sections (lucide icons) and Sign out, a white
  bar above the page with the avatar, and on white each page's Fraunces title, its parts under
  small uppercase labels and its tables as Occupella's Operations table (`components/Shell.tsx`).
  Its build is served by the API (`PMS_STATIC_DIR`) under a strict Content-Security-Policy
  (nothing inline but React Aria's two style elements, under a fresh nonce on each page), at the
  root, or built for the path an app mounts it at (`vite build --base /books/`): every URL the
  browser gets (a link's href, an image's src, fetch, navigate, leave) goes through `withBase()`
  where it is used, the pages naming root paths and reading `usePath()` without it
  (`src/base.ts`; `src/base.test.ts` scans every such place).
  Colours, sizes and fonts come only from the tokens in `frontend/src/styles/globals.css`,
  Occupella's values (`designTokens.test.ts` pins them and fails on a raw colour or a size off
  the scale). A state (paid up, bounced, approved) is a badge (`components/Badge.tsx`), a page
  with nothing to list says so with `EmptyState`, an error comes with its icon (`Notice`), and
  mono type is only for links, keys and hashes (the same test checks it). Money stays text from
  the database to the screen, never a float. On screen a day reads MM/DD/YYYY (`usDate` in
  `money.ts`; inputs, links and the API keep YYYY-MM-DD, and a report reads as
  `src/pms/wording.py` writes it) and money in accounting form, a negative in parentheses; a lease's term reads
  `11/01/2025 – Month to month`. Money leaving trust (a draw, a bill paid, the company's fees
  taken out, a deposit returned) waits for staff to confirm a question naming the amount
  (`components/Confirm.tsx`), and a row's risky actions (It bounced, Archive...) sit in its ⋯ menu
  (`components/RowMenu.tsx`), each confirmed. Copy reads like Stripe's or Linear's: short,
  sentence case, a button's label saying what it does; a line under it (`Button`'s `says`) only
  where it stops a mistake (money leaving trust or moving between people, someone emailed or shown
  something, a step that can't be taken back), each listed with why in `src/buttonRules.test.ts`
  (the founder's review of 11/03). A home reads as tenants, owners, vendors and applicants see it
  through `trust_unit_shown` (migration 20261104000500, `src/pms/homes.py`): "Cedar House", not
  "Cedar House, House", when its unit's name is generic or it is the property's only unit; staff's
  pages keep every unit's name. An action that can't be taken back asks first (`AskFirst`), and a
  page shows who an email goes to before it goes (ADR 0010, phase 4). What a save did shows as a toast
  (`components/Said.tsx`, which keeps an off-screen status line; `components/Toaster.tsx`), a
  refused change's reason too (`api.post`), and a form's submit button is busy while its save runs
  (`components/Form.tsx`). Side panels, confirm questions and ⋯ menus are React Aria's
  (`react-aria-components`): focus stays inside an open dialog, the page behind is hidden from
  screen readers until it closes, focus goes back to what opened it, and a menu takes the arrow
  keys; the search's results take them too. Every page the browser tests reach, and every page
  of a demo of its own, is checked against WCAG 2.2 A and AA with axe-core (`e2e/a11y.ts`); a
  status colour that fails contrast on its tint (caution) sits on white. A list page has no search box of its own: its top left picks All
  properties, a property group or one property (`components/ListBar.tsx`), kept in the URL
  (`?group=`, `?property=`) and the browser so it carries from page to page (`scope.ts`); the API
  narrows a list to it with `src/pms/api/scope.py`. Staff make groups at `/settings/groups`
  (`src/pms/api/groups.py`). Staff's menu (`pages/staffNav.ts`, ADR 0005)
  groups their pages as Buildium does. They open on the Dashboard at `/`: until the company is ready to go live, Getting started (`src/pms/api/go_live.py`, `GET /api/go-live`: each step worked out from its own records; `pages/GoLiveCard.tsx`), then the company's figures
  (`src/pms/api/dashboard.py`, each counted by its report, each beside the same day a month
  before; ADR 0010) and what needs attention (`src/pms/api/today.py`: read only, each part the work
  page's own answer; one list, the longest overdue first, each row with its action; first of all,
  rent not posting: no rent run in two days while the company has leases). Rentals
  (`src/pms/api/rentals.py`): properties a page at a time at `/properties`, each at
  `/properties/<id>` (its owners' money, its units and their leases), a unit at `/units/<id>`
  (its details, `src/pms/api/unit_details.py`, and every lease it had), the rent roll at
  `/rent-roll` (every lease a page at a time, current,
  to come, ended or owing, with days left, rent, market rent, deposits and balance; Receive payment, and an
  admin's Run rent now) and a lease at `/leases/<id>` (ADR 0006: its balance due on top, Receive payment, Enter
  charge and the ⋯ menu's rent work in side panels, `src/pms/api/rent.py`; tabs Summary, Ledger
  with the running balance of `trust_report_tenant_ledger`'s lines over the days picked, each line
  opening its charge or payment, as CSV too (ADR 0010), Tenants with their portal logins, Files
  and Notes; Renew lease in a side panel, `pages/RenewLeaseForm.tsx`); staff rename a
  property or unit there and archive it. Tenants at `/tenants` and owners at `/owners`
  (`src/pms/api/directory.py`), each on a page of their own: a tenant's lease with its rent, due
  day, term, deposit, autopay and balance, Receive payment and Renew lease (ADR 0010), and the
  money held for them; an owner's top (how to reach them, how they are paid, their tax ID's last
  four, balance, next draw) and tabs (ADR 0006): Summary (contact, portal login, the agreements'
  terms), Properties, Financials (their statement and Record contribution), Statements and Files.
  The Owners list shows each owner once with what they hold, keep back and may pay out, and opens
  Pay owners and Add owner. Staff keep a tenant's, owner's or vendor's contact details there, rename a tenant or owner
  and archive one. A search in the bar finds a property, unit, tenant, owner or vendor (by name, or by the email, phone or
  street on file), a bill, a work order, an applicant, a lead or a file (`/api/search`).
  Lists come a page at a time (`Paged`: 50 by default, at most 200; the rent roll and Tenants pick
  the page first and work out each row for it alone); move-outs at `/move-out` (`src/pms/api/moveout.py`). Leasing:
  Listings at `/rental-listings` (`GET /api/leasing/vacancies`: each unit coming free within 90
  days or with an open link, its rent and available day, days listed and photos; List opens its
  link if it has none and puts it on the public page, Unlist takes it off, Photos keeps the unit's
  listing photos), Leads at `/leads` (migration 0088, `src/pms/api/leads.py`: Open, Closed, All;
  Add lead; each at `/leads/<id>` with its showings, Schedule showing and Close lead), Applicants at
  `/applicants` (Open, Rejected,
  Withdrawn, All) with each application's page at `/applicants/<id>` (screen, approve or reject,
  record a withdrawal, Create draft lease), Draft leases at `/draft-leases` (Waiting for
  signatures, Leases made, Void, All; New draft lease in a side panel) with each at
  `/draft-leases/<id>` (Send, Resend, Activate lease, Void; each signer's progress and the signing certificate), the leases ending in the next 90 days with
  their renewal status at `/renewals` (`src/pms/api/renewals.py`, the expirations report's rows;
  a lease's renewal plan with the written notice its state asks before a new rent,
  `src/pms/rent_notice.py`, the rules `docs/law.md` records). Accounting:
  the trust bank accounts at `/banking` (Add bank account), each at `/bank-accounts/<id>` in tabs:
  its register (each move opening its lease, bill, owner or tenant; CSV) and balance breakdown
  (`src/pms/api/banking.py`), its deposits, its month-end
  (`src/pms/api/reconcile.py`) and its statements, bills at `/bills` (Unpaid, Paid,
  Recurring and Void tabs, a page at a time by group, vendor and due day, each Entered, Waiting
  for owner, Ready to pay, Short, Partly paid, Paid or Void; Record bill, maybe split across
  expense accounts or shared across properties, with the owner's markup and its invoice, warning
  of the vendor's bill with nearly the same reference, opens a side panel), a bill at
  `/bills/<id>` (its hold, lines, files, emails, payments and history; Record payment, Ask the
  owner when Short, Void in its ⋯ menu), Pay bills at `/pay-bills` (several at once, all or none,
  each property's cash shown, by check with numbers or ACH), the general ledger on
  screen at `/general-ledger` (`src/pms/api/general_ledger.py`: trust_report_general_ledger's
  rows by account, a page of accounts at a time; cash basis) with its Journal entry button to
  `/journal` (`src/pms/api/journal.py`), Pay owners at `/owner-draws` (several owners at once, all
  or none, each by ACH or check, its owner's way unless staff pick one; the draws prepared on the
  draw day at the top; maybe with their ACH file and checks), management fees at `/management-fees` (each
  agreement's fee for a period, worked out and rolled back, then Collect fees), budgets at
  `/budgets` (`src/pms/api/budgets.py`: a property's year in one grid, saved at once, or beside
  what happened). The company's fees leave trust from Banking (an
  operating account's ⋯ menu), a lease's leasing fee from the lease's ⋯ menu.
  Maintenance: work orders a page at a time at `/work-orders` (ADR 0006: numbered, narrowed by
  status and vendor), each at `/work-orders/<id>` (`src/pms/api/work_orders.py`: its details,
  tenants to call, photos, timeline, bills and request; Next step, Edit details and Create bill
  in side panels; staff open one there too, its status the work orders report's word), tenants'
  requests below them, vendors a page at a time at `/vendors` (ADR 0006: trade, phone, email, W-9,
  insurance; Add vendor in a side panel), each at `/vendors/<id>` in tabs: Summary (trade, 1099,
  how paid, contact), Insurance (policies, Add policy), Bills, Work orders and Files
  (`src/pms/api/vendors.py`). Files at `/files` (`src/pms/api/documents.py`: every file a page
  at a time, newest first, by category and property group; Upload in a side panel), and a
  property's, unit's, tenant's, lease's, owner's or vendor's page has a Files card of its own
  documents (`pages/FilesCard.tsx`); every report at
  `/reports` in groups, each at `/reports/<name>` (ADR 0006: its filters, its rows on screen from
  `format=json`, narrowed to a property group or property when its lines have one, or to one
  owner's properties (`?owner=`), by `src/pms/api/reports.py`, the general ledger and trial
  balance by each account's property, migration 0101; and Export), and Settings at `/settings`: staff roles and signers at `/settings/staff`
  (`src/pms/api/staff.py`; an admin invites a staff member from their row), logins at
  `/settings/logins` (by status; Disable, or an admin's Enable, in a row's menu; staff invites
  waiting for a second admin), the company at
  `/settings/setup` (`src/pms/api/company.py`: its name, address, logo and the fees new
  properties start with), the chart of accounts at `/settings/accounts` (below). The books'
  setup (`src/pms/api/setup.py`: plain inserts and the database's own write paths, nothing that
  moves money) opens in side panels where each thing is used (`pages/SetupPanels.tsx`, ADR
  0006): a property from Properties; a unit, another owner, management terms and late and NSF
  fee terms on the property's page (`GET /api/properties/<id>` gives the terms in force); a
  lease already in place on a unit's page; terms on the owner's page too. An owner or tenant is
  invited from their own page (`pages/PortalCard.tsx`). Bringing a PMC over from another system at `/settings/import`
  (`src/pms/api/switching.py`; an import that adds rows, and opening balances, end by analyzing the tables a switch
  fills, `trust_analyze_after_import`, migration 20261103000200, so the next page isn't planned blind), and the whole ledger at `/settings/data-export`, with, for an admin, everything
  (`/api/records.zip`, `exports.write_records_zip`, q132: each record table as CSV, its
  documents, leases and signatures as files, and the ledger, its rows a few at a time in their
  key's order into a temporary file the answer is sent from, never whole in memory; never logins' secrets, sessions or a token's
  hash, in a table or the audit log), and QuickBooks at `/settings/quickbooks`
  (`src/pms/quickbooks.py`, `src/pms/api/quickbooks.py`, migration 0102, q117: each ledger
  account's name in QuickBooks, the PMS's until staff give it the company's own (two never
  alike: the oldest keeps it, each after it adds its tenant's property, then a number),
  `trust_quickbooks_accounts`, append-only, the latest holding; the trust ledger's transfers over
  days as general journal entries for QuickBooks Desktop (IIF) and Online (CSV), each debiting
  the account the money left and crediting the one it went to; read only). A lease's inspections are on its move-out row
  (`src/pms/api/inspections.py`).
  npm packages are pinned exactly and their
  licenses checked like Python's. An owner's bills (Your bills, saying how many wait for their approval) are a table: vendor, bill #, property, amount, due day, status (Waiting for you, Approved, Paid, Short on funds, Declined; `owner_status`, paid meaning paid in full) and what they can do. An owner's pages (`src/pms/api/owner.py`) show the session's
  owner only: no request names an owner, a property or a PMC, and a bill named in a path is
  answered only if it is theirs (they approve or decline those over their limit). A tenant's pages
  (`src/pms/api/tenant.py`) show the session's tenant only: a lease named in a path is answered
  only if they are on it, and reads as not found otherwise. They show the next charge (the rent
  in force on its due day, a rent change to come included, and the monthly fees and credits, as
  the rent run will charge them), what each lease charges every month and what is charged already
  but due later, say at the top when the rent goes up or down, the
  security deposit held for the lease and the lease to read (each only when there is one), and once a deposit was returned at
  move-out, their statement letter (migration 0120) to download; and a lease's files (q120):
  the lease as signed, its signing certificate when signed on the PMS's page, and the lease
  documents staff keep on its Files tab (move-out photos stay with staff). Both portals open a line
  of the statement or ledger in a side panel saying where it came from (`src/pms/api/ledger_sources.py`,
  `components/SourcePanel.tsx`): a tenant's payment and its receipt, a bill and its receipts, how
  a management fee was worked out, a payout's check number or its bank account's last four. The
  tenant's ledger starts at its opening balance and ends at its totals; a payment reads as a rent
  payment and how it came ("Check 2101"), with its receipt, and what it held as prepaid rent is a
  line of its own that changes no balance (it counts as paid on its "Prepaid rent used" line). Both
  portals show the manager's name, mailing address and logo (`/api/company/card`). The portal takes no payments.
- Property addresses (migration 0109, `src/pms/api/addresses.py`, `src/pms/geocoding.py`): a
  property's street address, whole (street, maybe a building or unit, city, a state's USPS code,
  ZIP code), in `trust_property_addresses` (append-only, the latest holding,
  `trust_property_address`; saving the same again writes nothing), kept from the property's
  Address card (`pages/AddressCard.tsx`, area setup). Find on map
  (`POST /api/properties/<id>/locate`) asks the server's `PMS_GEOCODER` ("census", the Census
  Bureau's geocoder called directly over HTTPS since its Python wrapper is GPL; "fake" for
  development and CI, calling nothing; none by default, and finding is refused), sending the
  property's address alone, never a person's; what it matched goes in `trust_property_locations`
  and the card links to OpenStreetMap at the point. A location counts only for the address it
  was found for (`trust_property_location`). The Properties list shows each address and finds a
  property by it, as `/api/search` does. The AI role reads both tables.
- The portals' second version (migration 20261103000100, ADR 0012): each portal is in sections
  in its sidebar (`TENANT_SECTIONS` in `pages/TenantHome.tsx`, `OWNER_SECTIONS` in
  `pages/OwnerHome.tsx`). An owner's: Overview, Properties (each at `/properties/<id>`,
  `src/pms/api/owner_portal.py`: its units, who rents each by name only, the rent, what each lease
  owes today, what is vacant since when and who gave notice), only of a property they own today: once its ownership shares leave
  their account out (sold), its money and statements stay theirs and its units, tenants, repairs and
  files don't (U-085), Statements and reports, Bills,
  Repairs (`/api/owner/work-orders`: the work orders at their properties), Documents, Messages and
  Profile (their own contact details, `/api/owner/contact`, which staff see they changed). A
  tenant's: Overview (announcements, the lease and its balance), Payments, Lease (its files,
  renters insurance, renewals, sending a document of their own and notice to move out), Repairs,
  Messages and Profile. Messages (`src/pms/api/messages.py`, `trust_messages`): a tenant or an
  owner writes to the company, 20 a day at most; staff answer at `/messages` (area 'email'), each
  answer emailed too, and the Dashboard lists those waiting. A notice to move out
  (`trust_move_out_notices`, `src/pms/api/leaving.py`: the last day they live there, today or
  later within the lease and two years ahead at most, the latest holding) ends nothing; staff see
  it on the Dashboard and the lease's page, the owner on the property. Announcements
  (`src/pms/api/announcements.py`, `trust_announcements`, `trust_announcement_removals`, area
  'email'): staff post one for every property's tenants or one property's at `/announcements`,
  shown on the tenant's Overview until taken down. A tenant's own document is a `lease_document`
  naming them (`trust_documents.uploaded_by_tenant`, 10 a day at most), marked as theirs on the
  lease's Files. All append-only; the AI role reads none of it (`AI_NEVER_READS`).
- Leasing (`src/pms/api/leasing.py`, `src/pms/leasing/`): applicants have no login. They apply
  through a link staff open for a unit (`/apply#<token>`) and follow it with a status link;
  both tokens travel in JSON bodies and are kept only as SHA-256. Screening goes through
  `pms.leasing.screening.Partner`; the server's `PMS_SCREENING_PARTNER` picks one ("fake" for
  development and CI, none by default). Since migration 0155 (ADR 0010, part G,
  `src/pms/api/applicant_details.py`) the form asks each applicant for a phone, current address,
  previous landlord and employer if they have them, an emergency contact and a proof of income
  (an `income_proof` document, in no list of files), and the household's others, animals (an
  assistance animal marked) and vehicles: nothing more, nothing fair housing protects, never an
  SSN or a birth date; the partner collects anything else on its own side. When its offer becomes
  the lease, each tenant who was an applicant is linked to them once (`trust_tenant_applicants`),
  with their email, phone and emergency contact (`trust_emergency_contacts`, which staff change on
  the tenant's page), and the household goes on the lease. Lease offers (`src/pms/api/offers.py`) carry
  the PMC's own lease PDF, or one of its lease templates filled in from the offer's terms
  (migration 0121; the PMS writes no lease text either way), and are signed on the PMS's own signing
  page (ADR 0008, migration 0097, `src/pms/api/signing.py`, `pms.leasing.esign`; it replaced the
  fake partner): each signer's link (`/sign#<token>`, kept as its SHA-256, 30 days, the token in
  JSON bodies) shows the ESIGN consumer disclosures to agree to, or "I'd rather sign on paper";
  then the lease to open; then a typed name, maybe a drawn signature (`SignaturePad`), on the
  lease's SHA-256. Each step keeps the address and browser it came from, the signature is
  recorded as it is made, and the signer and staff download its signing certificate
  (`pms.leasing.certificate`, a PDF; no digital seal). Staff make new links (Resend, which keeps
  the old ones) and see each signer's progress.
  Since migration 0090 (q081), sending an offer while the server sends email emails each signer
  their own signing link (`signing_request`, once per signer; the link held in memory like an
  invite's, never in the outbox), and Send says whom.
  A tenant signs a renewal of their own lease from the portal, as the signer with their
  login's email. Staff may list an open link on the PMC's public vacancy page
  (`/listings?pmc=<id>`, `src/pms/api/listings.py`, migration 0047): no login, it shows each
  listed unit's property, unit, rent and description, and an applicant applies through the
  listing as through its link until it is removed or the link closed. Nothing is syndicated.
  Since migration 0087 a listed unit shows its photos there (`listing_photo` documents about the
  unit: JPEG or PNG, twelve at most, oldest first), each served to anyone by
  `GET /api/listings/<pmc>/photos/<id>` only while the unit is listed and the photo not removed;
  staff keep them from Listings (`GET /api/leasing/units/<id>/photos`) or the unit's Files.
- Calendar feeds (migration 0098, `src/pms/api/calendar.py`, `icalendar`): a staff member
  (Settings, Your calendar, maybe for one property group) or a tenant (the portal's Calendar
  card, `pages/CalendarCard.tsx`) makes a link of their own, `/api/calendar/<token>.ics`, that
  a calendar app fetches with no login (`trust_calendar_feeds`, the token kept as its SHA-256
  and shown once; `trust_calendar_feed_revocations`; append-only). Staff's shows move-ins,
  leases ending, visits (with their window), open work orders due, showings, bills due (not
  declined), rent changes, renters and vendor insurance running out and the day to take the
  company's fees out of trust; a tenant's their rent due days, their requests' visits and their
  lease's last day. Events name homes and work, never a tenant's contact details; each keeps
  its UID. A new link takes the old back, one person's links wait for each other, and a link
  taken back or whose login is disabled reads as not found. The access log prints the token as
  "…". It is no custom-role area (each person's own); the AI role reads neither table.
- API keys (ADR 0011's first piece, migration 0201, `src/pms/api/ai_keys.py`): software, such as
  an AI, reads the PMS with a key and nothing else. An admin makes one at Settings, AI
  (`/settings/ai`, `pages/AiKeysPage.tsx`) and sees its secret once (`occ_` and a random token,
  kept as its SHA-256 in `trust_api_keys`; lists show its first twelve characters and who made
  it), and takes one back from its row's ⋯ menu (`trust_api_key_revocations`, once); both
  append-only, audited, naming the admin, the database refusing anyone else. Software sends
  `Authorization: Bearer occ_...` to `GET /api/ai/me` (whose books, the key's name) and
  `GET /api/ai/reports/<name>` (`trust_report_<name>`'s columns and rows as text, its PMC always
  the key's, `arg` the rest): the app looks the key up as `trust_app`, then runs the rest of the
  request's transaction as `trust_ai_agent` (`SET LOCAL ROLE`; `trust_app` may set that role and
  never inherits it), naming no staff member. A key unknown, taken back or malformed is one 401;
  a key opens no cookie endpoint and a session no key endpoint; a key makes at most
  `ai_keys.PER_MINUTE` (120) requests a minute in a process (429, Retry-After). The everything
  export leaves its hash out, and the AI role reads neither table. Enable AI is not built.
- Drafts (ADR 0011's second piece, migration 20261105000300, `src/pms/api/drafts.py`): software
  with a key proposes (`POST /api/ai/drafts`, as `trust_ai_agent`, whose one write is that INSERT
  into `trust_drafts`) an email to tenants, owners or vendors, a notice from a notice template for
  leases, a work order opened, assigned or scheduled, or a note, naming records by id (a strict
  shape: no other field, never a contact detail) with why; never anything that moves money. The
  key must stand and its company be active (a trigger); 500 waiting at most. Staff see them at
  `/drafts` (`pages/DraftsPage.tsx`: Waiting, Decided, All) and on the Dashboard, each in words,
  an email with who gets it at which address today and who has none, and approve one (asked
  first), change it first, or decline it saying why (`trust_draft_decisions`, once, naming who).
  Approving does it now through the route staff use by hand (`emails`, `notice_templates`,
  `work_orders`, `maintenance`, `notes`), as that staff member, with the area of its kind (email,
  documents or maintenance; declining takes none), all or none, and keeps what was done and made
  (`trust_draft_actions`, checked against the decision at commit; the AI never reads it). The
  software reads what became of its own drafts (`GET /api/ai/drafts`: waiting, approved, edited
  or not, declined and why). All append-only, audited.
- Events (ADR 0011's third piece, migration 20261105000500, `src/pms/api/events.py`,
  `src/pms/webhooks.py`): what happened, written by the database alone (`trust_record_event`, as
  the owner, on the tables that tell of it) in the same transaction, a kind and ids only
  (`trust_events`: payment recorded or returned, late fee, lease opened or end changed, bill
  entered or waiting for its owner, work order opened, assigned, scheduled, completed or
  cancelled, repair requested, draft approved or declined; none for a write undone). Software
  reads them with a key (`GET /api/events?after=&limit=`, as the AI's role): its company's, in
  the order their transactions began writing, each only once every transaction that began
  writing before it has finished (`xact`, `pg_snapshot_xmin`), so asking after the last it got
  never skips one; an event waits for the longest writing transaction on the server. An admin
  adds a webhook at Settings, AI (`pages/WebhooksCard.tsx`; `trust_event_subscriptions`, an https
  address and a secret sealed under `PMS_DATA_KEY`, shown once, its last four kept; taken back
  once, `trust_event_subscription_revocations`); each event from then on goes to it signed
  (`Occupella-Signature: t=,v1=` HMAC-SHA256, `Occupella-Event-Id`), its address checked each
  time (https, no credentials, every resolved address public, the request sent to the address
  checked, no redirect, 30 seconds in all, its body included, `webhooks.DEADLINE`; one cut off
  at it is retried, never counted), retried after 1 and 5 minutes, half an hour, 2 and 12 hours, six attempts
  in all and seven days at most (`trust_event_deliveries`), by the API's own thread every 30
  seconds (`PMS_WEBHOOKS`, on unless "off") or `python -m pms.webhooks deliver`. Events and
  deliveries are not audited (each repeats an audited write); the AI role reads the events, never
  a webhook or a delivery.
- The MCP server (ADR 0011's fourth piece, `src/pms/api/mcp.py`): any MCP client plugs in at
  `POST /mcp` with a key as its bearer, the request run as the key's (`ai_keys.with_key`: the
  key's company, as `trust_ai_agent`, rate-limited). Model Context Protocol over Streamable HTTP,
  stateless: one JSON-RPC message a POST (`initialize`, protocol 2025-06-18 or 2025-03-26;
  `ping`; `tools/list`; `tools/call`), answered as JSON, a notification with 202; no session or
  event stream. Read tools: `find` (tenants, owners, vendors, properties, units, leases in effect
  or to come, work orders, with their ids, by a part of the name), `list_reports`, `run_report`,
  `rent_roll`, `delinquency`, `work_orders`, `lease_ledger`, `recent_events`, `my_drafts`;
  propose tools write drafts (`propose_email`, `_notice`, `_work_order`, `_vendor`, `_visit`,
  `_note`). A tool refused says why as its result (`isError`), in a savepoint; none moves money.
  The key carries its company's day (`Key.today`, read before the role changes), the default day.
- Every table we add carries `pmc_id uuid`. It maps to Occupella's `companies.id` at merge time.
- Table names: `pgledger_*` from upstream, `trust_*` for ours. Our functions and triggers are
  `trust_*` too. A report function is `trust_report_<name>`. `tests/test_schema_conventions.py`
  checks these against the built schema.
- A report prints the same on every server: times in UTC, and text sorted with `COLLATE "C"`
  (servers sort by language rules or by bytes; `helpers.language_sorted_database` tests both).
  Days are the company's (its time zone, below), never the server's.
- Migrations use dbmate: plain SQL files in `db/migrations/`, applied ones recorded in
  `schema_migrations`. The app's pooled connections, the nightly run and the webhook courier
  refuse a database migrated by a newer PMS or missing one of the code's migrations
  (`src/pms/schema.py`, `trust_schema_versions()`, migration 20261105001100), and one whose own
  HTTP API can reach the books: anything `anon`, `authenticated`, `authenticator` or a role they
  may act as holds in schema public, as a Supabase project grants by default (`schema.exposed`,
  `tests/test_api_exposure.py`; docs/install.md, "A database with its own API"). A committed migration is never edited (`tools/check_upgrade.py` fails the
  PR). Commit a new one together with `db/schema.sql` regenerated by `scripts/dump_schema.sh`;
  CI fails if it drifts.
- Work on a branch and open a PR. Every required check (docs/CI.md) must be green before merge.

## Ledger rules (Phase 0 schema)

- The first migration holds pgledger and its two ULID helper files verbatim, at the commit in
  `THIRD_PARTY_NOTICES.md`. Never edit those blocks; CI diffs them against upstream.
- `pgledger_transfers`, `pgledger_entries`, `trust_ledger_accounts`, `trust_idempotency_keys`
  and `trust_reconciliations` are append-only, enforced by triggers. Fix a mistake with a new
  reversing transfer.
- The app role `trust_app` only reads ledger tables. It writes through `trust_post_transfers`,
  `trust_open_ledger_account`, `trust_open_vendor_account`, `trust_open_lease`, `trust_end_lease`, `trust_apply_payment`, `trust_reverse_payment`,
  `trust_post_management_fee`, `trust_post_leasing_fee`, `trust_take_owner_fee`, `trust_draw_owner`, `trust_withdraw_pmc_fees`,
  `trust_set_aside_bill`, `trust_pay_bill`, `trust_pay_bill_part`, `trust_assess_late_fees`, `trust_charge_nsf_fee`,
  `trust_post_opening_balances`, `trust_record_owner_contribution`,
  `trust_complete_lease_offer`, `trust_match_bank_lines`, `trust_unmatch_bank_lines`,
  `trust_prepare_bank_reconciliation`, `trust_approve_bank_reconciliation`,
  `trust_match_cutover_opening`, `trust_return_deposit`, `trust_pay_deposit_interest`, `trust_transfer_lease`, `trust_open_deposit_account`, `trust_propose_journal_entry`,
  `trust_post_journal_entry`, `trust_decline_journal_entry`, `trust_apply_assistance_payment`,
  `trust_bill_back_utility`, `trust_refund_unapplied_cash`, `trust_contribute_unapplied_cash`,
  `trust_cover_returned_payment`, `trust_cover_take_back`, `trust_give_back_company_fees`,
  `trust_repay_company_advance`, `trust_return_payout`, `trust_void_check` and `trust_close_year`, which run as the table owner (`trust_charge_rent_due`, `trust_enter_recurring_bills` and
  `trust_run_rent` run with the app's own grants). It can't call pgledger's posting functions: every posting it makes goes through
  `trust_post_transfers`, which takes an idempotency key, unique per PMC, so it is safe to
  retry: the same key returns the original transfers, and a different posting under it is
  refused.
- `trust_ai_agent`, the role behind Occupella's API key, reads what `trust_app` reads and runs
  the reports. It holds no other grant: no function that writes, and no write on any table but
  INSERT on `trust_drafts` (ADR 0011: a proposal that moves nothing until a staff member
  approves it, `AI_WRITES` in `tests/test_privileges.py`). Grant it a new table's SELECT only if
  `trust_app` has it, and never a write path. It never reads
  logins, invites, sessions or credentials, nor rental applications, applicants and their
  screenings, nor lease offers and signatures, nor documents' files, nor contact details, nor notes,
  nor notices made for a lease, nor vendors' links, nor leads and showings, nor screening criteria,
  nor tax IDs and who saw them, nor what applicants give of themselves, nor portal messages,
  notices to move out and announcements (`AI_NEVER_READS` in
  `tests/test_privileges.py`), nor their rows in the audit log: row-level security shows it only
  the audit rows of tables it may read (migration 0043).
- A new table starts with `REVOKE ALL ... FROM PUBLIC` and grants `trust_app` only what it
  needs, never DELETE. `tests/test_privileges.py` pins the exact grants of every table and
  function: a new one fails until it is listed there, with who may use it. Postgres lets PUBLIC
  call a new function unless the migration revokes it.
- Each kind of money sits in its own kind of trust bank account, for every PMC: tenant deposits
  in the `security_deposit` one, everything else held in trust in the `operating` one (each has
  its own `bank_cash`). A trigger refuses an account opened in the other kind, and a trust bank
  account never changes kind.
- Only `bank_cash` accounts may go below zero; a trigger refuses it for every other kind.
  Every transfer stays inside one PMC. No foreign key cascades into trust tables.
- Every trust bank account ties out: its book cash equals everything held in it (owners,
  prepaid rent, deposits, vendors, the PMC's fees, unapplied cash). A deferred trigger checks it at commit, so
  held money moves to another trust bank account only with its cash, in the same transaction.
  It sums a trust bank account only for a transfer into, out of or across one (migration 0210):
  a transfer between two of one bank account's accounts leaves its sum as it was.
- An approved reconciliation closes its trust bank account through the period's end
  (`trust_bank_accounts.closed_through`): a transfer dated before it is refused, whoever posts
  it, so a late correction is dated in the next open period. Periods follow one another with no
  gap or overlap, and only `trust_approve_reconciliation` moves the closing date.
- What tenants owe stays out of the trust ledger. A unit has one lease at a time (a trigger
  checks every write); a lease has one or more of the property's tenants. Charges (rent, fees,
  credits) are append-only, and rent is charged at most once per lease and due date. A payment
  posted to the ledger is matched to charges with `trust_apply_payment`: never past a charge's
  amount or the transfer's, and safe to retry; it pays the owner's account, or the company's fee
  account for a fee whose type the company keeps (migration 20261106000220). A bounced payment is undone with
  `trust_reverse_payment`, against the ledger transfer that moved the money back; matches are
  never rewritten. Leases, matches and reversals are written at READ COMMITTED.
- The owner money loop: a management agreement per owner's property account, in force from a
  date (new terms are a new row). `trust_post_management_fee` takes its percent of rent and
  recurring fees collected in a period (net of bounces; recurring fees since migration 0040),
  or the minimum, plus a flat fee, into the PMC's fee account, once per period, and staff's
  Collect fees only once the period has ended by the company's today (M-112) (a property owned
  in shares on the period's last day: one fee for the property, its owners' collections added up
  under the terms they share, split by the shares, each account paying its part; owners whose
  terms differ take none until they agree; migration 0115, q044; staff set every owner's terms at
  once from the property's Set terms, `every_owner`);
  `trust_post_leasing_fee` once per lease; `trust_draw_owner` pays out the balance above the
  reserve, unpaid bills and what the account owes the company back (below), once per request
  key. All at READ COMMITTED.
- Owners' fees (migration 0082, the founder's review q049 to q051): a company may have the
  nightly run take last month's management fees by itself from a day of the month
  (`trust_management_fee_settings`: append-only, the latest row holding, naming who changed it;
  Settings, Company setup, `/api/payables/management-fees/automatic`, area owners; off by
  default). `trust_take_monthly_management_fees` takes each owner's property account's fee
  through `trust_post_management_fee`, once per account and month, leaving one it can't take
  (the owner short, terms from mid-month, a period taken by hand) for staff and the next night.
  Staff who hold disburse take other fees from an owner (`trust_take_owner_fee`,
  `trust_owner_fees`: an inspection, lease-up or other fee, with what it is for, once per request
  key, from the owner's account to the company's fee account in its trust bank account; the
  owner's Financials tab, Take a fee). The income statement and the year-end package count a
  lease-up fee with the leasing fees and the others with the management fees.
- The company's fees out of trust (migration 0059, `docs/law.md`): earned fees left in trust are
  commingling, which every state forbids. `trust_withdraw_pmc_fees` pays a trust bank account's
  fee account out through its cash to the company, never more than it holds, once per request
  key, by staff who hold disburse (`trust_pmc_fee_withdrawals`, append-only). The owners page and
  the Dashboard show what each holds, since when the oldest waited and the day to take it out by, 25
  days after (California's deadline, the strictest found). No account holds the broker's own
  money in trust.
- Vendor bills: entered once per vendor reference against an owner's property account. A bill
  over the approval limit of the agreement in force on its date (0 without one) needs the
  owner's approval recorded first. `trust_set_aside_bill` moves its amount from the owner's
  account to the vendor's (`vendor_payable`); `trust_pay_bill` then sends it out through the
  trust bank account's cash, no earlier than it was set aside. Each step once per bill, at READ
  COMMITTED. An owner approving in the portal confirms first, seeing the bill and the property's balance
  before and after; over the company's amount (`trust_owner_approval_settings`, $5,000.00 without
  one, Settings, Company setup) they type their full name, which the API checks against theirs and
  keeps (`trust_bill_approvals.signed_name`, migration 20261104000100); who approves always comes
  from the session. An approval staff record names the bill's own owner by id, how they approved
  (phone, email or in person; an approval carried over by the switching tool says so) and a note,
  and the staff member from the session (`recorded_by`; migration 20261104000200): the database
  refuses one a named staff member records without them. A bill takes one owner's decision (migration 0041): an approval or a decline
  (`trust_bill_declines`, with a reason), a decline only before it is set aside, and one taken
  in the owner portal only by the owner of its property account and only for a bill over their
  limit (migration 20261106000100: one within it is paid without them; a decision staff record or
  the switching tool carries over keeps its own rules). A declined bill is never set
  aside or paid, and from the day it was declined it holds nothing back from draws and is not
  unpaid in the reports.
- A bill's life (migration 0152, `docs/adr/0010-design-pass.md`, the founder's design pass):
  "set aside" is no longer a step staff take. A bill dated by today (the company's day, migration
  20261106110200), not paid in full nor declined, *holds* its amount and markup from its owner's
  property account without moving money (`trust_bill_holds`: each account's balance less the
  reserve of its agreement in force on the company's day laid over its open bills, the one due first first, so the reserve stays in the account
  (migration 20261104000300); what it can't cover is Short, and what the owner must send to cover
  it and those before it).
  Draws already leave it (`trust_unpaid_bills`), so a draw never pays held money. Paying is
  recorded by staff: `trust_pay_bill_part` (a request key, safe to retry; disburse) sets the whole
  bill and its markup aside at the first payment, as before, and pays its part from the vendor's
  account through the cash; `trust_pay_bill` pays all that is left
  (`trust_bill_payments` rows 'paid' by part, `trust_payout_methods` with a check number). A
  void is a `trust_bill_declines` row marked void naming the staff member, so everything that
  leaves out a declined bill leaves it out; refused once money was taken for the bill. A bill set
  aside before 0152 keeps its money where it went and reads Ready to pay. Statuses: Entered (dated
  after today), Waiting for owner, Ready to pay, Short, Partly paid, Paid, Void.
- Owner draws and payout files (migration 0153, `docs/adr/0010-design-pass.md` phase 1b,
  `src/pms/api/payouts.py`): a company's draw day (`trust_owner_draw_settings`, 1 to 28 or none;
  Company setup, area owners); that night, or the first after, the nightly run prepares each
  owner's draw once a month (`trust_prepare_owner_draws`: each account's available, as a draw
  counts it, and its owner's way of being paid; `trust_draw_runs`), which the Dashboard and Pay
  owners show until staff pay them (`trust_draw_run_approvals`, once); nothing is paid before. An
  owner is paid by ACH or check (`trust_owner_payout_methods`, a check until changed). An owner's
  or vendor's bank account (`trust_payee_bank_accounts`) keeps its number sealed under the
  server's `PMS_DATA_KEY` (`src/pms/sealed.py`, AES-GCM, the row's id bound in; no key, no
  numbers and no ACH file); only its last four come back. A trust bank account's ACH details from
  its bank and first check number (`trust_bank_payout_settings`, its Payouts tab, area setup).
  Pay owners and Pay bills may write their payouts' files (`trust_payout_runs`, per trust bank
  account and way paid): a NACHA file (PPD to owners, CCD to vendors; its File ID Modifier the
  run's place among the company's ACH runs of its day, A to Z then 0 to 9, so a bank never takes
  a second file of a day for a duplicate; P-114) and checks to print on pre-printed stock,
  numbered on; a download takes disburse and is logged
  (`trust_payout_file_downloads`), and an ACH file taken already comes again only when asked
  again (`?again=true`; the page's Download again asks first: a bank pays a file uploaded twice). The PMS moves no money: the company's bank does. All
  append-only; the AI role reads no bank account, ACH detail or download.
- Payouts that come back (migration 20261116000400, P-115, P-116, P-121, `pages/PayoutsSent.tsx`):
  the owner's Financials (Draws), Pay owners, Pay bills and a bill's Payments list each payout
  (`GET /api/payouts/sent`) with its ⋯ menu. An ACH payout the bank returned
  (`trust_return_payout`, `/api/payouts/draws|bill-payments/<transfer>/returned`) comes back from the
  cash to where it left, dated that day, with why, once per payout (`trust_payout_returns`): a
  draw into the owner's account, whose Payouts card and Pay owners then flag them until their bank
  account or way of being paid is recorded again (an ACH draw to them takes `bank_checked`); a bill
  payment into the vendor's account, the bill owed again by it (`trust_bill_paid` leaves out a
  payment that came back: the bill's status, Pay bills, the unpaid bills, vendor directory and 1099
  reports). Void check (`trust_void_check`, `.../void-check`) voids every payout on that check
  (`trust_check_voids`): reissued, each takes `trust_next_check_number` (never a number used
  before) and no money moves, its run's check printing again under it (`?number=`); not reissued,
  its money comes back as a return's does. Both take disburse and the account's signers, and a
  payout's number today is `trust_payout_check_number`. Append-only; the AI role reads both tables.
- Receive payment and the lease money rules (migration 0154, `docs/adr/0010-design-pass.md` phase
  1c): one panel (`pages/ReceivePayment.tsx`) from the rent roll, a lease's page and a housing
  authority's page takes a tenant's payment or an authority's check split across its leases (it
  replaced the authority page's Record payment). A tenant's payment may carry a note
  (`trust_payment_notes`, once, naming who; staff only, the AI never reads it) and the check's
  photo or a PDF (a `payment_attachment` document about the lease and its first transfer), both in
  its own request, kept once; and the open charges it pays first (`charges`, each all or part),
  the rest of it in the usual order; Save and add another keeps the panel open. A fixed-term lease
  whose term ran out with no renewal goes month to month at the same rent (`trust_roll_over_leases`,
  the nightly run and Run rent now, the first night after its end within a week, once;
  `trust_lease_holdovers`), never one whose end staff gave (`trust_lease_end_notices`, written by
  Move-out's end; earlier ends found in the audit log), one another lease follows at its unit, one
  its tenants moved from, one whose deposit was returned, or one entered after its end (by the
  company's day, migration 20261105001000). The
  Dashboard notes it for 30 days. All append-only.
- Shared bills and markups (migration 0083, `docs/law.md`): one vendor invoice shared across
  properties (`trust_shared_bills`, `trust_shared_bill_parts`; `POST /api/payables/shared-bills`)
  is a bill for each owner's property account's share, under the invoice's reference with /1,
  /2..., each following every bill rule on its own; at commit the shares (2 to 20, each a
  different account, of the invoice's vendor, with one date, due day and memo) come to the
  invoice, and a vendor's reference is one bill or one shared invoice, never both. An agreement's
  `bill_markup_percent` (0: none) is the markup the company may add to a bill; staff add it to a
  bill before it is set aside (`trust_bill_markups`: the agreement's percent on the bill's date,
  to the cent, worked out by the database, once, never on a declined bill), and
  `trust_set_aside_bill` takes it with the bill's money into the company's fee account
  (`trust_bill_markup_fees`), both or neither. Draws hold a bill back with its markup until it is
  set aside; the income statement and year-end count it with the management fees; the owner sees
  it in the approval email, the portal and their statement.
- Ownership shares (migration 0094, the founder's review q044, `docs/law.md`): a property's
  owners' percents from a day (`trust_ownership_shares` and its lines: each above 0 to four
  decimals, an owner's account at the property, together 100 and in one trust bank account at
  commit; append-only, naming who; the latest from a day not after it holding,
  `trust_ownership_on`). From that day a payment, prepaid rent used (`src/pms/api/rent.py`) and a
  deposit kept (`trust_return_deposit`) go to the owners by their shares, and a bill may be split
  by ownership (`by_ownership` on `POST /api/payables/shared-bills`, a bill for each share):
  `trust_split_by_ownership` rounds each percent down to the cent and gives the cents left over
  to the largest remainders (the account first by id, `COLLATE "C"`), so the parts come to the
  amount. Staff set it on the property's page (Ownership, Set ownership; area setup). Without
  shares staff choose the owner's account, as before; a lease moved from keeps the account its
  move names. The AI role reads them.
- Housing assistance (migration 0095, the founder's review q034, `docs/law.md`): a PMC's housing
  authorities (`trust_housing_authorities`) and a lease's assistance from the first of a month
  (`trust_rent_assistance`: what the authority pays of each month's rent, at most the rent, 0
  ends it; after the last month charged; append-only, naming who; `trust_assistance_on`). As rent
  is charged a trigger splits it: the authority's part (`trust_assistance_part`, to the cent,
  prorated as the rent) becomes its charge (`trust_assistance_charges`, once per lease and month)
  and the tenant is charged the rest, so the tenant's late fees, deposit and balance count their
  part alone (24 CFR 982.310(b)). `trust_end_lease` moves both parts; a renewal keeps the
  assistance in force on its first day. Staff charge or credit an authority by hand (never past
  what is open). `trust_apply_assistance_payment` matches an authority's payment (cash into the
  property's owners' accounts, never a tenant's payment or a contribution; a transfer pays a
  tenant's charges or an authority's, never both) to its charges; the management fee, income
  statement and year-end count it as rent. An authority has no menu page (ADR 0010): it is added
  as a lease's assistance is set, on the lease's Summary (which shows the split and links the
  authority's own page, `/housing-authorities/<id>`, `src/pms/api/assistance.py`, area rent), and
  Receive payment (the rent roll's or the authority's page) records its check for many leases. The AI role reads all four tables. Since
  migration 0116 (the rest of q034): an authority's late payment fee from a day
  (`trust_authority_late_fees`: grace days, a flat fee, 0 none; append-only, naming who; Set late
  fee on its page) is charged on the authority by `trust_assess_authority_late_fees` (the nightly
  run and Run rent now) to each rent part still open at the end of its last grace day, once
  (`source` 'late fee', `late_for_id`), never the tenant; the management fee doesn't count it as
  rent and the income statements count it as a late fee. A payment the bank returned is undone
  (`POST /api/assistance/payments/<transfer>/bounce`, the payment's ⋯ menu): its money moves back
  to cash and `trust_reverse_assistance_payment` reverses each match
  (`trust_assistance_payment_reversals`), so the charges are owed again and every report counts it
  back out. `trust_apply_assistance_payment` refuses a payment dated in a lease's payment hold
  unless the transfer was allowed on it, as a tenant's is; Record payment's Accept this payment
  past the payment hold allows it, naming who.
- Assisted lease compliance (migration 0108, the founder's review q143, `docs/law.md`): the
  household's income certifications (`trust_income_certifications`: move-in, annual or interim,
  the day it takes effect, household size, annual income, the day the next annual one is due) and
  the home's inspections for its authority (`trust_assistance_inspections`: passed with the day
  the next is due, failed with the day to pass a reinspection by, never dated after it is
  recorded), each of a lease with assistance on file and within it, once per day and kind or
  result, append-only, naming who. The lease's housing assistance card records them (`POST
  /api/assistance/leases/<id>/certifications`, `/inspections`, area rent: a year on and two years
  on unless given, an interim one keeping the due day before it) and says where each stands today
  (`trust_due_standing`, `trust_inspection_standing`). `trust_report_assistance_compliance` lists
  each lease with assistance in force on a day with its latest of each: current, due within 120
  days, overdue, none on file, failed (reinspection due or overdue), and the counts to do. It runs
  as the owner and prints days and words, never income or household size, so the AI runs it but
  never reads a certification (`AI_NEVER_READS`); it reads the inspections. The PMS files nothing
  with HUD and checks no housing authority's income limit.
- Tax credit units (migration 0123, the founder's review q143, `docs/law.md`, LIHTC): a property's
  area income limits at 50% of median for households of one to eight from a day
  (`trust_tax_credit_limits`, entered each year as published; each other percent in proportion)
  and a unit's designation from a day (`trust_tax_credit_units`: the percent of median 20 to 80,
  bedrooms, the utility allowance; a row naming none ends it), append-only, naming who; staff set
  them on the property's and the unit's pages (`src/pms/api/tax_credit.py`, area setup). The unit
  page says the most its rent and allowance may come to (30% of the limit for one person with no
  bedroom, one and a half a bedroom, by the month, down to the dollar). A tax credit unit's lease
  takes income certifications too (migration 0108's trigger), and its page and
  `trust_report_tax_credit_compliance` (as the owner; words, limits and rents, never income) say
  each tax credit unit's certification, income test (move-in against its day's limit; over 140%
  after it, the next available unit rule) and rent test, and each property's units held by
  qualified households of all of them. It files nothing with the state agency or the IRS.
- Utility billing (migration 0096, the founder's review q021, `docs/law.md`): a property's plan
  for each utility from a day (`trust_utility_plans`: by unit, square feet, occupants or submeter,
  and the owner's percent for the common areas; 'none' stops it), units' square feet
  (`trust_unit_areas`) and which utilities a lease is billed for from a day
  (`trust_lease_utilities`), all append-only, the latest holding, naming who.
  `trust_bill_back_utility` bills a utility bill for a period back once (no two of a property's
  bills for a utility cover a day; maybe naming the vendor's bill of the property): by the plan
  in force on its first day (`trust_utility_allocation`, which a preview reads), the owner's
  share comes off and each billed lease's share of the rest is rounded down to the cent and
  charged to it as a fee (`trust_utility_shares`), so tenants are never charged more than the
  bill; a vacant unit's days, a lease not billed and every part of a cent stay with the owner.
  A property's own Utilities page (`/properties/<id>/utilities`, from its page; ADR 0010: the
  only place a utility is billed back; `src/pms/api/utilities.py`, area rent). The AI role reads
  all five tables.
- Work orders: a job at a property (maybe one of its units). Its steps (assigned to a vendor,
  scheduled for a day, completed, cancelled) are append-only and in order, and nothing follows a
  close. A bill may name a work order of its property, never a cancelled one. Migration 0072: a
  visit is scheduled only once a vendor is assigned; a vendor whose insurance ran out (every
  policy of theirs started by the day ended before it) is not assigned, while one with none on
  file is; its details (priority, what is wrong, the day due, whether the vendor may let
  themselves in) are append-only rows of `trust_work_order_details`, the latest holding, naming
  who recorded them; its photos are documents (`work_order_photo`).
- Rent automation: `trust_charge_rent_due` charges every lease in effect on a due date its rent,
  once per lease and date, and once a month whatever day it is run for (a month with any of its
  rent due already is not charged again, nor a monthly charge; migration 20261105000400): for the
  days of the month it is in effect (migration 0045: monthly
  rent x days / days in the month, to the cent), and a lease starting later in the month its
  first part month, due on its first day, unless rent was charged in that month already. It
  never reaches back into an earlier month. A lease's end set, moved or cleared after its month
  was charged (`trust_end_lease`, a renewal included; migration 0051) adds a credit, or a fee
  for days back, to each rent and recurring charge that stood at the run's amount, so the
  month comes to the days in effect (`trust_lease_end_adjustments`); a renewal in a charged
  month charges the new lease its days. The run and an end wait for each other. A property's
  late fee terms (grace days, flat, percent of unpaid,
  cap) are in force from a date; `trust_assess_late_fees` charges a rent still open at the
  end of its last grace day (UTC) one late fee under the terms in force on its due date (among
  those on file by the day its fee comes due, migration 20261115000200, M-049), reaching
  its rents in the order their grace ends so one run charges what a run every day would (a late
  fee is an open charge too; migration 0056), never one whose fee would fall in a closed year
  (migration 20261105000700); a rent a rent run first charged after its grace had run out takes
  its grace from the day it was charged (`trust_rents_charged_late`, `trust_late_fee_grace_ends`,
  the night's own day in a catch-up, `trust.charged_on`; migration 20261115000310, D-083). A
  payment online counts from the company's day the tenant (or
  autopay) started it (migration 20261113000100, `trust_online_started_by`, D-080, D-081): while
  one started by the end of the grace is on its way (`trust_online_on_its_way`: reported paid, or
  started in the last 14 days, and neither failed, expired, returned nor in the books) the fee
  waits, and once it lands it counts as paid then; one that came back is a bounce. READ
  COMMITTED. What is open of a charge (`trust_open_charges`, migration 0049) is its amount less
  payments matched, plus what bounced, less its share of the lease's credits, which come off
  its rent first, as the delinquency report counts them (Rent first, below).
  A waiver (migration 0079, `trust_charge_waivers`; staff waive from an open charge's ⋯ menu on
  the lease page, `POST /api/rent/charges/<id>/waive`, area rent) is a credit linked to the charge
  it waives, with why, naming who: it comes off that charge first, never past what is left of it
  once payments and earlier waivers count (its trigger takes the charge's lock, as a match does);
  `trust_apply_payment` never matches past what was paid and waived, and `trust_return_deposit`
  keeps nothing for what was waived; a payment dated within a rent's grace that reaches the books
  after its late fee waives by itself what the night would not have charged, saying why
  (`trust_waive_late_fee_paid_in_grace`, migration 20261115000320, D-078, D-079). A property's NSF fee is in force from a date too (migration 0044, 0 charges
  none); `trust_charge_nsf_fee` charges the lease of a returned payment (postings under one key
  moving money back to a trust bank account's cash) the fee in force the day it came back
  (UTC), due that day, once per returned payment. Neither fee counts toward the other.
- Rent changes (migration 0061, `docs/law.md`): a lease's new monthly rent from the first of a
  month (`trust_rent_changes`, one per lease and month, append-only, naming who recorded it),
  after the lease starts and within it, with written notice given by the first of the month
  before and how it was served; a lease with an end date names the term that allows it, and a
  month already charged keeps its rent. `trust_rent_on` is the rent in force on a day: the rent
  run charges it, `trust_end_lease` adjusts at it, the rent roll, lease expirations, tenant
  directory and vacancy reports show it. Staff record one on the rent page, which warns of the
  written notice the property's state asks, counted from the day notice was given, with
  California's five days more for a notice served by mail (`served_by`; CCP 1013(a), D-069)
  (`GET /api/leasing/renewals/<lease>/rent-change-notice`, `src/pms/rent_notice.py`; a warning,
  never a refusal; D-065); the tenant sees it coming in the portal.
- Rent due day (migration 0081, the founder's review q013): a lease's rent is due on the first
  unless it picks another day, 1 to 28, from the first of a month (`trust_rent_due_days`,
  append-only, one per lease and month, naming who recorded it), within the lease's months and
  after the last month whose rent is charged. `trust_rent_due_on` is its due date in a month,
  kept within the days the lease is in effect then. Leases due on the first are charged as
  before; `trust_charge_rent_on_due_days` and `trust_charge_recurring_on_due_days` charge the
  rest on their due date, the month's rent and recurring charges for the days in effect, once a
  month, and `trust_run_rent` calls all four. Late fees count their grace from the due date.
  Staff pick it in Add lease and from the lease's ⋯ menu (`POST /api/rent/leases/<id>/due-day`);
  a renewal keeps the due day of the lease it renews from its first month not charged; the
  tenant sees it in the portal.
- Renters insurance (migration 0062, `docs/law.md`): a lease's terms say whether it requires
  renters insurance and the least liability it asks, from a day (`trust_renters_insurance_terms`);
  a policy (`trust_renters_insurance`) names any insurer the tenant chose, its number, its days,
  its coverage, recorded by staff or by a tenant on the lease from the portal. Append-only; the
  PMS picks no insurer and charges nothing. `trust_report_renters_insurance` gives each lease in
  effect on a day: the policy that runs out last of those started, its standing and whether it is
  below the minimum; the rent page, the portal and the Dashboard read it.
- Rent first (migration 0093, `docs/law.md`, the founder 2026-10-18): a credit, a tenant's
  payment, prepaid rent used and a deposit kept pay a lease's rent before its other charges: by
  `trust_pay_rank` (0 rent, 1 a monthly charge: a recurring fee, or a lease end's fee for days back
  of either, 2 anything else), rent and monthly charges first, oldest first (rent before a monthly
  charge due the same day), then the rest oldest first, a tie by when charged, then id.
  `trust_open_charges`, the delinquency report, `trust_return_deposit` and the rent page
  (`PAY_ORDER` in `src/pms/api/rent.py`) all follow it, so a late fee no longer turns on random
  ids; a moved tenant's payment and deposit pay the rent of every lease they moved through before
  any of their fees. Lists still show charges by due date.
- Recurring charges (migration 0037): a fee a lease owes every month besides its rent (pet
  rent, parking) or a credit it gets every month (`trust_recurring_charges`, from a first due
  date; an end row stops it from a day). `trust_charge_recurring_due` charges each one in force
  on a due date while its lease is in effect, once per recurring charge and date; the staff
  rent run calls it with `trust_charge_rent_due`. Like rent, it is charged for the days of the
  month the lease is in effect, and a lease starting later in the month is charged its first
  part month, due on its first day (migration 0048). A charge naming one is of its PMC, lease
  and kind (`trust_charges.recurring_charge_id`), and its amount for those days (a trigger
  checks it). A management fee counts recurring fees collected with rent (migration 0040);
  late fees stay on rent only.
- Cutover: `trust_post_opening_balances` opens a trust bank account with what each account in
  it held in the old system, from its cash at the start of the cutover date (UTC), checked
  against the old book cash. Once per account, before any posting or reconciliation in it, safe
  to retry; then nothing touching it is dated before the cutover, and its first reconciliation
  starts there. Tenants' unpaid charges carry over as charges with their own due dates, and the
  rent run charges no rent or monthly charge due before the cutover of the trust bank account
  holding the lease's property's owners' money (`trust_lease_cutover`, migration 20261106100000,
  M-144): that month is the old system's; a lease the switching tool brought in counts the day
  it came until the opening balances give a cutover (`trust_switched_leases`, migration
  20261115000220, M-152).
- Audit: every write to a trust table or `pgledger_transfers` is logged in `trust_audit_log`
  (append-only, written only by the `trust_audit` trigger): when, the row (and the row before an
  update), the database role, and the staff member the app names with
  `set_config('trust.staff_id', ...)`, who must be on the PMC's `trust_staff`. The API names
  the signed-in staff member on every request; the server's command line names nobody. A new
  trust table gets the trigger (`tests/test_audit_log.py`). The app reads the whole log; the AI
  role only the rows of tables it may read.
- Payment holds (an eviction filed): from a hold's first day until its release, by the
  transfer's UTC date, `trust_apply_payment` refuses to match a payment to the lease's charges
  unless the PMC allowed that transfer on every hold in force. Holds, releases and allowances
  are append-only rows the app inserts; a hold's trigger takes the lease's lock so matches and holds
  wait for each other. No state's rule is built in. Staff place one from the lease page's ⋯ menu
  (one not released at a time), release it from a day (naming who did) and accept a payment past
  it on Receive payment, which allows that payment on every hold in force, naming who accepted it,
  in the same transaction (`src/pms/api/rent.py`).
- Owner contributions: `trust_record_owner_contribution` moves cash into an owner's property
  account as its own kind (`trust_owner_contributions`), once per request key, and
  `trust_apply_payment` never matches one to a tenant's charge.
- The company covers an owner's shortfall (migration 20261115000100, docs/edge-cases.md M-060,
  the founder, 2026-11-15): a payment (a tenant's, a housing authority's, one online) whose bounce
  would take an owner's property account below zero is refused saying how much is short
  (`trust_return_shortfall`), unless staff have the company cover it: `trust_cover_returned_payment`
  posts the company's own money from the cash into each short account, exactly the shortfall,
  once per returned payment and request key, by a named staff member whose roles allow rent work
  (money comes in, so not disburse), and at commit the bounce posted and took the account to
  exactly zero (`trust_company_advances`). The owner owes it back (`trust_company_advance_owed`,
  on their page and portal) until staff who hold disburse take it from their account into the
  company's fee account, never more than is owed (`trust_repay_company_advance`,
  `trust_company_advance_repayments`). Draws hold it back as they hold unpaid bills (migration
  20261116000200): `trust_draw_owner` refuses a draw past it, and what the owners page, Pay
  owners, the Dashboard and `trust_prepare_owner_draws` show as available leaves it out, never
  below zero. No charge is matched to an advance. What a refund or a part return leaves an owner
  short is covered the same way (`trust_cover_take_back`, migration 20261116000100: the advance
  kept under the refund's key, or the payment's for a return, checked at commit to take the
  account to exactly zero). Append-only, audited; the AI role reads both tables.
- Recurring bills: a bill that comes every month (`trust_recurring_bills`: vendor, owner's
  property account, amount, day of the month 1 to 28, first day; an end row stops it).
  `trust_enter_recurring_bills` enters each month's bill through a day, under the vendor
  reference `<prefix>-YYYY-MM`, so each month once and safe to retry; a month already entered
  under that reference is left as it is. Entered bills follow the bill rules above. Adding one
  (`POST /api/payables/recurring`) enters the months already due at once, each with its owner's
  approval email, as the nightly run would.
- Maintenance requests: a tenant on a lease files one (`trust_maintenance_requests`, append-only;
  a key to `trust_lease_tenants` refuses anyone else). Staff open at most one work order for it,
  at the lease's unit (`trust_maintenance_request_work_orders`, one each way), and its status is
  that work order's latest step. The portal files them only under a lease in effect, at most
  10 a day per lease, an emergency besides those up to 5 a day (`tenant.EMERGENCIES_PER_DAY`). Since migration 20261104000600 a request says what kind of repair it is
  (plumbing, electrical, appliance, heating/cooling, pests, other) and where in the unit; a tenant
  on the lease cancels it while it is still received (`trust_maintenance_request_cancellations`,
  once; staff open no work order for it after, the two waiting for each other) and adds notes
  while it is open (`trust_maintenance_request_notes`, 20 a day, which the AI role never reads);
  before an emergency is sent the portal says "Gas smell, fire or flooding? Get out and call 911
  or your gas company first." (no phone line is built). Since migration 0084 (`docs/law.md`) a tenant marks one an emergency and
  files up to three photos with it (`request_photo` documents about it); its work order opens
  urgent with the tenant's word on entry copied, and each staff member on call
  (`trust_on_call_staff`: append-only, the latest row holding, naming who changed it; Work orders,
  On call, `/api/maintenance/on-call`, area maintenance) is emailed at their login's email while
  the server sends email (`emergency_request`, once per request and staff member; no texts), the
  work order naming whom. A schedule step may name a visit window ("8-10 am",
  `trust_work_order_steps.visit_window`), which the tenant sees with the day and the vendor's email
  gives; work orders count their days open. Since migration 0085 a tenant is charged for a work
  order (a repair they caused) by a fee naming it (`trust_charges.work_order_id`, only a fee, only
  a lease at its unit or property; the work order's Charge the tenant, through
  `POST /api/rent/leases/<id>/charges`), and a job comes back by itself
  (`trust_recurring_work_orders`: every 1 to 12 months on a day 1 to 28 from a day, maybe with a
  vendor and a priority; an end row stops it; append-only, naming who), opened once per day by
  `trust_open_recurring_work_orders`, which the nightly run and adding one call (Work orders,
  Recurring; `src/pms/api/recurring_work_orders.py`, area maintenance).
  Since migration 0086 a vendor has no login but a link staff make from the vendor's Work orders
  tab (`src/pms/api/vendor_links.py`; `trust_vendor_links`, the token kept only as its SHA-256 and
  shown once, a new one taking back the old; `trust_vendor_link_revocations`, Take back; both
  append-only, naming who, area setup). With it (`/vendor#<token>`, the token in JSON bodies) the
  vendor sees the work orders last assigned to them and still open (where, what, priority, the day
  due, entry, the visit; no tenant's contact details), schedules a visit (a day, maybe a window) or
  says the work is done with a note: a step naming the link (`vendor_link_id`), which a trigger
  allows only for those two steps, by the vendor last assigned, while the link stands. The
  timeline marks it "(by the vendor)". The AI role reads neither table.
- Leads and showings (migration 0088, the founder's review q083): a prospect who asked about
  renting before applying (`trust_leads`: a name, an email or a phone, maybe a property and one of
  its units, a source, a move-in day, what they asked), showings of a unit at a time, maybe by a
  staff member (`trust_showings`), how each went once (`trust_showing_outcomes`: shown, no-show,
  cancelled) and the lead closed once (`trust_lead_closings`: applied or lost, why). A closed lead
  takes no showing (a trigger, the closing and showings waiting for each other). All append-only,
  audited, naming who; area leasing. Nothing records what a fair housing law protects, and the AI
  role reads none of it.
- Rental applications: an application comes through an open application link of a unit
  (closing a link and an application wait for each other); its applicants are names and
  emails. Screenings record a partner's recommendation and reasons. Each application has one
  decision, resting only on a screening of its own; a declined or conditional decision that
  rests on a screening has its adverse action notice (reasons, reporting agency, day given),
  checked at commit, and no other decision has one. All append-only. An applicant's withdrawal
  (migration 0070, `trust_application_withdrawals`, once, naming who recorded it) comes before
  a decline or a lease made of it; after it the application takes no screening, decision or
  offer, and none of its offers becomes a lease (each waits for a withdrawal under way).
  Screening criteria (migration 0089, the founder's review q085, `src/pms/api/screening_criteria.py`):
  a company's criteria (`trust_screening_criteria`: the income, as times the rent, approved and
  approved on conditions, and the criteria in words; append-only, the latest row holding, naming
  who; Company setup, area leasing), which the partner applies (`screening.Criteria`; without
  any, `screening.DEFAULT`, 3 and 2 times), each screening naming them (`criteria_id`), and the
  apply page shows every applicant in words. A decision against the recommendation of its
  application's latest screening says why (`override_reason`, a trigger; no other decision
  does), and the applicant's page marks it. The applicant's status page shows the adverse action
  notice (q080).
- Lease offers: a new lease for an approved (or conditionally approved) application at the unit
  it applied for, or the renewal of a lease at its unit, starting after it; the terms, the
  PMC's PDF (at most 5 MB) and its signers (names and emails). It is sent to sign once; a
  signature is recorded only for a sent offer's signer. Since migration 0097 (ADR 0008) an offer
  sent to sign here ('PMS e-sign') is signed only through a signer's link that still signs
  (`trust_signing_link_open`: made in the last 30 days, the offer neither void nor a lease, the
  signer not signed), after they agreed to sign electronically (`trust_signing_events`, the
  disclosures' words kept) and opened the lease, never after asking for paper through it; the
  signature (`trust_signature_evidence`: their name as on the offer, the lease's SHA-256, a drawn
  PNG of at most 100 KB if any, the address and browser, the database's own time) writes their
  `trust_signatures` row, which such an offer takes no other way. A void and a signature wait
  for each other. `trust_complete_lease_offer` makes it the lease once everyone has signed, once per offer
  and safe to retry, and an application or a lease takes one completed offer: a new lease's
  signers become its tenants; a renewal keeps the lease's tenants and ends it the day before.
  READ COMMITTED; all append-only. Since migration 0071 an offer may be kept as a draft (no
  signature request until staff send it), asks a security deposit (`security_deposit`; asked,
  not held: the lease's page, the tenant portal and the Dashboard say what its signed offer asked,
  what is held of it for its tenants and what is still to receive, until staff record it;
  `rent.deposits_asked`, the founder's review q036) and lists up to ten monthly fees or credits
  (`trust_lease_offer_charges`, written only before it is sent) that become the lease's recurring charges from its first day when it
  completes; staff void an offer that is not a lease yet (`trust_lease_offer_voids`, once,
  naming who and why), after which it is never sent, signed or completed (a void and a
  completion wait for each other), the tenant no longer sees it, and the expirations report
  leaves it out. The AI role reads none of it.
- Rent paid online (migration 0150, `src/pms/api/online_payments.py`, `src/pms/payments.py`,
  ADR 0009, `docs/law.md`): a tenant pays from their lease in the portal (Pay online) on the
  company's payments partner's page: its own Stripe account once an admin entered its keys in
  Company setup (migration 20261104000800, `src/pms/api/payment_keys.py`, the founder's review of
  11/03, item 4: `trust_payment_keys`, append-only, the latest holding, naming the admin; the
  secret key and the webhook's signing secret each sealed under `PMS_DATA_KEY`, only the last four
  and test or live ever shown; asked of Stripe before they are kept (a key it doesn't take, or an
  account with no webhook here, is refused) and Company setup says in words what Stripe says is
  wrong, asked at most every ten minutes, never on a fake-partner server: P-006, P-007; a report
  about its payment refused for its signature or the server's clock is kept once a day
  (`trust_payment_report_refusals`, migration 20261115000400), said there until one lands and
  emailed to its admins: P-010, P-011; its webhook `POST /api/payments/webhook/stripe/<company>`, which
  Company setup lists the events of (`payments.STRIPE_EVENTS`), records only its payments and
  takes every secret it used, so a payment started before a change still
  lands; keys that don't open on this server take no payment and never fall back; a live server,
  https at a host other than the machine itself, `deployment.is_live`, refuses Stripe's test keys,
  its own at start and a company's in Company setup, uses none kept from before, and books no
  report whose `livemode` isn't its keys' mode: P-048), else the
  server's (`PMS_PAYMENTS`: "stripe" with keys from the environment, `PMS_STRIPE_SECRET_KEY` and
  `PMS_STRIPE_WEBHOOK_SECRET`, serving only a server that holds one company, as they are one
  account paying out to one trust account; "fake" for development and CI, whose own page
  `/pay/fake#<id>` says what the bank did; none by default; `pms.payments.Resolver` picks per
  company and trust bank account, `for_bank`: keys, the company's or the server's, are one Stripe
  account paying out to one bank account, so with several operating accounts they take only the
  payments of the one an admin chose in Company setup, `trust_payment_key_banks`, migration
  20261116000600, P-034; the others none, "no stripe account"),
  by bank (ACH) only for now; the PMS never sees an account number. A company turns it on in
  Company setup and chooses who pays the partner's fee on a bank payment
  (`trust_payment_settings`: append-only, the latest holding, naming who; the company, from its
  fees in trust, or the tenant, shown before they pay; the founder, 2026-10-23), and a lease on a
  payment hold takes none. Nothing reaches the books until the partner reports the bank paid
  (`trust_online_payment_events`: paid with the partner's fee, failed, returned once paid, or
  expired when the tenant left the partner's page without paying, each kind once a payment; a
  return reported before paid is refused for now, 409, so the partner sends it again, and a failure
  reported once paid is a return, P-026; `POST /api/payments/webhook/stripe`, signed): then the payment is
  recorded as Receive payment records one (request id the payment's, method "online"), the
  tenant's fee goes to the company's fee account, the partner's fee leaves trust from that
  account once it holds it (never from an owner's), a return is a bounce and the tenant's fee
  goes back out; one the books take only after month-end closed its day goes in on the first
  day left open. What the books can't take yet waits on Banking (Online payments waiting): a
  payment paid during a hold (Accept past the hold), one whose property has several owner accounts
  and no shares (Record it, naming whose; such a lease takes none online), a return an owner can't cover (Try again),
  and what the company's fee account can't (Record the company's deposit, never more than what
  waits needs, two at once waiting for each other on the trust bank account, C-093; area rent),
  and a payment the partner has said nothing of for 14 days
  (`online_payments.NO_WORD_DAYS`; "no word", to look up with the partner; until then it counts as
  on its way, and one reported paid counts however old). Each posting has a key of its own (`metadata ->> 'key'`, indexed), so
  a partner reporting twice moves nothing twice. Once a company's day the nightly run asks the
  partner about each payment online (a tenant's, an autopay's once sent, an owner's) with no
  report `look_ups.LOOK_AFTER_DAYS` (7) to `LOOK_FOR_DAYS` (60) days after it started
  (`src/pms/look_ups.py`, C-090: Stripe's Checkout Session or PaymentIntent, `payments.LooksUp`,
  each set of the company's keys that opens here, then the server's) and records what it says
  through the same `apply` a report goes through; Receive payment refuses (409) a payment of the
  amount of one online to the lease the books don't hold yet (`rent.ONLINE_WAITING`, the lease's
  `online_waiting`) until staff say it is another (`not_a_duplicate`), and the panel asks first. The AI role reads these tables; it moves no money.
  While a tenant or owner can't pay online, the API says why as a word ("off", or "paused" on a
  payment hold), never in the server's words, and their Pay online and Add money show the
  company's How to pay us instead (Company setup, `/api/company/how-to-pay`, migration
  20261104000400, `trust_payment_instructions`: append-only, the latest holding, naming who; the AI
  role never reads it), else "Contact your property manager to pay."; Autopay isn't shown then,
  unless one is on to turn off.
- Owners pay in online (migration 20261102000150, `src/pms/api/owner_payments.py`, ADR 0009,
  `docs/law.md`, readiness q054): while the company takes payments online (the same switch,
  Tenants and owners may pay online), an owner adds money to one of their property accounts of a
  property not archived from the owner portal (Add money, `GET /api/payments/owner`,
  `POST /api/payments/owner/checkout`), the amount starting at what brings it back up to its
  reserve, on the same partner's page (the owner returns to `/pay/owner-done`). The processing fee
  is always the company's (the founder, 2026-11-02): nothing is added to what the owner pays, and
  the partner's fee leaves trust from the company's fee account once it holds it, never from the
  owner's money. Nothing reaches the books until the partner reports the bank paid
  (`trust_owner_online_payments`, `trust_owner_online_payment_events`: append-only, each kind
  once a payment, a trigger keeping them in order and the account an owner's property account):
  then it is the owner's contribution (`trust_record_owner_contribution`, key
  `owner-payment/<id>`, memo "Paid online by bank"), and a return comes back out of the owner's
  account through its cash; one the books take only after month-end closed its day goes in on the
  first day left open. What can't go in yet (a return the owner's account can't cover, a fee the
  company's account can't) waits on Banking with the tenants' payments, an owner's naming the
  owner, not a lease. A low-balance email to an owner who signs in says they may pay it online
  once the company takes payments online. The AI role reads these tables; it moves no money.
- Stripe Connect (migration 20261114000100, `docs/adr/0014-stripe-connect.md`, `src/pms/connect.py`,
  `src/pms/api/connect.py`, `src/pms/api/disputes.py`): on a server with a platform (`PMS_CONNECT`:
  "stripe" with `PMS_STRIPE_CONNECT_SECRET_KEY` and `PMS_STRIPE_CONNECT_WEBHOOK_SECRET` from the
  environment, never stored; "fake" for development and CI, refused over https; none by default) an
  admin connects a Stripe account of the company's own for each operating trust bank account
  (migration 20261116000600, the founder, 2026-11-15, P-034), from that account's page (Payments
  online; Company setup lists each), Connect Stripe: a Standard account by its controller
  properties, then Stripe's hosted onboarding, back to the bank account's page, which asks Stripe
  where it stands; `trust_connected_accounts`, the latest of each bank account holding, a row with
  none disconnecting it, an account one company's and one bank account's, ever (a company's one
  account from before was attached to its oldest operating account);
  `trust_connected_account_states`, the latest by Stripe's time. A payment (a tenant's, an
  autopay's, an owner's, a refund's) goes through the Stripe account of the trust bank account its
  money goes to (the lease's property's owners', the owner's account's), never another's (the
  trigger on `trust_connected_payments`, which names the bank account), and only while Stripe pays
  out to it (P-169): the payout bank's last four, as Stripe shows it (`external_accounts`; NOT
  VERIFIED a platform sees a Standard account's) or, where it never does, as an admin confirms it
  from the Stripe dashboard (`trust_connected_payout_banks`), against the trust account's own,
  kept on its page (`trust_bank_last_fours`; `trust_connected_payout_ok`), asked again on refresh,
  `account.updated` and each night; while they differ or either is unknown its payments take none
  ("payout bank doesn't match"), its page and Company setup say so and an admin's Dashboard lists it
  (`payout_banks`). Once Stripe says it takes charges and pays out there its payments go through it
  (`connect.ConnectResolver`; else the keys or the server's partner that pay out to it): a
  tenant pays by bank or card, an owner adds money by either, an autopay saves either, each a
  direct charge on the company's account (`Stripe-Account`) with Occupella's fee as its application
  fee (`platform_fee` on the payment; `PMS_CONNECT_FEE_ACH`, `PMS_CONNECT_FEE_CARD`:
  "percent,fixed,minimum", $0.50 unset, refused unless above what a payment costs the platform,
  `connect.cost`), so the money lands in the company's Stripe balance and pays out to its trust
  account, never through Occupella's. What Stripe keeps, its fee and Occupella's together, leaves
  the books from the company's fee account, never an owner's. A tenant pays a bank fee by
  `ach_fee_payer` and a card fee only where the company chose it (`trust_card_fee_settings`), the
  property's state allows a surcharge, not on autopay, at most 3% or the state's cap, by credit card
  only (`connect.card_fee_terms`); an owner never pays one. A card payment is $10,000.00 at most. A
  dispute is a return with its dispute fee from the company's fee account, and one won puts the
  payment back (`trust_connect_disputes`), as through a company's own keys or the server's (P-027). The platform's one webhook (`POST
  /api/payments/connect/webhook`) maps each report's `account` to its company (404 for none),
  books nothing from another account or the other mode, and a live server refuses the platform's
  test key. Disconnecting stops the autopays saved at the account ('account changed', emailed).
  `trust_connected_payments` names the account each payment started on. A dispute for part of a
  payment, through Connect or keys alike, takes back only its part (`payments.disputed_part`, the
  return's `returned_amount`; rent.take_back, the NSF fee charged), and the Dashboard lists it
  until it closes (`part_disputes`; P-167). All append-only; the AI role reads the card fee choice
  and the disputes, never an account, its state or which a payment used.
- Refunds (migration 20261116000100, `src/pms/api/refunds.py`, the founder, 2026-11-15: refunds
  happen in Occupella, never in Stripe's dashboard): staff refund a payment online, all or part,
  never more than is left (`POST /api/payments/refunds`: a lease's payment's ⋯ menu and its
  ledger line, `pages/RefundForm.tsx`; an owner's Financials, Paid in online), confirming the
  amount; the partner the payment went through refunds it (`payments.Refunds`: Stripe's POST
  /v1/refunds on its PaymentIntent under a retry key from the request id, through Connect on its
  account with `refund_application_fee=false`, Occupella keeping its fee as Stripe keeps its own;
  the fake partners at once). `trust_refunds` (the request, naming who, the disburse role and the
  account's signers, never more with the others not failed and what came back than was paid) and
  `trust_refund_outcomes` (succeeded or failed, once): the books move only once it succeeded, by
  its report (refund.*, charge.refunded; a refund made in Stripe's dashboard is recorded the same
  way, naming nobody, P-028) or the nightly look-up, once, under 'refund/<id>': through the cash
  that took it, the payment's prepaid rent first, then what it paid of the lease's charges, the
  most recent first or those staff chose (`rent.take_back`, the matches reversed, so they are
  owed again), then its prepaid rent used since; the tenant's processing fee last, from the
  company's fee account; no NSF fee. An owner short is refused in words unless staff had the
  company cover it; an owner's own payment comes back out of their account, never covered
  (P-061). What the books can't take yet waits on Banking (`refund`, `refund fee`); one, or a part
  return, of more than they still hold of the payment (its prepaid rent given back at move-out)
  is kept, moves nothing and waits saying so (`books_hold`; staff get a 409 in words, P-181).
  The receipt, the tenant ledger (a line 'refund') and the tenant's email (`payment_refund`,
  while the server sends email) say so. Append-only, audited; the AI role reads both tables.
- Autopay (migration 0151, `src/pms/autopay.py`, `src/pms/api/autopay.py`, ADR 0009): a tenant
  sets up autopay of a lease from the portal (Autopay), a fixed amount each month or the balance
  due up to an amount they set (`trust_autopay`), and saves the bank account it pays from on the
  partner's page (`trust_autopay_accounts`: the partner's references and a label, never a number;
  the fake partner's `/pay/fake-save#<id>`). From the first rent due day on or after the company's
  day it is saved (migration 20261106120000: an evening's save on a due day pays it), the nightly run (and an admin's Run rent now) starts its payment once per due date, as a payment
  online with an id made from the autopay and the date, or records why none (a payment hold on
  the due date, nothing owed, payments online off) (`trust_autopay_runs`); a balance autopay pays
  what is open by the due date less what is on its way from payments online not yet in the books.
  Once that commits, each payment goes to the partner (`trust_autopay_submissions`), which finds
  one it took before under the same id rather than take two; one it can't take now is tried at
  the next run, for three days, and none is sent once something was reported of it or its autopay
  stopped: it is checked, sent and recorded under the autopay's advisory lock, which a stop takes
  too, so a stop under way keeps it from being sent and one that comes while it is with the
  partner waits until it is recorded (C-081). One never sent is given up at the next run a day after that, or once its autopay
  stopped: marked expired (`pms-not-sent`), so it is no longer on its way, and the tenant is
  emailed (`autopay_not_sent`); a report that the bank paid it still counts. While the server
  sends email, the tenant is emailed of each payment before the bank is debited. It stops (`trust_autopay_stops`, once) when the tenant or
  staff turn it off (Lease page, Autopay; area rent, naming who), when a new one replaces it, and
  by itself, with an email, when the lease ended, the tenant left it, or two payments in a row
  didn't go through, came back or were given up before the partner took them; and (migration
  20261113000200, P-065, the founder's call) when the company's partner now acts for another
  account than the one its bank account was saved at (`trust_autopay_account_homes`, noted when
  the partner reports it saved, else the first night after; `payments.KnowsAccount`, Stripe's
  GET /v1/account once per keys), checked each night and on Run rent now before any payment
  starts (`src/pms/autopay_homes.py`; the Dashboard lists them for 30 days, `autopays_moved`).
  A stop by itself names nobody, even in Run rent now. The AI role never reads the saved accounts (`AI_NEVER_READS`).
  An online payment, autopay's or by hand, waits for staff during a payment hold even when it
  would all be prepaid rent.
- Rent work (`src/pms/api/rent.py`): a tenant's payment recorded by staff pays the owner's
  account no more than the lease owes, matched to what is open of its charges rent first
  (`trust_open_charges`, so a credit counts), and the rest is
  the first tenant's prepaid rent; prepaid rent is used the same way. Each record carries a
  request id the page makes (its key in `trust_post_transfers`), so sending it again records
  nothing new; so do a charge and a recurring charge staff enter (migration 20261106110000,
  `trust_charges.request_id` and `trust_recurring_charges.request_id`, once per PMC, read under
  the request id's lock: the same id again returns what it made, and with another charge is
  refused; C-025, C-026); a payment like one already recorded to the lease under another request id (the
  same amount, day and way, and check number where both give one) is refused, 409, under the
  lease's lock, until staff say it is another (`not_a_duplicate`, which Receive payment asks
  first; H-008). The page lists each payment as it came in (its whole amount, prepaid rent
  included), and a bounce moves back what the payment moved, reverses its matches and charges
  the property's NSF fee, once (`cover_shortfall`: the company first covers what the owner's
  account is short, above). A
  lease's rent work takes an advisory lock on the lease, before it reads the lease's tenants and
  owners, so a departure or a share change waited for counts (C-014). The PMS records what the bank did;
  it sends no money. A payment came by check, cashier's check, money order, EFT or cash. Each has
  a receipt (`src/pms/api/receipts.py`): a PDF saying who paid, for which home, when, how much and
  how, what it paid of each charge, what was held as prepaid rent and, once it bounced, that it
  came back, with the company's name and address; staff print it from the lease's Ledger tab and
  the tenant downloads their own in the portal (another's reads as not found).
- Payment files (migration 0118, `src/pms/api/payment_files.py`, the founder's review q035; Rentals,
  Payment files at `/payment-files`): a bank's or lockbox's CSV file of the tenants' payments it
  received (Date, Amount, and each line's Unit, with its Property when units share a name, or its
  Payer; Reference and Method if given), shown line by line before it comes in, and brought in
  once per PMC by its SHA-256 (`trust_payment_files`, all its lines at commit). A line naming one
  lease in effect on its day is recorded to it through `rent.record_payment`, its request id from
  the line's own id; one naming none or several, looking recorded already (that lease, day and
  amount) or refused by the books (a hold, a closed period, an owner's account to choose) waits
  with why (`trust_payment_file_lines.note`). Staff record a waiting line to a lease they find,
  past a hold if they say, or skip it with why (Skip): `trust_payment_file_postings` (checked at
  commit to be a tenant payment of the line's amount and day to its lease) or
  `trust_payment_file_skips`, once per line and never both. Append-only; area rent.
- Bills and owners' money (`src/pms/api/payables.py`): staff enter, approve, pay (all or a part,
  by check with its number or ACH, with a receipt) and void bills, ask an owner for what a Short
  bill needs, run recurring bills, record owner draws and contributions, and take management and
  leasing fees, each through its `trust_*` write path. What the owners page shows as available
  is what a draw of everything takes: the balance less the reserve, the unpaid bills, which
  it counts as `trust_unpaid_bills` does (the app may not call it), and what is owed back to the
  company. Draws and contributions
  carry a request id the page makes, so a retry pays nothing twice; Pay owners keys each draw by
  its run and account. How a payout left trust (`trust_payout_methods`, migration 0068: check or
  EFT, once per owner draw or bill paid of the PMC, append-only) describes money already moved.
- Bank statements (migration 0032): a trust bank account's statements, imported from CSV or
  OFX, follow one another day after day and balance after balance from 0 (a first statement's
  opening balance is a line of its own), each with all its lines, and a file goes in once.
  `trust_match_bank_lines` matches lines to transfers that moved the account's cash by the same
  total; a line or a transfer is in at most one match not undone (`trust_unmatch_bank_lines`),
  and neither changes a period already approved. `trust_report_bank_reconciliation` shows a
  day's end; `trust_prepare_bank_reconciliation` prepares a period only when no line up to it is
  missing from the books. All append-only. Since migration 20261116000410 (P-130) Import statement
  asks first, saying what the file brings in (`POST /api/reconcile/statements/preview`), and staff
  remove the latest statement, imported by mistake, from its row's menu with why
  (`trust_bank_statement_removals`, `/api/reconcile/statements/<id>/remove`), while none of its
  lines is matched and no approved reconciliation covers it: the statement trigger, matching, the
  worksheet, preparing and approving read only the statements kept, and its file may come in
  again (a file kept once, checked by the trigger). The three-way reconciliation report adds what had
  not cleared by a period's last day to its statement balance and lists it, from that day's
  bank reconciliation (migration 0050); without an imported statement of that day it says so.
  Bank deposits (migration 0078, `src/pms/api/bank_deposits.py`, the account's Deposits tab):
  what staff take to the bank together. Each item is a transfer that brought money into the
  deposit's account by its day (a payment's whole, prepaid rent too), in at most one deposit,
  checked by a trigger; append-only, naming who recorded it. A deposit moves no money; it has a
  slip (PDF), and at month-end auto-match pairs its one bank line with all of it (and ticking one
  of its transfers ticks the deposit). Bill payments (migration 0152, `src/pms/api/reconcile.py`):
  importing a statement, and Match the sure ones, match a bank line by itself to the bill payments
  recorded with its check number (from its reference, or "check 1234" in its description) when
  they come to exactly its amount, were paid no later than a week after it and no other line
  carries that number; the audit log names who imported it. Anything less certain is a suggestion
  on the month-end tab (`/api/reconcile/<bank>/bill-suggestions`): a line of a recorded payment's
  amount within 31 days, or a withdrawal of exactly what is left of a bill ready to pay, which
  staff confirm (area bills) to match it or to record the bill paid on the line's day.
- History before the switch (migration 0107, the founder's review q129): the old system's past
  lines come over at Settings, Import as history, a CSV file of tenants', owners' or vendors' at a
  time (`trust_history_files`, once per SHA-256, and `trust_history_lines`: each one person's, of
  the file's kind, never dated after it came in; append-only). A tenant who left before the switch
  is added to hold theirs. History is never posted: it moves no money, charges nothing and is in
  no report or balance; the books still start at the cutover. Staff read it newest first under
  Before the switch on a tenant's Leases tab, an owner's Statements tab and a vendor's Bills tab
  (`GET /api/history`, `src/pms/api/history.py`). The AI role reads it as it reads the ledger.
- Switching (migration 0033): after a trust bank account's opening balances, the checks and
  deposits the bank had not cleared at the cutover are carried over (`trust_cutover_items`, the
  cash each moved in the old books, issued by the cutover) until a staff member signs off the
  tie-out (`trust_report_cutover`), which freezes them. `trust_match_cutover_opening` then
  matches the first statement's balance brought forward to the opening balances less those
  items; each item clears once, by a later bank line, only after that, and the opening match is
  not undone while one is cleared. A statement starts no earlier than its account's cutover.
  The vendors' bills the old system had not paid come over from a CSV file as ordinary bills
  with their old references and dates, once, so draws hold them back from the first day; one
  over the owner's limit keeps the old system's approval or waits for the owner
  (`src/pms/api/switching.py`, `docs/law.md`). A charge carried over goes on the lease the file's
  Tenant column names, else rent on the lease in effect on its due day, and a fee only when one
  lease's people could owe it (`switching.lease_owing`): never a guess. The portal reads a file as UTF-8, else as
  Windows-1252, which Excel on Windows saves "CSV" in (`frontend/src/fileText.ts`, also for bank
  statements and payment files), and a file with a letter that didn't read is refused with its line.
- Staff roles (migration 0034): admin (changes roles; invites and disables staff logins),
  approve (approves a reconciliation, signs off a cutover, posts a journal entry) and disburse
  (pays a bill, an owner draw). The database refuses those writes to a named staff member
  without the role; one that names nobody is not held to them. Roles are append-only grants and
  revocations (`trust_staff_roles`): only an admin changes one, a change changes something, and
  a PMC keeps an admin, one whose login isn't disabled (migration 20261105000600; with none left,
  `make-admin` names a new one). One staff member prepares month-end and another who holds approve approves it
  (`trust_approve_bank_reconciliation` takes the preparation), on the figures prepared; the app
  can't call `trust_approve_reconciliation` itself. On upgrade every staff member holds every
  role.
- Trust account signers (migration 0060, `docs/law.md`): an admin names a trust bank account's
  broker, and the broker authorizes its signers in writing (`trust_account_signers`, append-only,
  the latest row per account and staff member holding), each licensed or bonded to a day. Once
  an account has its broker on file, a payout from it (draw, bill paid, deposit returned, fees
  taken out, a journal entry taking cash out) by a named staff member who isn't its broker or a
  signer, or whose bond ran out, is refused; an account with none keeps the roles alone. One
  broker per account (the change trigger, under the account's lock), signers only while it has
  one (at commit). Staff see and change it at `/settings/staff` (`src/pms/api/signers.py`); the
  Dashboard lists accounts without a broker and bonds running out.
- Custom roles (migration 0057): an admin names roles, each allowing areas of the work (rent,
  bills, owners' money, budgets, journal, month-end, switching, setup, move-out, documents,
  leasing, maintenance, who can sign in), and gives them to staff (`trust_custom_roles`,
  `trust_custom_role_areas`, `trust_staff_custom_roles`; append-only, latest row holding, only
  an admin changing them). `trust_staff_may` says whether a staff member may change an area:
  always with no custom role, else when one of theirs allows it. The API asks on every staff
  write (`AREA_PATHS` in `src/pms/api/deps.py`; a test checks every staff write is some
  area's or an admin's own); reads stay open, so every staff member still sees every page.
  The three roles above are unchanged.
- Move-out (migration 0035): once a lease has ended, `trust_return_deposit` returns its
  tenants' deposits once per lease (same request key again returns the same): what the lease owes
  (`trust_lease_owed`), or all the deposits if less, is kept for the owner's account and matched
  to what is open of its charges rent first, the cash moving to the owner's trust bank account;
  the rest goes back to each tenant from the security-deposit account. A tenant still on another lease keeps
  their deposit with it. It takes the disburse role. `trust_report_deposit_return` is the
  itemized statement for the tenants. READ COMMITTED; append-only. Since migration
  20261115000240 (M-072) the tenants' prepaid rent pays what is owed first, and what is left
  of it goes back with the deposits (`prepaid_used`, `prepaid_returned`). Since migration 0120 (q040,
  q039, `docs/law.md`) each lease past its last day shows the day its deposit is due back, 14 days
  after it, 10 while it owes nothing of what was charged by the tenth day (the strictest found, a
  later fee never moving a missed deadline, D-128; Move-outs and the Dashboard), staff keep
  receipts for the fees a deposit keeps (`trust_deduction_receipts`: a lease document linked to
  one of its fees, once, append-only, naming who), and each tenant's statement is a letter to
  their forwarding address (their contact mailing address) carrying the receipts and the lease's
  move-out photos (`src/pms/deposit_statement.py`, pypdf), downloaded by staff or the tenant and
  emailed (`deposit_statement`, its PDF made when sent; again after a receipt comes in).
  Since migration 20261116000300 (the founder, 11/15, D-129; `src/pms/deposit_deadline.py`,
  `src/pms/api/commercial.py`) a property is residential or commercial from a day
  (`trust_property_uses`, its page, area setup; residential with none), a lease commercial when
  its property is on its last day. A commercial lease's deposit is due back its own return days
  after its last day (`trust_lease_deposit_return_days`, set in Add lease or on its page; none on
  file keeps the strictest rule and says so); a residential lease's 14 or 10 days count from the
  day its tenants left: the earliest of its last day, the day staff enter at Move-out's end
  (`trust_lease_vacate_days`, within the lease, not after today) and the latest notice's day of a
  tenant still on it, once past. Move-outs, the Dashboard and the statement say how it counted.
  All append-only, naming who; the AI role reads them.
- Deposit interest (migration 0122, q041, `docs/law.md`): a property's yearly rate on its deposits
  from a day (`trust_deposit_interest_terms`, as late fee terms; 0 earns none; set on its page,
  `POST /api/setup/deposit-interest`). Each day's deposit earns the day's rate over the days in its
  year, to the cent per deposit (`trust_deposit_interest_due`), each day of a deposit account paid once
  whichever lease pays it (migration 20261105000800: a tenant on two leases, a renewal). `trust_pay_deposit_interest` pays a
  lease's interest from the day after its last payment through a day gone by, once per request key:
  as a credit against the rent (a lease in effect; no money moves) or added to the deposits from
  the owner's account (its owners' by their shares) with its cash, taking the disburse role; none
  after the deposit's return or once its tenants moved to another lease. Payments and their lines
  (`trust_deposit_interest_payments`, `trust_deposit_interest_lines`) are append-only; the AI role
  reads them and `trust_report_deposit_interest` (run as the owner, so the AI calls no helper).
  Staff pay it from the lease's ⋯ menu (`src/pms/api/deposit_interest.py`,
  `pages/DepositInterestForm.tsx`). Added to a deposit, the cash and accrual income statements
  count it when it moved as an expense of its own, `expense: security deposit interest`, on
  Schedule E's line 19 (migration 0125); as a credit, it is less rent.
- Property groups (migration 0065, ADR 0006): a PMC's named sets of its properties, a name once
  per PMC whatever its case. A group is renamed, never deleted; a property joins or leaves it by
  a row of `trust_property_group_members` (append-only, the latest for a group and property
  holding, naming who did it, `trust_group_properties` reading it), and each row changes
  something. They move no money; the AI role reads them.
- Rent posts by itself (migration 0067, ADR 0006, `src/pms/nightly.py`): every night each PMC's
  rent and recurring charges for the month (due on its first day, or on a lease's own due day
  once it comes; migration 0081), the late fees of rents past
  their grace as of the day, the recurring bills due, with their owners' emails, and the recurring
  work orders due (migration 0085), the owners' draws on the company's draw day (prepared, not
  paid; migration 0153), and, for a company that turns it on in Company setup
  (`trust_prepaid_rent_settings`, migration 0117: append-only, the latest row holding, naming who
  changed it; `/api/rent/prepaid/automatic`, area rent; off by default), each lease's tenants'
  prepaid rent for what it owes, as Use prepaid rent does, once a day per lease, leaving a lease on
  a payment hold or whose owner's account staff choose (`rent.use_prepaid_by_itself`; Run rent now
  too). Rent and late
  fees go through `trust_run_rent`, which records the run (`trust_rent_runs`, append-only, naming
  nobody); an admin runs it by hand from the rent roll (Run rent now, never for rent or late fees
  after the company's today, D-026), and a named staff member
  without admin is refused. Each part charges once per date, so a run again charges nothing new.
  A night after the company's last run fell in an earlier month first runs each month since as its
  last night would have (`nightly.catch_up`, twelve months at most; D-016, H-089).
  Each company's run is for its own day (its time zone, below): the API runs every company at
  start, then looks a minute past each hour and runs each company whose day has begun since (just
  after its midnight), unless `PMS_NIGHTLY` is "off" (e2e turns it off); `python -m pms.nightly`
  runs every company once, each for its day, one run at a time across servers (an advisory lock:
  another leaves the work to it). It moves no trust money but a company's monthly
  management fees and tenants' prepaid rent, once it turns them on (migrations 0082 and 0117),
  inside trust.
- Notes (migration 0066, ADR 0006): what staff write about a property, unit, lease, tenant, owner
  or vendor of the PMC (`trust_notes`, exactly one of them, append-only, naming who wrote it; a
  correction is a new note), on its Notes tab (`src/pms/api/notes.py`). They move no money, and
  the AI role never reads them (`AI_NEVER_READS`).
- Notice templates (migration 0119, `src/pms/api/notice_templates.py`, `src/pms/notice_letters.py`,
  the founder's review q095): the company's own notices at Settings, Notice templates
  (`/settings/notices`), in its own words with blanks the PMS fills from a lease
  (`notice_letters.FIELDS`: {{tenant_names}}, {{balance_due}}, {{notice_date}}...; any other blank
  is refused). A template keeps its versions (`trust_notice_template_versions`, the latest holding,
  a name once among the company's templates not removed, whatever its case) and is removed once
  (`trust_notice_template_removals`). A lease's Files tab writes a notice from one, dated a day
  staff pick, read filled in first and kept as made (`trust_notices`: its title, letterhead and
  text, so its PDF reads the same every time). The PMS writes no notice text and checks no
  state's notice period or wording. Append-only, area documents; the AI role reads the templates
  but never a notice. Since migration 0121 (the founder's request of 2026-10-22) a template is for
  a notice or a lease to sign from when it is made (`trust_notice_templates.used_for`): a lease
  template's blanks are `notice_letters.LEASE_FIELDS` ({{tenant_names}}, {{guarantor_names}},
  {{security_deposit}}, {{monthly_charges}}...), filled from a draft lease's terms into the PDF it
  sends for signing ("none" where there is nothing), and `trust_lease_offer_templates` keeps the
  version an offer came from, once; a notice comes only from a notice template, an offer only from
  a lease template (a trigger checks both).
- Archiving (migrations 0063 and 0064, ADR 0005; vendors since migration 0110, the founder's
  review q131): nothing in a PMC is deleted; a property, unit, tenant, owner or vendor is archived
  instead, a row in `trust_archivals` (append-only, the latest for a record holding,
  `trust_is_archived` reading it), naming who did it. It is refused while anything is open on it:
  a lease in effect or to come (of a unit, of a property's units, or with the tenant on it), money
  held (a property's owners', an owner's, a tenant's prepaid rent or deposit, money set aside for a
  vendor), a bill neither paid nor declined (a property's, an owner's or a vendor's), and for a
  vendor a work order last assigned to them still open or a recurring bill or job of theirs
  running through today. Bringing one back is always allowed. An archived one leaves its list
  (and search) unless staff ask for archived ones, an archived vendor leaves the vendor pickers
  too, an archived unit is marked on its property's page, and each keeps its history; it moves no
  money.
- Contact details (migration 0064, ADR 0005): a tenant's, owner's or vendor's email, phone, other
  phone and mailing address (whole or none), in `trust_contacts`: append-only, the latest row
  for a person holding, naming who recorded it; saving the same details again writes nothing.
  Staff see and change them on the person's page (`src/pms/api/directory.py`) and on Vendors.
  A tenant changes their own in the portal (migration 0099, `GET`/`POST /api/tenant/contact`,
  `components/ContactCard.tsx`'s `MyContactCard`): a row marked `by_person`, naming no staff
  member, and the tenant's page says when the tenant changed them; their sign-in email stays.
  The AI role never reads them (`AI_NEVER_READS`), so the audit log hides their rows from it, and
  no report prints them.
- Documents (migration 0036): a vendor's W-9, a bill's receipt, a lease's move-out photo, an
  owner's document or a work order's photo (`trust_documents`, each kind about its one kind of
  record of the PMC; work order photos since migration 0072; a maintenance request's photos since
  migration 0084), or since migration 0074 a
  property's, unit's, tenant's, lease's or vendor's document, a
  PDF, JPEG or PNG of at most 5 MB. Its bytes sit apart (`trust_document_files`, checked at
  insert against the type's first bytes, the size and SHA-256 its row says, and there at
  commit): never audited and never read by `trust_ai_agent`. A removal is a row
  (`trust_document_removals`); nothing is deleted. The PMS reads nothing out of a file, but a PDF a
  tenant or an applicant sends is read for what runs or opens by itself (a script, a launch, a form
  that submits, an attachment) and refused with it (`documents.scripted`, F-010). An
  owner downloads their own owner documents in the portal, and since q046 the files about the
  properties they hold an account for and those properties' units, and the receipts of their
  accounts' bills (`OWNER_SEES` in `src/pms/api/documents.py`), each named with what it is about. The company's logo is a document too
  (`company_logo`, migration 0075: a PNG or JPEG about no one record, the latest not removed
  holding), kept by `src/pms/api/company.py` and in no list of files.
- A company's status (migration 20261105000100, `python -m pms.admin status <pmc> <status> <reason>`):
  the server's operator, never its staff, sets it (`trust_company_statuses`: append-only, the
  latest holding, with a reason, naming nobody; `trust_pmc_status`, active by default). Suspended:
  nobody signs in (`accounts.CompanyNotActive`, 403, the same answer whatever the password),
  open sessions and API keys stop answering and no password reset is sent, while the nightly run
  goes on so the books stay whole; closed: the same, and the nightly run stops. Active again
  undoes either; nothing is deleted. The AI role reads it.
- The company (migration 0075, ADR 0006): its name is `trust_pmcs.display_name`, which staff
  rename; its mailing address (whole or none) and the late fee and NSF fee terms a property added
  from then on starts with, from its first day, are `trust_company_profiles`
  (append-only, the latest row holding, naming who recorded it; saving the same again writes
  nothing). A default changes no property already there. The AI role never reads it. Since
  migration 0210 a profile row also holds the company's own terms of use and privacy notice as
  https links (the founder, 11/03: the words are the company's and its lawyer's, never the PMS's),
  shown on the portals' company card, the apply page and the signing page (`components/LegalLinks.tsx`).
- A company's day (migration 20261104000900, the founder's review of 11/03, item 13): the date in
  its time zone, America/New_York until staff pick another US zone or UTC in Company setup (the
  profile's `time_zone`; `trust_pmc_time_zone`, `trust_pmc_day`, `src/pms/days.py`). Every zone
  allowed is at or behind UTC, so its day is never after UTC's. It is "today" for the company's
  money and pages: a payment staff record or the payments partner reports paid, a bill, a fee, a
  move-out notice, the nightly run, and the portal's default dates (`/api/me` gives the zone;
  `companyDay` in `money.ts`). The books already date money by its day (a transfer's `event_at` is
  that day at 00:00 UTC) and reports read days, so rent paid at 9 pm Eastern on October 31 is on
  October's statement. The tests' companies keep UTC's day (`make_pmc`, `frontend/e2e/seed.py`,
  `src/testSetup.ts`), as they count days in UTC.
- Vendor payments: `trust_report_vendor_payments` lists what each vendor was paid through
  `trust_pay_bill` in a calendar year (UTC), for 1099 preparation. It files nothing and holds no
  tax IDs. Since migration 0113 (q060) it is the 1099 summary: a vendor whose latest profile marks
  them for a 1099 and was paid the IRS's threshold or more (600.00 through 2025, 2000.00 from
  2026; the inflation adjustment from 2027 is not known to it, and its line says so) is on it and
  in its total, one paid less is under the threshold, one with no profile is listed apart (no
  1099 setting), and those marked for none are one line. What the old system paid a vendor in the cutover's year
  before it (`trust_vendor_payments_carried_over`, migration 0038, once per vendor and year; a
  January 1 cutover carries over the year before) is added to the vendor's year, on a line of
  its own.
- Lease expirations (migration 0046): `trust_report_lease_expirations` lists the leases whose
  last day is the as-of day or one of the 90 after it, in groups of 0-30, 31-60 and 61-90 days
  left, each with its renewal status as of the end of the day (UTC): none, drafted, sent,
  signed or renewed. It runs as the owner so the AI role, which never reads lease offers, gets
  that status word and nothing else of them (founder decision, 2026-10-13). Staff download it
  from Reports.
- Owner year-end (migration 0039): `trust_report_owner_year_end` sums each of an owner's
  property accounts over a calendar year (UTC): opening balance, collected from tenants
  (payments matched to charges, less bounces), management and leasing fees, bills set aside,
  draws, contributions, interest added to security deposits (migration 20261025000200,
  "security deposit interest"), anything else, closing balance; then across the owner's
  properties, and the year's 1099-MISC rents (everything collected from tenants). It files
  nothing, holds no tax IDs and applies no threshold. Owners read and download it in the portal
  (`/api/owner/year-end`), with the year's whole statement.
- Expense accounts and the income statement (migration 0052): a PMC's expense accounts
  (`trust_expense_accounts`, a name once per PMC) each sit on an expense line of Schedule E
  (5 to 19; `SCHEDULE_E` in `src/pms/api/setup.py` holds the labels the report uses). A bill's
  latest row in `trust_bill_expense_accounts` is its account (a correction is a new row); lines
  naming that row (`trust_bill_splits`, migration 0069: each account once, coming to the bill at
  commit) split it across several instead. A recurring bill's latest goes on each month
  `trust_enter_recurring_bills` enters. It describes
  money already moved and moves none. `trust_report_income_statement` sums an owner's property
  accounts over days (UTC), cash basis: collected from tenants (as the year-end counts it) by
  what each charge is (rent, recurring charges, late fees, NSF fees, other; a lease end's
  adjustment is what it adjusts), management fees (line 11), leasing fees (line 8), bills set
  aside by expense account (a split bill by its lines; those in none on no line), net income,
  then by Schedule E line; with no owner, every owner's, each property account named by its
  property and owner (migration 0112, q108; Reports, Income statement, all owners:
  `trust_report_income_statement_all_owners`). It
  files nothing. Charge types (migration 0100, the founder's review q133): a company's own kinds
  of fee (`trust_charge_types`: a name once per PMC whatever its case, none of the statement's
  income lines; append-only, naming who added it; Settings, Chart of accounts), which a fee, once
  or every month, may name (`charge_type_id`, never a credit's); the statement counts what was
  collected on each type on a line of its own after the other income (a rent run's charge under
  its recurring charge's type), and the budget beside it counts that line as income. Owners read and download a year's in the portal (`/api/owner/income-statement`);
  staff download any owner's from the owners page.
- Chart of accounts (migrations 20261106000205 to 20261106000230, the founder's pass of 11/05;
  `src/pms/api/chart.py`, `pages/ChartOfAccountsPage.tsx`, area setup): every account of a
  company's chart has a code of our own numbering, four digits, once among its codes today
  (`trust_account_codes`: append-only, the latest holding, naming who; `trust_account_codes_of`).
  1000 trust bank cash; 2000 owner funds, 2100 tenant security deposits, 2110 pet and 2120 key
  deposits, 2150 owner-held deposits (a memo, never in trust), 2200 prepaid rent, 2250 unapplied
  cash, 2300 vendor payables, 2400 the company's fees held in trust; no equity (3000s); 4000 rent,
  4010 concessions (a contra to rent), 4100 recurring charges, 4200 late fees, 4300 NSF fees, 4400
  other charges, charge types from 4501; 5000 bills in no expense account, then a block of a
  hundred per Schedule E line (5000 + 100 x the line: 5800 leasing fees, 6100 management fees,
  6900 security deposit interest), each expense account from the block's next code (6401... for
  repairs). The second pass's three lines came in migration 20261106000243 (no code is kept for
  later now; no new kind of fee is named Concessions). Each control account (`trust_chart_lines`) is one code per kind;
  a charge type or an expense account takes the next free code as it is added (a trigger). A
  code changes no posting. Staff give any account another code (`POST /api/setup/codes`, in its
  section's range), and rename or archive an expense account or a charge type
  (`trust_expense_account_names`, `trust_charge_type_names`, `..._archivals`: append-only, the
  latest holding, naming who; a name once among the names today, whatever its case): an expense
  account only while no bill neither paid in full nor declined is in it (its latest row or that
  row's split lines) and no recurring bill running through today enters in it, a charge type only
  while no monthly charge of it runs; an archived one takes nothing new, keeps its history and its
  past lines, and comes back any time. Reports, pickers and pages print names today. A charge
  type says who keeps its fees (`trust_charge_type_payees`, the owner unless the company says;
  `trust_charge_payee`: its type's payee as it was when the fee was charged, so a change counts
  for fees charged from then on): Receive payment, payment files, payments online, autopay and
  prepaid rent used (`rent.split`) pay a fee the company keeps into its fee account in the trust
  bank account that holds the owner's money, and a bounce takes it back
  (`trust_apply_payment`, `trust_charge_nsf_fee` allow it). The owner's cash statement, year-end
  and management fee count what reached the owner's account, so never the company's part; the
  accrual statement leaves company-kept fees out. Since migration 20261107000100 a deposit kept
  at move-out (`trust_return_deposit`) pays a company-kept fee into the company's fee account too,
  the owner balance sheet leaves such a fee out of what tenants owe the owner, and a lease end's
  credit on one comes off that fee first, as a waiver does, never the owner's rent
  (`trust_open_charges` and the reports that write it out). What it can't take off a fee already
  paid the company gives back (migration 20261116000220, docs/edge-cases.md M-153, GitHub issue
  #1): `trust_end_lease` calls `trust_give_back_company_fees`, which moves it from the fee account
  the fee was paid into to the tenant's prepaid rent there (the tenant staying on the lease first,
  on the company's day; `trust_company_fee_givebacks`, `trust_company_fees_owed_back`), so the
  owner's rent stays whole and move-out uses or returns it (M-072). A fee account that no longer
  holds it all gives none: its credit comes off the rent as before until the lease's page has
  staff give it back (`/api/rent/leases/<id>/company-fees-back`, area rent), the company's own
  deposit of what is short going in first, never more: the books record only money in the bank.
  What was given back is paid out of the credit, as a bounce puts a payment back: the open
  charges, what a lease owes, the delinquency, owner balance sheet and rent roll count it, and
  the tenant ledger shows it ("fee given back"). The AI role reads the table. Twelve starting kinds of fee
  (migration 20261106000225: the company keeps the resident benefit package and the lease
  initiation, renewal, lease change and admin fees; the owner the rest) and 49 starting expense
  accounts. `trust_report_chart_of_accounts` lists the chart (as the owner, so the AI calls no
  helper) and is the page's CSV.
- Unapplied cash (migration 20261106000240, `src/pms/api/unapplied.py`, Banking's Unapplied cash
  card, area rent): money that came into an operating trust bank account and can't be matched yet
  is posted from its cash into that account's unapplied cash account (`trust_ledger_accounts.kind`
  'unapplied_cash', one per trust bank account, operating only, holding nobody's), under a key of
  its own, with who it seems to be from, how, the day and a memo (`trust_unapplied_receipts`,
  naming who). The tie-out counts it as everything held. Staff apply it, all or part, to a lease
  (`trust_unapplied_applications`: a payment `rent.record_payment` posts from the unapplied account
  as Receive payment does, rent first, the rest prepaid rent, its tenants emailed its receipt; it
  never bounces from the lease) or refund it (`trust_refund_unapplied_cash`: out through the cash,
  a payout taking disburse and the account's signers, `trust_unapplied_refunds`) or, when it was
  an owner's money, record it as their contribution to one of their property accounts in the same
  trust bank account (`trust_contribute_unapplied_cash`, migration 20261116000210, GitHub issue
  #21: from the unapplied account into theirs, an owner contribution of its own kind,
  `trust_owner_contributions` and `trust_unapplied_contributions`; `POST
  /api/payables/contributions/unapplied/<receipt>`, area owners, as Record contribution: it raises
  what may be drawn out to the owner and pays no tenant's charge; no disburse, nothing leaves
  trust), never past what is left (`trust_unapplied_left`), each safe to retry, the three waiting
  for each other on the receipt's lock (`unapplied.lock_receipt`). `trust_approve_bank_reconciliation` refuses
  while any is held in the account, and the three-way reconciliation shows it as "of which
  unapplied cash" after the beneficiary ledgers. Append-only, audited; the AI role reads them.
- Deposits the owner holds (migration 20261106000241, `src/pms/api/owner_held.py`): a tenant's
  security, pet or key deposit the owner keeps outside trust, recorded from the lease's ⋯ menu
  (`trust_owner_held_deposits`: once per lease, tenant and kind, its amount and the day it was held
  from, naming who; area rent) and, once the lease's last day is set, what the owner returned and
  kept of it, together what was held, once (`trust_owner_held_deposit_outcomes`, from Move-outs,
  area move-out). No money moves and no ledger account holds it: the lease's Summary shows it
  beside what trust holds, the tenant ledger (and the lease's Ledger tab, kind "memo") and the
  owner's statement as memo lines that change no balance, and Move-outs says "Held by owner: $X —
  the owner returns it". `trust_return_deposit` knows nothing of it. Append-only; the AI role reads
  them.
- Concessions (migration 20261106000242): a credit marked a concession, once
  (`trust_charges.concession`) or every month (`trust_recurring_charges.concession`, each month's
  credit then one), only a credit, from Enter charge and a monthly credit. The accrual income
  statement counts concessions (and a lease end's adjustment of a monthly one) on a line of their
  own, "income: concessions", right after rent on Schedule E's line 3; the owner's statement lists
  those given in its period on a memo line after the closing balance (migration 20261106000243).
  They move no money; rent first takes them off the rent as any credit.
- Accrual basis (migration 0104, the founder's review q115): `trust_report_income_statement_accrual`
  is the income statement's lines counting what was charged in the days (a credit as less, a lease
  end's adjustment or a waiver as what it changes, a credit on its own as rent, a housing
  authority's part as rent) and bills on their dates with any markup, never declined ones, each at
  the owner's share on the day; `trust_report_owner_balance_sheet` holds each property account's
  money in trust at a day's end, what tenants (as the delinquency report counts it) and housing
  authorities owe it, the bills not yet set aside, and the owner's equity. Both on Reports, read
  only, and the AI runs them.
- Journal entries (migration 0053): a correction between a PMC's ledger accounts that no other
  write path makes. A staff member proposes one (`trust_propose_journal_entry`: a day no later
  than the company's today, what it corrects, 1 to 20 lines of whole cents between accounts of the
  PMC, and the page's request id, migration 20261106110100: the same request again returns the
  entry, with another entry it is refused; C-065, M-135); another who holds approve posts it
  (`trust_post_journal_entry`: once, on its day or later, its lines as ledger transfers dated its
  day, and the same call again returns them), never whoever proposed it; anyone declines it, with
  why, before it is posted. Posting keeps every trust rule above or moves nothing, and no line
  moves unapplied cash (migration 20261115000210, M-154). Every step names a staff
  member (the command line can't take one); entries, lines and decisions are append-only, and the
  AI only reads them. Entries waiting show on the Dashboard.
- More reports (migration 0054), each read only and on Reports: the balance
  sheet (`trust_report_balance_sheet`: each trust bank account's cash by the books against what
  it holds by kind, at a day's end), cash flow (`trust_report_cash_flow`: each one's cash over
  days, every move of it in or out once, by what it was), vacancy (units with no lease in
  effect, since when; never leased, since it was added to the PMS, a line saying so: migration
  0114, q084), work orders (status and vendor as of a day,
  days open, billed), and directories of tenants, owners and vendors (names and what they are
  to the company on a day; contact details stay out of reports).
- Budgets (migration 0055): a month's budget of an owner's property account on one of the
  income statement's lines (each income class, the management and leasing fees, an expense
  account, bills in none; `trust_budgets`, append-only, a line's latest row counting). Staff
  set a property's lines month by month at `/budgets` (`src/pms/api/budgets.py`), every line in
  one save, all or none (a line's total typed in spreads over its months to the cent); a month
  left as it was writes nothing. `trust_report_budget_vs_actual` lays an owner's
  budget for the months that start within some days beside their income statement. A budget
  moves no money.
- Unit details (migration 0124, the founder's regroup of 10/22): a unit's bedrooms, bathrooms (in
  halves), square feet and market rent, in `trust_unit_details` (append-only, the latest row
  holding, naming who recorded it; the same again writes nothing, and an empty save clears them),
  kept on the unit's page (area setup) and brought over by a units file when switching. Its
  property's page, the rent roll and Listings show its size and market rent; the public vacancy
  page shows its size, never its market rent; the vacancy report has them as recorded by the end
  of its day (UTC). They decide nothing and move no money; a tax credit unit's bedrooms stay its
  designation's. The AI role reads them.
- Vendor profiles (migration 0073, ADR 0006): a vendor's trade, whether they are a 1099 vendor
  and how they are paid (check or EFT), in `trust_vendor_profiles` (append-only, the latest row
  holding, naming who recorded it; the same again writes nothing). No tax ID is kept: it stays on
  the W-9. A profile moves no money; whether a vendor gets a 1099 decides only whether the 1099
  summary lists them (migration 0113). The AI role reads it.
- Tax IDs (migration 0155, ADR 0010, part F, `src/pms/api/tax_ids.py`): an owner's or vendor's
  EIN or SSN, sealed by the app under `PMS_DATA_KEY` (`src/pms/sealed.py`, its row's id bound in)
  with only its last four in the clear (`trust_tax_ids`, append-only, the latest holding). Every
  staff member sees the last four; only an admin sees one whole, by Reveal or in the year's 1099
  export (`GET /api/tax-ids/1099`, amounts as the vendor payments report and the owner year-end
  count them), each time a row of `trust_tax_id_reveals` naming them, which the database refuses
  for anyone else. Never in a path, a log or another export.
- A lease's people (migration 0080, `docs/law.md`): a tenant leaves a lease others stay on, once,
  from a day within it (`trust_remove_lease_tenant`, writing `trust_lease_departures`, naming
  who recorded it); the last tenant can't (the lease ends instead), nor anyone once its deposit
  was returned. Their deposit moves, all of it, inside the security-deposit account to a tenant
  who stays, or stays under their name until the lease's deposit is returned; one on another
  lease still keeps it with that lease. A tenant who left gets no reminder or late notice, files
  nothing more under the lease in the portal (they read it only up to their day: its ledger,
  charges, payments, files, notices, requests, renewals and announcements after it read as not
  there, their own receipts and deposit staying; U-100), holds no prepaid rent a
  payment brings, and a renewal leaves them out. Others living there (`trust_lease_occupants`),
  pets and assistance animals (`trust_lease_pets`: no pet rent, fee or deposit for an assistance
  animal), vehicles (`trust_lease_vehicles`) and guarantors (`trust_lease_guarantors`) are kept on
  the lease's Tenants tab (`src/pms/api/household.py`, area setup) and taken off by a row of
  `trust_lease_household_removals`, once; all append-only, and the AI role reads none of them. A
  lease offer's signer is a tenant or a guarantor (`trust_lease_offer_signers.role`): guarantors
  sign and become the lease's guarantors, never tenants, and an offer needs a tenant. A
  property's lease-break fee terms (`trust_lease_break_fees`: a flat fee and months of rent, from
  a day) are those in force on a lease's first day; `POST /api/move-out/{id}/end` charges the fee
  (due on the new last day) only when staff ask and the lease ends before its end date, once a
  lease: it reads the lease under the lock `trust_end_lease` takes, so the same end sent again
  charges nothing more, and another end with the fee is refused (C-133). Any lease
  is ended from its page's ⋯ menu, and Move-outs lists an ending lease with no deposit for 90 days.
- Moving to another unit (migration 0091, `docs/law.md`, the founder's review q010 and q042):
  `trust_transfer_lease` ends a lease the day before a move and opens one at another unit of the
  PMC, maybe another owner's property, for the tenants staying on it, who become that property's
  tenants (a tenant is one record, with one login, wherever they rent); once per lease
  (`trust_lease_transfers`, append-only, naming who, the old lease's owner's account and the day
  the tenants agreed in writing that their deposits stay held, needed when they hold one). It
  refuses a lease on a payment hold, one whose deposit was returned, one a tenant left with a
  deposit under their name, and a move to another property while another lease of a tenant runs.
  Deposits stay held, as they are the tenants'; their prepaid rent first pays what the old lease
  owes, and the rest moves with its cash to the new property's owner's trust bank account when it
  keeps its owners' money in one. What the old lease still owes stays its owner's: the new lease's
  payments (`src/pms/api/rent.py`) pay what each lease it came from owes first, oldest first (the
  rent of every one before any of their other charges), into the account each move names
  (`trust_lease_moved_from`), and `trust_return_deposit` keeps it the same way, each lease's for
  its own owner; a lease moved from has no return of its own and leaves
  Move-outs. A renewal carries what the lease it renews owes the same way, into the property's
  owners' accounts (`trust_lease_carried_from`, migration 20261115000230, M-073), and the lease
  it renews has no return of its own and leaves Move-outs. The lease page's ⋯ menu has Move to another unit (`POST /api/move-out/<id>/transfer`,
  area move-out); a lease shows what it carries and where its tenants went.
- Deposit kinds (migration 0092, `docs/law.md`, the founder's review q043): a tenant's pet or key
  deposit is held in a deposit account of its own beside their security deposit
  (`trust_ledger_accounts.deposit_kind`, NULL for the security deposit; one of each kind per tenant
  and trust bank account, always in the security-deposit one), opened by
  `trust_open_deposit_account`. Staff pick the kind on Record deposit (`POST /api/rent/deposits`,
  `kind`), and the security-deposit account when the company has more than one (q036,
  `bank_account_id`); a pet deposit is refused for a tenant whose only animals are assistance animals. The
  lease shows each kind (`tenants[].deposits`), the register and the return's statement name it,
  a leaving tenant's deposits move to the staying tenant's of the same kind, and
  `trust_return_deposit` keeps from each tenant's security deposit first, then key, then pet.
- Closing a year (migration 0106, the founder's review q116, the founder's call on 10/21: lock it
  all): `trust_close_year` closes a year that has ended, once (the same call again returns it), by
  a named staff member who holds approve, when every trust bank account the year touched is
  approved through its December 31 (at least one is), no journal entry dated in it or before waits
  and no later year is closed (`trust_year_closes`, append-only, naming who). From then on no
  charge, housing authority's charge or bill is dated in it or before (`trust_refuse_closed_year`,
  which takes the PMC FOR SHARE for a day before this year, as a close takes it FOR NO KEY UPDATE),
  so a late fix is dated in the open year; nothing reopens a year. Staff close it from Banking,
  Year close (`src/pms/api/year_close.py`, area month-end), which lists each account's month-end.
- A tenant at two properties (migration 0105, the founder's review q009): a tenant is a record at
  one property, holding its own deposits and prepaid rent. Someone renting at another property too
  gets a record there linked to their first (`trust_tenant_links`: append-only, naming who; a
  record joins a person only while linked to nothing, nobody's first, signing in to nothing, and at
  a property where the person has no record), made from the tenant's page, Other properties
  (`POST /api/tenants/<id>/elsewhere`, the same name and contact details; or `/same-person` for a
  record there already). Money and leases stay each record's own. Only a record linked to nothing
  takes a portal login; `trust_tenant_records` gives a person's records, and the tenant portal,
  receipts, calendar, renewals and emails read every one of them (a request or a policy filed
  under a lease is the record on it). The AI role reads the links. A link made to the wrong person
  is taken back once (Not the same person in the tenant's row menu,
  `POST /api/tenants/<id>/not-same-person`, `trust_tenant_unlinks`, migration 20261106100100,
  append-only, naming who; U-099): the record is its own person again, never linked again itself,
  and the autopays set up under it stop in the same transaction.
- Vendor insurance and inspections (migration 0058): a vendor's policies
  (`trust_vendor_insurance`: coverage, carrier, number, the days it runs, a limit; a renewal is
  a new policy), and a lease's move-in and move-out inspections (`trust_inspections`, their
  rooms in `trust_inspection_items`, each room once whatever its case, in one of five
  conditions). All append-only and naming who recorded them. `trust_report_vendor_insurance`
  gives each vendor's coverage on a day: of the policies started by then, the one that expires
  last, standing current, expiring within 30 days or expired (a vendor with none: no insurance
  on file); the vendors page and the Dashboard read it. `trust_report_inspection` lays a lease's latest
  inspection of each kind side by side, each room's change marked. Neither moves money.

## Run the checks

You need Python 3.11, a throwaway Postgres 16 with trust auth (no password), and dbmate 2.36.0
on `PATH` (CI pins the same version).

```sh
docker run --rm -d -p 5432:5432 -e POSTGRES_HOST_AUTH_METHOD=trust postgres:16
export DATABASE_URL="postgres://postgres@localhost:5432/pms?sslmode=disable"
python3.11 -m venv .venv && . .venv/bin/activate && pip install -r requirements-dev.txt

scripts/check.sh      # before every push: every PR check that can run here; commit first
```

The email tests also need Mailpit (`go install github.com/axllent/mailpit@v1.31.6`, or `MAILPIT`
naming it); without it `check.sh` lists them as NOT RUN.

`check.sh` lists what it couldn't run here (CodeQL, dependency review, the self-host image) as
NOT RUN. Run on Postgres built from `ci/postgres-coverage.Dockerfile`, it adds the PL/pgSQL lint
and the coverage gates; on plain Postgres those are NOT RUN too. One check at a time:

```sh
ruff check . && ruff format --check . && mypy   # ci: lint, format, typecheck
pytest                                          # every test; fresh database, no skips
HYPOTHESIS_PROFILE=nightly pytest tests/properties   # property tests, nightly depth
python -m tools.check_upgrade --base origin/main     # migrations upgrade a database with money
python -m tools.check_synthetic_data                 # no real-looking personal or bank data
(cd frontend && npm ci && npm run typecheck && npm run lint && npm run knip && npm test && npm run build)   # the portal
```

Mutation testing and the rest: `docs/CI.md`. On Windows (or anywhere with Docker and Node),
`scripts/simulate.ps1` plays every browser test against a fresh synthetic company in Edge, Firefox
and Chromium, in UTC, Los Angeles and Kiritimati time, and says what failed (CONTRIBUTING.md, "Simulate
people using it").
