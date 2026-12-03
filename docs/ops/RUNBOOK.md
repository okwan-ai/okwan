# Okwan runbook

For whoever is on call. It assumes no knowledge of the code. Each failure
the monitor detects has a section here with the same name as the link in
the incident issue. Each section says what the failure looks like, what
to check, and what to do, in that order.

**Ground rules, every time:**

- Okwan is read-only towards every payment rail. Nothing in this runbook
  moves money, and no fix ever needs to.
- Never paste a key, password, master key or connection string into an
  issue, a chat, a ticket or a screenshot. If one was pasted, treat it as
  leaked ([A key or password leaked](#a-key-or-password-leaked)).
- Never read a customer's stored credentials to debug. Nothing here
  needs them.
- Write what you did in the incident issue as you go. The next person
  starts from your notes.

## Who answers

| Tier | Who | Does | Needs access to |
|---|---|---|---|
| 1. First response | **Okwan Support**, the assistant in the dashboard ([Support assistant](#support-assistant)) | Answers in real time from the docs and a read-only look at the customer's own account: connections, tests, runs, keys, plan. Escalates by email anything it cannot settle, and anything about security or money at once | The customer's own account, read-only, through the API's guard |
| 2. On call | Felix Marwuko (`@Marwuko`) until a second engineer is named | Every section here: restarts, rollbacks, operator commands | Render (deploy), Neon (console), Vercel, the Okwan Codespace |
| 3. Owner | Felix Marwuko | Code changes, security incidents, master key, anything this runbook does not cover | Everything |

The monitor assigns each incident issue to the GitHub user in the
repository variable `OKWAN_ONCALL` (default `Marwuko`). Change that
variable when the rota changes; nothing else has to change. Support
escalations go to `OKWAN_SUPPORT_ESCALATION_TO` on the Render `okwan`
service, and every one is listed by `python -m okwan_vault support list`
whether or not the mail went out. Read that list daily: a line marked
`NOT MAILED` is a customer still waiting.

**Severity and proposed response targets.** These are proposals. They
are not in any contract until the owner signs one that states them.

| Severity | Means | Acknowledge | Update the customer |
|---|---|---|---|
| SEV1 | Suspected cross-tenant exposure, a leaked secret, or the API down for everyone | 1 hour, any day | Every 2 hours until resolved |
| SEV2 | One surface down or degraded for everyone (signup, MCP, dashboard, one rail) | 4 business hours | Daily |
| SEV3 | One customer affected (their credentials, their plan, their key) | 1 business day | When resolved |

## Where things run

| Part | Where | Health |
|---|---|---|
| API and hosted MCP (`api.okwan.ai`, `/mcp/`) | Render service `okwan` (Docker, Oregon, one instance) | `https://api.okwan.ai/healthz` |
| Dashboard (`app.okwan.ai`) | Render service `okwan-dashboard` (Node) | `https://app.okwan.ai/` |
| Site (`okwan.ai`) | Vercel project `okwan`, static | `https://okwan.ai/` |
| Vault database | Neon Postgres | Neon console; the API's `/healthz` says `"vault": "postgres"` |
| Verification mail | Resend | Resend dashboard, *Emails* |
| DNS for okwan.ai | Vercel (domain bought there) | Vercel, *Domains* |

Status pages for the dependencies: Render, Neon, Vercel, Resend, and the
rails (Stripe, Shopify, PayPal, Paystack).

Operator commands (`python -m okwan_vault …`) run in the Okwan Codespace,
where `OKWAN_VAULT_DATABASE_URL` and `OKWAN_VAULT_MASTER_KEY` are already
set as Codespaces secrets. Run `python -m okwan_vault` with no arguments
to list them.

## Failures the monitor detects

### API down

*Looks like:* `/healthz` unreachable or not 200. Customers see timeouts or
errors from every route.

1. Render → `okwan` → *Events*. Is a deploy failing or the service
   restarting in a loop? Open *Logs* for the last start.
2. If the last deploy started it: [Roll back a deploy](#roll-back-a-deploy).
3. If the logs show the store refusing to start, go to
   [Startup refused](#startup-refused).
4. If the logs show the master key missing ("OKWAN_VAULT_MASTER_KEY"), the
   environment lost it: Render → `okwan` → *Environment*. Do **not**
   generate a new one: a new key cannot open anything stored. Restore the
   original from where the owner keeps it, or escalate to Tier 3.
5. If Render itself is down (status page), there is nothing to fix on our
   side: post in the incident issue and update customers.

### Vault unreachable

*Looks like:* `/healthz` answers 503, "vault unreachable".

1. Neon console: is the project's compute running? A suspended compute
   wakes on the next query; give it a minute and rerun the monitor
   (*Actions → monitor → Run workflow*).
2. Neon status page. If Neon is down, wait and update customers.
3. If the connection string changed (password reset in Neon, branch
   renamed), update `OKWAN_VAULT_DATABASE_URL` on the Render `okwan`
   service and redeploy. The value is never pasted anywhere else.

### In-memory vault

*Looks like:* `/healthz` answers 200 but `"vault": "memory"`.

The API is running without its database, on an empty in-memory store.
Every customer's key is refused and nothing is saved. Render → `okwan` →
*Environment*: `OKWAN_VAULT_DATABASE_URL` is missing. Restore it and
redeploy. SEV1 while it lasts.

### Wrong build

*Looks like:* `/healthz` reports a different number of connectors than the
code on `main` registers.

The monitor counts the `import okwan_<name>.connector` lines in
`apps/api/okwan_api/main.py`, which is how the API registers a connector,
so adding or removing one needs no monitor change. For 20 minutes after a
commit to `main`, a different count reads as that commit still deploying
and passes. Past that, the running build is not `main`: check the Render
deploy log for a failed or stuck deploy and redeploy, or, if the build
itself fails to register a connector, [roll back a deploy](#roll-back-a-deploy).
`OKWAN_MONITOR_CONNECTORS` in the monitor workflow pins a number when one
must be forced.

### Slow

*Looks like:* `/healthz` took more than 5 seconds.

Usually a cold database (see [Vault unreachable](#vault-unreachable),
step 1) or a Render instance under load. If it is still slow after three
runs, check Render → `okwan` → *Metrics* for CPU and memory. One worker
serves every request; a sustained spike there is a Tier 3 question.

### Dashboard down

*Looks like:* `app.okwan.ai` unreachable or answering 4xx/5xx.

1. Render → `okwan-dashboard` → *Events* and *Logs*.
2. If the API is also down, fix that first: the dashboard depends on it.
3. If only the dashboard's last deploy broke it,
   [roll it back](#roll-back-a-deploy).
4. `OKWAN_API_URL` on the dashboard must be `https://api.okwan.ai`, and
   `OKWAN_DASHBOARD_SECRET` must match the API's (Render generates it
   once and shares it; it is never typed).

### Site down

*Looks like:* `okwan.ai` unreachable or answering 4xx/5xx.

Vercel → project `okwan` → *Deployments*. Promote the last good
deployment (*⋯ → Promote*). If the domain shows a configuration error,
Vercel → *Domains*. The site holds no customer data; this is SEV2 at most.

### MCP

*Looks like:* the MCP handshake at `api.okwan.ai/mcp/` fails while
`/healthz` is fine.

The API is up but the hosted MCP's session manager is not answering.
Render → `okwan` → *Logs*, search for `mcp`. Restarting the service from
its Render page usually clears a stuck session manager; if it fails again
after a restart, roll back the last deploy.

### MCP host

*Looks like:* the handshake answers 421, invalid host.

DNS-rebinding protection refused the host name. `OKWAN_ALLOWED_HOSTS` on
the Render `okwan` service must list every host the API answers on:
`api.okwan.ai,okwan.onrender.com`. If clients broke right after it was
set, remove the variable and redeploy (protection off) and tell Tier 3.

### Monitor key

*Looks like:* the authenticated check answers 401.

The monitor's own key (`OKWAN_MONITOR_KEY`, a GitHub Actions secret) was
revoked or the monitor tenant deleted. Issue a new one for the monitor
tenant (see [Monitoring](#monitoring)) and replace the secret. Customers
are not affected by this check failing alone.

### Quota

*Looks like:* 402 "monthly request limit reached". For the monitor, its
tenant is over plan; for a customer, theirs is.

`python -m okwan_vault plan show <tenant_id>` prints plan, limit and
month-to-date use. Raising a customer's plan is a commercial decision
(Tier 3): `python -m okwan_vault plan set <root_tenant_id> <plan>`. Only a
root tenant has a plan; a merchant uses its account's.

### TLS

*Looks like:* a certificate expires in 14 days or fewer, or the TLS
handshake fails.

Render (api, app) and Vercel (site) renew certificates themselves. A
renewal that is stuck almost always means the DNS record moved: Vercel →
*Domains* → `okwan.ai` records must still point `api` and `app` at
Render, and Render → service → *Settings → Custom Domains* must show the
domain verified. Re-verify there.

## Failures customers report

### Startup refused

*Looks like:* the API will not start. The log says `IsolationUnavailable`,
or "cannot create or join the okwan_tenant role".

The API refuses to serve when the database cannot keep tenants apart.
That refusal is deliberate: do not work around it.

- "role okwan_tenant does not exist" or "cannot create or join": the
  database role the API runs tenant queries as is missing. In the Neon
  SQL editor, as the project owner, run the two statements the log's
  HINT prints (`CREATE ROLE okwan_tenant NOLOGIN NOINHERIT;` and a
  `GRANT` to the API's login role), then restart the service.
- "must be NOSUPERUSER NOBYPASSRLS NOLOGIN": someone changed the role.
  Tier 3; treat as a possible security incident.
- "row-level security is off for: …": someone disabled the protection
  on a table. Tier 3, SEV1: restart once (the migration turns it back
  on); whatever the result, escalate.

### Signup answers 503

"signup is not open yet". Either is the cause, on the Render `okwan`
service:

- `OKWAN_SIGNUP_OPEN` is not `true`. That is deliberate until the privacy
  policy and terms are published; opening signup is the owner's call.
- The API has no mailer: `RESEND_API_KEY` or `OKWAN_MAIL_FROM` is missing.

If both are set and mail still does not arrive, Resend → *Domains*: the
sending domain (`mail.okwan.ai`) must be verified, with click and open
tracking off and TLS enforced.

### File imports *(Tier 1)*

**Imports are open in production** since 7 November 2026: the owner set
`OKWAN_IMPORTS_OPEN=true` on the Render `okwan` service once the privacy
policy described imported files (importer step 6). **An upload answering
503** "file imports are not open yet" therefore means the variable is gone
or not `true` on that service (a new service, a changed environment group):
put it back. Listing and deleting files work either way.

**Sample files.** `docs/samples/imports/` holds a week of a café's
processor batches, card transactions and bank statement (CSV and OFX), the
mapping each needs and what the checks find in them. Use them to demo the
importer, to reproduce a customer's question without their file, or to show
a dealer the export shape that works.

**A customer says a file was refused.** The refusal says why, and it is
one of:

- *422, a card number*: some cell holds 12 to 19 digits that a card network
  issues and that pass the Luhn check. The message names the row and the
  column, never the number, and nothing from the file was kept. The
  customer removes the column or masks it to the last four digits. Do not
  ask them to send the file to us.
- *400, the file*: not CSV, XLSX or OFX (an older `.xls` must be saved as
  `.xlsx`), larger than 8 MB or 50,000 rows, or two columns with one name.
- *400, the mapping*: `detail.problems` lists every field that does not fit
  and, for rows that cannot be read, up to ten rows by number. Setting
  `skip_invalid_rows` skips them instead and lists them on the file's record.
- *409*: the same file is already imported for that kind; `existing_id`
  names it. Delete it first to import it again.

**In the dashboard.** A merchant's *Files* tab lists its imported files
and saved mappings, each deletable; *Import a file* reads the file in the
browser, shows its columns and first rows, starts the mapping from the
column names (or a saved mapping), and imports it. A 503 there reads
"File imports aren't open for this workspace yet".

**Reading them back.** Imported rows are the `files` connector:
`POST /v1/files/{settlement_batches|settlement_transactions|bank_deposits|delivery_lines|delivery_payouts}/list`,
the SQL tables `files.*`, and the reconciliations that read them:
`batches_deposits` (batches against deposits), `square_payouts_deposits`,
`clover_payments_settlements`, `delivery_payout_lines`,
`delivery_payouts_deposits` and `avatax_collected_filed` (REST,
`recon.<name>`, `okwan_reconcile`).

**Delivery platforms.** DoorDash, Uber Eats and Grubhub reports import as
*Delivery orders* (the transaction or payment-details report) and
*Delivery payouts* (the payout report); `docs/samples/imports/delivery/`
has a mapping for DoorDash and Uber Eats. A customer asking about one:

- *A payout "is not its lines"*: the payout differs from the sum of the
  lines carrying its payout id. An instant (Fast Pay) fee explains its own
  gap when the payout report's fee column is mapped. Otherwise the lines
  imported may not be the whole week (a transactions report cut at a date),
  or the platform withheld something its report does not itemise: the
  customer asks the platform, quoting the payout id.
- *A payout "never reached the bank"*: no deposit naming DoorDash, Uber or
  Grubhub (or Seamless) with its amount, on its payout date or up to three
  business days after. Check that the statement covers those days and that
  the bank's text names the platform. A deposit from a platform with no
  payout means a payout report not imported yet.
- *Commission or error charges look high*: `files.delivery_lines` keeps every
  deduction apart, with `commission_rate_bps` and `withheld_minor` on each
  line. The query in the samples README lists orders above a plan's rate.
  The contracted rate itself is not stored yet (§10 item 35).

**Sales tax.** A merchant imports its returns as *Tax returns* (one row per
jurisdiction per period; `docs/samples/imports/tax/` has a mapping) and
connects Avalara AvaTax. `avatax_collected_filed` compares each return with
the tax AvaTax committed for that state over the return's days. A customer
asking about one:

- *A return "does not match"*: the return reported more or less tax than
  AvaTax committed for its state and days. A correction to an earlier
  period, when the return's adjustment column is mapped, explains its own
  gap. Otherwise the customer's filing service or accountant compares the
  return with AvaTax's liability report for the period; Okwan reports the
  difference and never says what is owed.
- *Sales "in no return's period"*: a month between two imported returns had
  none imported, or a state has committed sales and no return at all. Sales
  after the latest return are waiting, not findings.
- *A return "with nothing behind it"*: it reported tax and AvaTax committed
  none for that state and period, often sales taxed outside AvaTax. A listing
(`GET /v1/reconciliations`, `okwan_list_reconciliations`) says, per source,
how many files cover which days, so "not runnable" with files of one kind
only means the other kind has not been uploaded yet.

**Retention.** Each file and its rows expire 13 months after upload. Reads
skip an expired file at once; the API deletes every tenant's expired
files hourly (a warning "import sweep failed" in the logs means it will
retry next hour). A stored result of a check that read a merchant's files
quotes them (references, amounts, dates), so it goes with them: deleting
a file, or a file expiring, deletes that merchant's stored results of
every file-based check in the same step, and the Files tab goes back to
"run the check". Results of checks that read no file stay. A check that
was still reading when its file was deleted stores nothing: its answer
carries `run_id: null`, the log says "run of … not kept … a file it read
is gone" at info level, and the tab tells the person to run it again. A
result kept in memory for SQL to reuse is dropped the same way. The API
tells the store which checks read files; the command below does not know
them, so it takes results that carry the mark and leaves any stored by a
release from before the mark to the API's own sweep, every ten minutes. To delete
expired files now:

```bash
python -m okwan_vault imports sweep
```

### A customer's connection test fails *(Tier 1)*

The dashboard's *Test* on a connection, or a 401 or 403 from a connector
route whose message comes from the rail rather than Okwan, means the
customer's own credential at that rail is wrong, expired or missing a
permission. Okwan cannot fix it. Ask the customer to create a new
credential at the rail (Stripe restricted key, Shopify token with
`read_orders` and `read_all_orders`, PayPal client id and secret, Square
access token with `PAYMENTS_READ`, `PAYOUTS_READ`, `ORDERS_READ` and
`MERCHANT_PROFILE_READ`, Clover merchant API token with read permission
on Merchant, Orders and Payments, Avalara account ID and license key) and
save it in the dashboard under
*Settings*. Never ask them to send it to you. A Square 401 with a token
that looks right is most often `environment` set to the other one: a
production token needs `production`, a sandbox token `sandbox`. The same
holds for Clover, plus two Clover-only causes: a `merchant_id` that is not
the merchant the token was made for (Clover answers both as a bare 401),
and an *emulator* token from the developer dashboard's Test Merchants key
icon, which is for Clover's Android emulator and never works on the REST
API. The right token comes from the merchant dashboard: *Settings*, *View
all settings*, *API tokens*, *Create new token*. Avalara takes the account
ID and a license key (*Settings*, *License and API keys* in AvaTax, or
*Integrations*, *License key and client secrets* on app.avalara.com), the
company code and `production` or `sandbox` (a free trial is
`production`). A new license key takes a few minutes to start working, so
a 401 right after creating one clears itself; a trial account allows about
six requests a minute, and Okwan waits out its 429s.

### A rail is down *(Tier 1)*

Errors from one connector only, with the rail's own status (5xx, or
"upstream"). Check the rail's status page. Nothing to fix on our side;
tell the customer and close when the rail recovers.

### Rate limited *(Tier 1)*

429 with `Retry-After`. Sign-in allows 10 tries per address and 20 per IP
every 15 minutes; signup and the connection test have their own limits.
Wait out `Retry-After`. Limits reset when the API restarts, but do not
restart for this.

### An access alert

The API mails the account, with a copy to `OKWAN_SUPPORT_ESCALATION_TO`,
when an API key reads from a network it has not used in 30 days (once the
key has a day of history), or reads at least 100 times in an hour and more
than three times its busiest hour of the week before. Render's log has one
line per alert, `access alert <kind> on <tenant> (<alert id>)`, never the
address. SEV3 while the customer recognises it; SEV2 once they do not,
and then "A key or password leaked" below.

1. What the key read: the customer opens *Settings → Access log* in the
   dashboard (90 days, by merchant), or reads
   `GET /v1/tenants/<tenant>/access?days=90` with their session or a key. Every read is there (time, key prefix,
   address, network, surface, route) with the alerts. The operator copy of
   the mail has the address, network and route of the read that alerted.
2. The customer does not recognise the network: they revoke the key
   (dashboard *Settings*, keys; or `python -m okwan_vault key revoke <key_id>`)
   and issue a new one. The rows from that network are the scope of what
   was read.
3. Expected alerts: a deployment moving to a new host or provider alerts
   once for its new network. A volume alert repeats at most once a day per
   key. Dashboard sessions never alert.
4. Rows are kept 90 days and alerts 400; save what an incident needs
   before then. The address is Cloudflare's header, which a request sent
   straight to `okwan.onrender.com` can set itself
   ([known-gaps.md](../audit/known-gaps.md) G17).

### Open items read with an API key

Any API key, a read-only one included, reads the open items of its tenant
and those below it: `GET /v1/exceptions`, the SQL table
`exceptions.open_items` (through `POST /v1/query` and `okwan_query`), and
the MCP tool `okwan_open_items` (`okwan_api/open_items.py`). They read
stored results, never a rail, and decide nothing: deciding stays in the
dashboard and on admin routes. Reads are not metered; each is in the access
log (`rest:exceptions`, `rest:query`/`mcp:query` naming
`exceptions.open_items`, `mcp:open_items`), and an account, its merchants'
keys included, may read 30 times a minute across the three, one read at a
time (429 past that, saying which). One read covers 20,000 items or 2,000
merchants at most and says how many merchants it left out
(`merchants_not_read`); reading one merchant by `merchant` covers the rest.
`not_kept` counts findings a check found beyond the 1,000 its result keeps.

### Webhooks

An account adds an address in Settings › Webhooks, or with `POST
/v1/webhooks` (an admin key or a dashboard session), and gets its signing
secret once. Okwan then POSTs an
event there for each open item that opens, ages, clears, closes or opens
again (`okwan_api/webhooks.py`); a round runs every five seconds in the API
process. What to look at when a customer says events stopped:

1. Settings › Webhooks, or `GET /v1/webhooks` as the account: `enabled`,
   `failing_since`, `last_ok_at`, `pending`. An address that failed every delivery for three
   days is off (`disabled_why`) and the account was mailed; `POST
   /v1/webhooks/{id}/enable` turns it back on. What was made while it was
   off is at `GET /v1/events` (30 days), not re-sent.
2. `GET /v1/events` shows each delivery: `state`, `attempts`,
   `last_status`, `next_at`. A 4xx is the receiver refusing that event
   (often a signature check over a re-serialised body: verify the raw
   bytes); a 5xx, 408, 429 or no answer holds the address's whole queue
   until the next try.
3. *Send a test* in Settings › Webhooks (`POST /v1/webhooks/{id}/test`)
   sends a signed ping now, to an address that is off too, and says what came
   back. "refused" means the host resolves to an address that is not
   public (an IPv6 form of a private IPv4 address included): Okwan does not
   send there, whatever the customer says, and `OKWAN_EGRESS_ALLOW`, the
   database connector's exceptions, does not apply to webhooks.
4. The log names an address by its id (`webhook … turned off`); nothing
   of an event is logged.

### API versions

Every answer under `/v1/` says which version answered in its
`Okwan-Version` header (`okwan_api/versions.py`): the one in effect on the
day the request named (the newest version on or before it), else the
account's (`tenants.api_version`, the newest when the account was made; a
merchant has its account's; an account made with `tenant create` is
stamped with the day it was made), else the newest. A webhook address is
on its account's version unless it was added with another
(`webhook_endpoints.api_version`, in `GET /v1/webhooks`). When a customer
says a release broke their integration:

1. Ask for the `Okwan-Version` header of a failing answer. If it is not
   the version their code was written for, their code sends another one
   in the header, or the account is on another version than they think.
2. `400` "Okwan-Version names no version" is a header that is not a day,
   a day before the first version, or two different values: the list is
   in the API reference under Versions.
3. If the version is theirs and the shape still changed, the release
   changed that version: a bug. Fix it with a `Change` (below), never by
   asking the customer to move.

**Releasing a version**, only for a change that would break code written
against the one before (a field renamed or removed, a type or a meaning
changed, an event's body reshaped); an addition needs none:

1. Make the change in the code as the newest shape.
2. Add a `Version` at the end of `VERSIONS` in
   `packages/core/okwan_core/versions.py`, dated the day it ships, with one
   `Change` per break: what it is, each route (`"GET /v1/…"`) and event
   type it alters, and `back`, which turns the new shape into the old one.
   `tests/test_versions.py` checks the list and that every route and event
   named exists; add a test that an account on the version before is still
   answered in its old shape.
3. A version reshapes what a route answers, never who may call it, what it
   checks or what it may read: a `back` that would put back something
   removed for safety is not written; that change reaches every version.
4. Say what changed in the version's `what`: the reference lists every
   version with it.
5. Moving the dashboard to it is a later release: `API_VERSION` in
   `apps/dashboard/lib/api.ts`, with the change that reads the new shape,
   once the API that has the version is live. Rolling the API back past a
   version the dashboard names does not lock anyone out (the API answers
   in its own newest), but the dashboard then reads the older shape: roll
   the dashboard back too.

### The sandbox

An account makes its sandbox with `POST /v1/sandbox` (an admin key or a
dashboard session) and issues its keys with `POST /v1/sandbox/keys`; they
start `okw_test_` (`okwan_api/sandbox.py`). The sandbox is a root tenant of
its own whose `sandbox_of` names the account; its merchants have `sandbox`
set. When a customer says something in the sandbox is wrong:

1. "no rail credentials": the sandbox reads its sample files only (G33).
   Rails connect on the live account.
2. A test key answering 404 on a live tenant's route, or a live key 404 on
   the sandbox's, is the separation working: keys of one never reach the
   other.
3. The sandbox's allowance is the free plan's 5,000 requests a month,
   counted on the sandbox's root, apart from the account's plan; its
   suggestions share the account's day of model calls. It holds at most
   25 tenants, and merchants and test keys made in it share one hourly
   limit (20) with its making.
4. "The check finds nothing" in a sandbox: an hourly sweep, and
   `POST /v1/sandbox` asked again, put a fresh week in any of its tenants
   whose week is missing or more than 60 days old (a tenant made in the
   last two minutes is left to its own request).
5. A lost test key is found with `GET /v1/sandbox/keys` and revoked with
   `DELETE /v1/sandbox/keys/{key_id}`, from the live account.
6. Mail about the sandbox (an access alert, a support answer, an address
   turned off) goes to the live account's sign-in address; access alerts
   about test keys are not copied to the operator. The console's Health
   counts customers only and shows sandboxes apart.
7. The sandbox goes with its account (`tenant delete`); it gets no daily
   check and no daily mail.
8. The dashboard's Test mode is the same sandbox: Test mode in the account
   menu (on a phone, the menu) makes it if need be and sends the session
   there with `Okwan-Mode: test`. "I can't see my merchants": the yellow
   banner says Test mode; Leave Test mode goes back. "I can't change my
   plan in Test mode": billing is the live account's and refuses Test
   mode. "A key with `Okwan-Mode` gets 400": a key's own kind decides, so
   a header that disagrees with it is refused; drop the header or use a
   key of the other kind. "This page was shown in Test mode … Reload the
   page": another tab switched mode while this page was open; reloading
   shows it in the mode the browser is in now. The console refuses Test
   mode: leave it to answer customers. "I can't connect Shopify in Test
   mode": the sandbox holds no rail connections; it reads its sample files.
   Leave Test mode and connect on a live merchant.

### Daily checks and their mail

Once an hour the API looks for merchants whose Shopify, PayPal and Stripe
are all connected and whose own daily check last ran a day or more ago,
and runs the check for each (`okwan_api/schedule.py`). The first round
starts two minutes after the server does. A daily check is stored (surface
*Daily check*), metered to the merchant, and shown in the access log as
*Okwan's daily check* from *Okwan's servers*.

When a merchant is due is the scheduler's own record (the `daily_checks`
table, one row a merchant), and so is what the mail has told its account
(`mail_told`). A check run from the dashboard, a key or an agent changes
neither.

- **A round.** Accounts take turns, one check each a turn, the account
  served longest ago first. A round starts no check past 200 or past
  twenty minutes; the rest are due the next hour. A merchant's slot is
  taken before its rails are read, so a check that fails is tried again a
  day later, not an hour later.
- **Mail.** The mail is about the account's open items, the same list as
  *Open items*, whatever ran the checks behind them, files included: an
  item that is new to the account, and once more one that has been open
  the account's days (seven unless set in *Settings › Daily checks*), with
  the open items at or above its amount (1,000 unless set) named again
  while they are open. Nothing about an item someone explained or
  resolved. One mail a day at most, and only when something is new or
  newly old: an item found later that day is in the next day's mail. A
  mail names 25 merchants at most, those told longest ago first, and says
  how many more are waiting. The mail reads stored results five merchants
  at a time, at most 100,000 items a look, and goes on from there the next
  round; an account where nothing is new is looked at every six hours.
  It needs `RESEND_API_KEY`,
  `OKWAN_MAIL_FROM` and `OKWAN_MAIL_POSTAL_ADDRESS` on the `okwan` Render
  service; without the address the checks run and no mail goes
  (`open items for ten_… not mailed: OKWAN_MAIL_POSTAL_ADDRESS is not set`),
  and nothing is marked as told, so the first mail after the address is
  set says what is there. The address is one line: the company's name and
  postal address. A mail the provider refuses is tried again next round.
- **Pause everything:** set `OKWAN_DAILY_CHECKS=off` on the service. No
  round runs; every account's own choices are kept.
- **One account:** its owner turns daily checks, or only the mail, off in
  *Settings › Daily checks*. The link in any mail turns the mail off
  without signing in. There is no operator switch for one account.
- **The log** says, per round, `daily checks: N run, N failed, N accounts
  out of plan, N mailed`, and names a tenant id for a failure. It never
  holds a merchant's name or a figure. `daily checks round failed` with a
  database error means the scheduler could not write its record and
  stopped before reading any rail; the next round tries again.
- **"Why didn't I get a mail?"** Nothing was new or newly old; today's
  mail already went, and the item is in tomorrow's (G18); someone
  explained or resolved the item; the account's mail is off (Settings, or
  it pressed the link); the plan was used up, so no check ran; or a rail
  is not connected. The item is on *Open items* either way.
- **A check that is slow.** A check's matching is bounded (a second or two
  at most, whatever the merchant's rows hold), so a slow check is a slow
  rail. The log shows the round running long and fewer checks than were
  due; they run the next hour. An order the dashboard shows as *Couldn't
  verify* with "the fallback match stopped" is a merchant with thousands
  of records sharing one amount and day: nothing was decided about it.
- **A check that fails** (a revoked key, a rail down) is stored as a failed
  run and tried again a day later, not every hour.
- One API instance only (G7): a second instance would run each due
  merchant's check twice.

### Gusto (Connect Gusto)

Gusto has no key to type. A business's Gusto admin presses *Connect Gusto*
on a merchant's Connections (or the workspace's own), approves read-only
access in Gusto, and lands on *Gusto is connected* with the test read.

- **Setup:** Okwan's Gusto application lives in the Gusto Developer
  Portal (organization Global Tech Startup LLC). On the `okwan` Render
  service: `OKWAN_GUSTO_CLIENT_ID`, `OKWAN_GUSTO_CLIENT_SECRET`, and
  `OKWAN_GUSTO_ENV` (`demo` until Gusto issues production credentials).
  The application's redirect URI must be
  `https://app.okwan.ai/integrations/gusto/callback`.
- **"Gusto isn't set up on this Okwan server yet":** one of the two
  secrets is missing on the service. The API log names which one, never
  its value: `Connect Gusto refused: OKWAN_GUSTO_CLIENT_ID not set on this
  server`. A name spelt any other way counts as missing (on 2026-11-09 the
  id was saved as `KWAN_GUSTO_CLIENT_ID`).
- **"Gusto refused the token request … connect Gusto again":** the code
  expired (ten minutes), the business revoked access, or a refresh token
  was spent. The admin connects again; nothing else to repair.
- **"wasn't started in this browser":** the approval finished in a
  different browser, or the API restarted in between (connections in
  progress live in memory). Connect again.
- **What it reads:** `gusto.payrolls` (each processed payroll's dates and
  totals; its list is the connection test) and `gusto.payroll_tips` (each
  employee's cash and paycheck tips per payroll, by Gusto's employee uuid,
  from each payroll's detail: one list call, then one call per payroll per
  hundred employees, at 3 requests a second). A tips page that ends inside
  a payroll reads that payroll again on the next page. No name, wage or tax
  is read per employee.
- Tokens are renewed every two hours under a lock in the process; a second
  API instance needs that lock in the database first
  ([known-gaps.md](../audit/known-gaps.md) G7).

### Shopify (Connect Shopify)

Since 1 January 2026 a store can no longer make the admin custom app whose
token a merchant pasted in. A merchant names their store on a merchant's
Connections (or the workspace's own), presses *Connect Shopify*, approves
Okwan's read-only access in their Shopify admin, and lands on *Shopify is
connected* with the test read. A token from a custom app made before 2026
can still be pasted under *Have an access token from an older custom app?*

- **Setup (owner):** Okwan's Shopify app is made in Shopify's Dev
  Dashboard as a public app (it may stay unlisted). Its App URL is
  `https://app.okwan.ai/integrations`; its allowed redirection URL is
  `https://app.okwan.ai/integrations/shopify/callback`; its scopes are
  `read_orders` and `read_products`, and no write scope. Request
  protected customer data access (Okwan reads orders, which Shopify counts
  as such, and no customer field) and `read_all_orders` (orders older than
  60 days) in the Partner Dashboard. On the `okwan` Render service:
  `OKWAN_SHOPIFY_CLIENT_ID` and `OKWAN_SHOPIFY_CLIENT_SECRET`, and once
  Shopify approves `read_all_orders`,
  `OKWAN_SHOPIFY_SCOPES=read_orders,read_products,read_all_orders`. Until
  both are set the dashboard offers the pasted-token fields only, as
  before.
- **"Connect Shopify isn't set up on this Okwan server yet":** one of the
  two secrets is missing. The API log names which, never its value:
  `Connect Shopify refused: OKWAN_SHOPIFY_CLIENT_SECRET not set on this
  server`.
- **"Shopify's answer was not signed by Shopify for Okwan":** the secret on
  the service is not the app's (rotated in the Dev Dashboard and not on
  Render), or the address was made by hand. Fix the secret; the merchant
  connects again.
- **"Shopify answered for … not the store this connection was started
  for":** the person is signed in to several stores and approved in
  another. Connect again, naming the store they approve in.
- **"Shopify granted more than read access":** the app's scopes include a
  write scope. Remove it in the Dev Dashboard; nothing was stored.
- **"Shopify refused the token request … connect Shopify again":** the code
  expired, the store removed the app, or the refresh token ran out (90
  days with no read at all). The merchant connects again. A refusal is
  remembered for an hour, so every read says the same at once without
  asking Shopify again; connecting again writes a new token and ends it.
- **"This Shopify token can change the store (write_orders…)":** every read
  asks Shopify what the token may do, and Okwan reads with read-only access
  only. A pasted custom-app token with write scopes: take them off the app
  in the store's admin and paste its token again, or use Connect Shopify.
- **Tokens:** an access token lives an hour and is renewed when it runs out
  or Shopify answers 401; each renewal spends the refresh token, one renewal
  at a time for each token, and writes the new pair to the vault only while
  the vault still holds the token it spent and the same store (one API
  instance, G7, as Gusto). A pasted token is sent as it is and never
  renewed; saving a typed field (dashboard, API or `cred set`) clears a
  connected store's refresh token, so it cannot renew over it.
- **Shopify's webhooks** come to `https://api.okwan.ai/v1/connectors/shopify/webhooks`.
  In the app's configuration (Dev Dashboard) set that address for the three
  compliance topics (`customers/data_request`, `customers/redact`,
  `shop/redact`) and subscribe `app/uninstalled` to it, in the app's webhook
  API version. Each is signed with the app's secret; one that is not is
  refused with 401, which Shopify's review checks. A store's webhooks reach
  the accounts that connected it with Connect Shopify (recorded then, and
  kept if the account later connects another store); a pasted custom-app
  token is not Okwan's app and is never touched. What each does:
  - `app/uninstalled`: the store's tokens are deleted where the account
    still holds Okwan's own pair for it, and not if it connected again after
    the uninstall; the connection reads as not connected. The store's name
    stays until its redaction.
  - `shop/redact` (48 hours later): the connection and everything Okwan made
    from the store's data are deleted (results of the checks that read
    Shopify, the decisions and suggestions on them, their events).
  - `customers/redact`: the same results are deleted; the connection stays,
    and the next check reads the store again (G34 says why it is all of
    them).
  - `customers/data_request`: one sev3 ticket for the request in the support
    inbox, mailed as any escalation (at most five a day for one store; the
    rest are tickets only), with the store, the request id, the orders and
    the accounts it concerns. Answer the account within 30 days: Okwan holds
    no customer details, only those orders' numbers, dates and amounts in
    check results. The ticket has a draft reply.
  A check reading the store when a redaction arrives is not kept when it
  finishes ("not kept … redacted" in the log). A failure answers 500 and
  Shopify sends it again; the log names the topic and store, never the
  body. `… cannot be opened with this server's key`: that account's
  connection was passed over for the uninstall; check it by hand.
- **The local MCP server** (`okwan-mcp`, environment credentials) uses the
  access token in its environment as it is and never renews it: it has
  nowhere to keep a renewed pair. Give it a pasted custom-app token, or use
  the hosted MCP server.

### A key or password leaked

SEV1 if it is a customer's or an operator secret; SEV2 for a customer's
own API key they leaked themselves.

- A customer's Okwan API key: the customer revokes it in the dashboard
  (*Settings*, keys), or `python -m okwan_vault key revoke <key_id>`. Revocation takes
  effect on the next request. Issue a new one, read-only unless the
  customer's own backend needs to administer (`key issue <tenant_id> admin`,
  or *Admin access* ticked in the dashboard). A read key at an
  administration route gets 403 "This API key is read-only"; that is the
  key working as issued, not an outage.
- A customer's password: `python -m okwan_vault account reset-password
  <email>` (password from a file, never typed into a chat). Every session
  of that login ends at once.
- A rail credential: the customer rolls it at the rail; then deletes the
  old one in Okwan.
- The master key or the database connection string: Tier 3 immediately.
  Do not rotate anything yourself.

### Suspected cross-tenant exposure

A customer says they saw data that is not theirs. SEV1. Tier 3 at once.

1. Do not ask the customer to send screenshots of the data; ask what they
   saw (which page, which order reference, when) and their tenant id.
2. Record the time window. Render logs are short-lived; export them now
   (*Logs → download*).
3. The owner decides on taking the API down. The suites
   `tests/test_tenant_isolation.py` and `tests/test_tenant_rls.py` and
   `scripts/plant_leaks.py` are the place to start reproducing.
4. Notifying affected customers and any regulator is a legal decision,
   not an engineering one: the owner, with counsel.

### Support assistant

The assistant answers on every signed-in dashboard page (*Ask Okwan*,
bottom right) and at `POST /v1/support/messages`.

- **It answers 503 "not switched on yet".** `ANTHROPIC_API_KEY` is not set
  on the Render `okwan` service. Set it (an Anthropic API key with a
  monthly spend limit set in the Anthropic console) and redeploy.
- **It answers 503 "unavailable" or "busy".** The key was refused (the
  log says so: replace it), Anthropic is rate limiting (wait), or
  Anthropic is down (its status page). Customers can still use
  everything else; nothing waits on the assistant.
- **Answering an escalation.** The mail's subject is the specific issue.
  It carries the assistant's brief (what it checked, the likely cause, the
  steps to resolve) and a draft reply to the customer. *Reply with this
  draft* opens your email to the account's sign-in address with the draft
  filled in: check it against the account, edit, then send. Nothing goes
  to a customer without a person sending it.
- **Escalations do not arrive.** `OKWAN_SUPPORT_ESCALATION_TO` or the
  mailer (`RESEND_API_KEY`, `OKWAN_MAIL_FROM`) is missing, or Resend
  refused the send (the log says which, under `support escalation`).
  The customer is told the same either way. Nothing is lost: the
  ticket is stored, so `python -m okwan_vault support list` shows it with
  `NOT MAILED`. Answer the customer from there.
- **A customer says the assistant gave a wrong answer.** Treat it like any
  report: the conversation is stored for 30 days. Fixing its knowledge is
  a code change (`apps/api/okwan_api/support.py`, `knowledge()` and
  `SYSTEM`), Tier 3.
- **To switch it off at once:** remove `ANTHROPIC_API_KEY` from the Render
  service and redeploy. The panel then says it is not switched on.
- **Plan usage:** a message does not count against the customer's plan,
  but a connection test the assistant runs does, as one request, exactly
  like pressing Test in the dashboard.
- **Cost:** each message is one model call plus at most six tool rounds;
  the spend limit in the Anthropic console is the ceiling. The route is
  rate limited to 40 messages an hour per account and 60 per address.

### Operator console

The console at `/ops` in the dashboard is for the people who run Okwan:
every account's support requests, the assistant's brief, the
conversation, and a reply box. Customers never see it: for anyone else
it is a 404.

- **Turn it on.** Set `OKWAN_OPERATOR_EMAILS` on the Render `okwan`
  service to your dashboard sign-in address and redeploy. Then, in the
  Codespace, run `python -m okwan_vault operator enroll <that address>`.
  It writes `~/okwan-operator-setup.txt`: open it, add the key to an
  authenticator app (Google Authenticator, 1Password, Authy), then delete
  the file. The key is never printed.
- **Open it.** Sign in to the dashboard, choose *Console* in the sidebar,
  and enter the 6-digit code from the app. It stays open for 30 minutes,
  for that browser only. *Lock now* closes it sooner.
- **Answer a ticket.** Open it from the inbox. The reply box holds the
  assistant's draft: check it against the brief, edit, then *Send reply*
  (or *Send and resolve*). It is emailed from Okwan Support to the
  account's sign-in address, and the customer's answer comes to
  `OKWAN_SUPPORT_ESCALATION_TO`. *Resolve without replying* closes a
  ticket that needs no answer.
- **Look up an account.** *Accounts* lists every customer: plan and
  this month's usage, merchants, which connections are saved, active
  keys, the last check and open tickets. An account's page shows each
  merchant's saved connections (by field name), its recent checks with
  their errors, keys by prefix, and its tickets. Nothing secret is ever
  shown: no credential value, no key. Opening an account is logged.
- **Check health.** *Health* shows, in one place: failed checks across
  every account in the last 7 days with their errors, escalations whose
  email to you did not go out, accounts at 80% or more of their monthly
  limit, which switches are on (mail, escalation inbox, assistant,
  sign-up, MCP host allowlist, dashboard client addresses; never their
  values), the deployed commit, the vault's round trip, and recent
  console activity. The outside monitor lives on GitHub; Health links to
  its runs and open incidents.
- **Wrong code, or "too many attempts".** Codes change every 30 seconds
  and each works once; check the phone's clock is set automatically.
  Five unlock attempts in 15 minutes is the limit; after that, wait.
- **Lost the phone.** Run `operator enroll` again: the new key replaces
  the old one at once.
- **Who did what.** `python -m okwan_vault operator log` prints every
  console action, newest first. The database refuses to change or delete
  it.

### Billing (Pro by card)

Pro is $99 a month, paid by card through Stripe Checkout in Okwan's own
Stripe account. The plan follows Stripe's signed webhook: Pro while the
subscription is active, trialing or retrying a failed payment; Free once
it is cancelled at period end, unpaid or expired.

- **Turn it on** (once): see "Owner decisions" for the Stripe setup. Until
  all three `OKWAN_BILLING_*` variables are set on the `okwan` service,
  the Plan tab offers "Talk to us about Pro" instead of a button, and
  Health shows *Card payments (Stripe): off*.
- **A customer paid but is still on Free.** The webhook did not arrive or
  failed its signature. In Stripe: Developers → Webhooks → the endpoint →
  the event, and *Resend*. A signature failure means
  `OKWAN_BILLING_STRIPE_WEBHOOK_SECRET` does not match the endpoint's
  signing secret. As a stopgap, `python -m okwan_vault plan set <tenant_id> pro`.
- **Refunds and invoices** are done in the Stripe dashboard. Refunding
  does not cancel: cancel the subscription there too, and the webhook
  returns the account to Free.
- **The refund policy** is published at okwan.ai/refunds and is written
  in one place, `okwan_api/policy.py`. The page renders a file that module
  writes (`apps/web/app/refunds/policy.json`) and has no words of its own;
  the same module puts the policy beside Stripe Checkout's pay button and
  gives the copy sent to a bank in a dispute. To change it, in one pull
  request: change the words in `policy.py`; give it a new `VERSION` and
  `UPDATED`; move what `policy.said()` returned before into its `ARCHIVE`
  under the old version; write the page's file again
  (`python -m okwan_api.policy > apps/web/app/refunds/policy.json`); add
  the new digest in `tests/test_refund_policy.py`; and change the Terms'
  *Plans and fees* if the rule itself changes. The tests fail until every
  one of those is done, and the site's build fails if the built page does
  not say exactly the file. A payment is covered by the version shown when
  it was made: each Checkout session has a row in `billing_checkouts` with
  the version, the time and the address, and the row of the session that
  was paid is marked with when and with its subscription.
- **An account has paid twice** (`[Billing] An account has paid for Pro twice`). Two checkout pages were paid
  before Okwan heard of either. Okwan ends an account's other open pages at Stripe whenever one is opened or
  paid, so this needs both to be paid within moments. The account stays on Pro through the first
  subscription, the one *Manage billing* opens. In Stripe, cancel the second subscription the mail names
  and refund its payment in full, then tell the customer: the policy promises it.
- **A customer asks for a refund.** The policy: a month is not refunded
  once it has started; a payment taken by mistake (twice for one month,
  or after a cancellation took effect) is refunded in full. Refund it in
  Stripe (Payments → the payment → Refund). Answer the customer either
  way: a customer who is not answered asks their bank instead.
- **A payment is disputed.** A cardholder has asked their bank to take a
  payment back. You are mailed at `OKWAN_SUPPORT_ESCALATION_TO` when it
  arrives (`[Dispute] $99.00 disputed, answer due …`), once a day inside
  three days of the date while the bank is waiting, and when the bank
  decides. The mail names the account by its Okwan id only: its name and
  sign-in address are on the console page, behind your sign-in. The date
  is the bank's: after it the dispute is lost, and an answer can be sent
  **once** at each stage. Every dispute counts against the account, won or
  lost, so the first question is whether to answer at all:
  1. Open it in the console, **Disputes**. The page shows the days left,
     the bank's reason in plain words, and what Okwan holds, already in
     the fields of Stripe's form: who the customer is, the address they
     paid from, the refund policy in the version they were shown and when,
     and their own requests to Okwan after the payment. Each field also
     says what only you can add, and what it could not find.
  2. If the customer is right (charged twice, charged after a cancellation
     took effect), accept the dispute in Stripe and write to them. Stripe's
     own advice is to accept rather than refund: the disputed amount has
     already left the account, and accepting ends it.
  3. Otherwise write to the customer first. Many disputes are a charge not
     recognised on a statement. If they say they will withdraw it with
     their bank, **still answer**: Stripe says a dispute is only closed in
     the seller's favour by a response, withdrawn or not. Attach their
     email as `customer_communication`. Answering carries a fee of its
     own on top of the fee for the dispute, returned if it is won.
  4. To answer: *Open the payment in Stripe* → *Counter dispute*. Copy
     each field from the console page, do what it marks *To check or
     add*, and attach the files it lists (print the console page to a
     PDF for the policy as shown; the receipt is on the payment's page).
     Read it through, then **submit**. Saving the form in Stripe is not
     sending it: the console keeps saying *Answer due* and the reminders
     keep coming until Stripe reports the answer submitted. Okwan never
     submits for you and its Stripe key cannot.
  5. The console's Disputes page then shows *Answered, with the bank*. The
     bank usually takes 60 to 75 days; you are mailed when it decides, and
     again if the decision later changes.
  Whether the bank is waiting is Stripe's own state for the dispute, and
  nothing Okwan remembers overrides it. So you are mailed, and reminded,
  again when a dispute you have answered needs another answer: an inquiry
  you answered that the bank made a dispute all the same (Stripe: "you
  must submit another response"), a decided dispute opened again, and a
  dispute that goes to appeal. The page then says an earlier answer was
  sent and the bank is waiting for another.
  Three things the page tells you rather than guesses:
  - *The log of use starts where the record does.* Okwan keeps its record
    of requests for 90 days, and a cardholder has about 120 to dispute.
    For a payment older than 90 days the page says from which day the
    record speaks and that earlier use can no longer be shown. It never
    says there was no use. Do not tell the bank there was none.
  - *A payment that is not the price of Pro.* A payment is Okwan's when
    its Stripe customer has paid for Pro. Stripe says nothing with a
    charge about which product it was for, so if another product on the
    Stripe account ever charges the same Stripe customer, that charge
    would be listed as Okwan's. The mail and the page carry a note when a
    payment is not what Pro costs: check it in Stripe before answering
    for it as Okwan's.
  - *A mail may come twice.* A mail whose sending never reported back (a
    deploy landed inside it, the database went away) is sent again within
    the hour once fifteen minutes have passed. Twice is the side to err
    on.
- **A bank asks about a payment** (`[Inquiry] …`): the step some card
  networks take before a dispute. Answer it the same way, or refund the
  payment in full: Stripe says either can settle it with no dispute and no
  fee, and that leaving it unanswered can turn it into a dispute that is
  unlikely to be won. It is not counted in the rate unless it becomes one;
  you are mailed again if it does.
- **A bank flags a payment** (`[Payment flagged] …`): an early fraud
  warning. No money has moved and nothing has to be answered. Stripe's
  documentation says about four in ten become a dispute if the payment is
  not refunded. Look at the account: if it does not look like the owner's
  own payment, refund it in Stripe and cancel the subscription.
- **A dispute that is "not matched to an Okwan payment".** The Stripe
  account takes payments for other products, and Stripe sends Okwan every
  dispute on the account. One whose charge is not a payment Okwan has on
  record is still mailed and listed, so nothing on the account is missed,
  but Okwan holds no evidence for it and it is not in Okwan's rate. It is
  another product's, or an Okwan payment from before this record began
  (the day the webhook's `charge.succeeded` event was switched on): open
  the payment in Stripe to see which. If the payment's record arrives
  afterwards and it is Okwan's, you are mailed again within the hour, this
  time with the account and the evidence. A payment is Okwan's when its
  Stripe customer has paid for Pro for an Okwan account, whichever of the
  account's customers that is (an account that opened two pay pages has
  two) and whether or not the account still exists.
- **The dispute rate.** The console's Disputes page shows what became a
  dispute on Okwan's payments in the last 30 days (an inquiry the bank
  escalated counts from the day it became one) against Okwan's payments
  in them, beside 0.75% (the
  level Stripe's documentation calls excessive) and, with fraud warnings
  added, 0.5% (Visa's monitoring line). With few payments one dispute
  crosses both; what a card network acts on is a month's count as well as
  its rate. The card networks measure the whole Stripe account, the other
  products included: Stripe's own dashboard has that figure, and it is
  the one that decides whether the account is restricted. A second
  dispute in a month is the moment to stop and find the cause.
- **Larger plans** (Team, Enterprise) stay agreed in writing and set with
  `plan set`; they do not go through Checkout.

### Delete an account on request

The Privacy Policy (`okwan.ai/privacy`) promises deletion within 30 days
of a request from the account's sign-in address. Requests arrive by email
to info@globaltechstartup.com or as an `account` ticket from the
assistant.

1. Confirm the request came from the account's sign-in address: the
   console's account page shows it.
2. If the account pays for Pro, **cancel its subscription in Stripe
   first** (the customer's page in Stripe → the subscription → *Cancel
   subscription*, immediately). Deleting the account does not reach
   Stripe: left running, the subscription charges the card again next
   month for an account that no longer exists, and that payment is the
   one the customer disputes. The command below says so when it finds a
   subscription that is not cancelled.
3. In the Codespace:

   ```bash
   python -m okwan_vault tenant delete <tenant_id>
   ```

   It shows the account, its login and its merchants, then asks for the
   id again. Everything in the account goes in one transaction: merchants,
   login, sessions, saved credentials, keys, check results, usage, support
   conversations, tickets and replies, and any unfinished signup for that
   address. The console's log records that the deletion happened. What
   stays, without the account's id, is the record of its payments for
   Pro, its Stripe customer id and any dispute: a dispute still has to be
   answered, and a payment Stripe takes afterwards has to be recognised
   as Okwan's.
4. Reply to the customer that it is done, and resolve the ticket.

Database backups keep deleted rows until they age out on Neon's
schedule; the policy says so.

### Roll back a deploy

Render → service → *Events*: pick the last deploy that was live and
healthy → *Rollback*. Then open an issue saying which commit was rolled
back and why. Merging a fix to `main` deploys forward again.

## Monitoring

`.github/workflows/monitor.yml` runs `scripts/monitor.py` every ten
minutes and keeps one issue labelled `incident` open while anything fails.
To run it now: *Actions → monitor → Run workflow*. To run it from a
laptop: `python scripts/monitor.py`.

Set up 2026-11-04, and how to redo it:

1. The monitor tenant is `okwan-monitor` (`python -m okwan_vault tenant
   list` shows its id). It holds no rail credentials, so its key reads
   nothing of value, and the call the monitor makes is unmetered.
2. Its key is the Actions secret `OKWAN_MONITOR_KEY`: an organization
   secret (`okwan-ai` → *Settings → Secrets and variables → Actions*)
   with repository access limited to `okwan`. It only reads, so it is a
   read-only key (the CLI's default). To replace it, issue a key
   into a file so it never shows on screen, paste it into the secret,
   delete the file, then revoke the old key:

   ```bash
   python -m okwan_vault key issue <tenant_id> | grep -oE 'okw_[A-Za-z0-9_-]{30,}' | tr -d '\n' > ~/okwan-monitor-key.txt
   ```

   ```bash
   rm ~/okwan-monitor-key.txt
   ```

3. Incidents are assigned to `Marwuko` unless the repository variable
   `OKWAN_ONCALL` names someone else. Change it when the rota changes.
4. Optional: secret `OKWAN_ALERT_WEBHOOK`, a Slack-compatible incoming
   webhook posted to when an incident opens and closes.
5. The on-call person keeps GitHub notifications on for issues assigned
   to them (email, and push in the GitHub mobile app).

Limits to know. GitHub runs schedules late under load, usually by
minutes. It also stops a scheduled workflow after 60 days without a
commit to the repository; a commit or a manual run starts it again. The
monitor runs on GitHub, so a GitHub outage silences it. For a second
opinion from outside GitHub, an uptime service pointed at
`https://api.okwan.ai/healthz` costs nothing.

## Branch protection

CI (`.github/workflows/ci.yml`) runs the tests against a real Postgres,
lint on changed Python, both web builds and the dashboard's layout check
(below), on every pull request. Since
2026-11-04 the ruleset `main` (GitHub → *Settings → Rules → Rulesets*)
makes `main` require it:

| Rule | Setting | Why |
|---|---|---|
| Pull request before merging | required, 0 approvals | One maintainer, and GitHub does not let anyone approve their own pull request |
| Status checks | `python`, `web (web)`, `web (dashboard)`; not required to be up to date | The suite against a real database, both builds, and the layout check inside `web (dashboard)` |
| Force pushes and deletion | blocked | `main` is what Render deploys |
| Bypass list | empty | Nobody merges around a red check |

`plant-leaks` is deliberately not required: it runs only when isolation
code changes, so on any other pull request it never reports, and a
required check that never reports blocks the merge forever. It still
runs on those changes and weekly.

If GitHub Actions itself is down, nothing can merge until it recovers.
For a production fix that cannot wait, an owner can switch the ruleset
to *Disabled*, merge, and switch it back, saying so in the incident
issue.

### Layout check

Part of `web (dashboard)`, so required. The owner's rule (§9 2026-11-06):
nothing on a page may overlap. The job builds the dashboard, starts the
API with an in-memory workspace (`scripts/ui_server.py`: *Acme ISV* with
*Kofi's Store*, every rail connected, one real check over fixture rows,
two imported files with their mappings saved, one batch in them from
before the days the check reads, and the batches-against-deposits check
run on them, and *Accra Coffee Co.* with only Stripe), and
runs `apps/dashboard/scripts/layout-check.mjs`. It
opens the sign-in pages and every signed-in page, a merchant's three tabs,
its import page (also with a file chosen, so the column-matching form is
checked) and a connector included, at 1670, 1366, 1024 and 390px, and
fails if any visible text overlaps other text, a page scrolls sideways, or
anything covers an item of the open account menu. On the Files tab it also
reads the check's result as a person would (the batch that was not
deposited, with its amount and in the colour of a fault; the deposits and
the batches each paid, each batch id in an element of its own and in none
of the page's sentences; the note that the files reach back before the
days read: the seed has a batch from before them), runs the check again
through the dashboard's own route and holds its answer to a run's id and a
time, asks that route for checks the tab does not offer, which it must
refuse, and sends it a request as another site's page would, which it must
refuse too. On *Open items* it finds the seed's unpaid batch as one item, with its amount and how long it has been open, its reference in an element of its own and in none of the page's words, and the merchant's name a link to its page. Last, it loads the Files tab fifteen times through a proxy
that hands the document on 2 KB at a time, 40 ms apart: a page built so
that a part can arrive after the element that holds it is thrown away by
React on a slow link and drawn again ("hydration failed"), which a fast
local link never shows. The Files tab failing that, or throwing on any
load, fails the job. Another page that throws is printed as "Noted, not
failed (G22)": the other server-drawn pages can still do it now and then,
and a required job must not fail at random. The job's
`node scripts/check-file-checks.mjs` step holds the words of that result
to the stored run: a batch not deposited is said to be; "every batch was
deposited" only of a run that read both files to the end and paired every
batch, over every combination of counts, and never while the files hold
something the run did not read (a file imported after it began, a skipped
row, a batch dated after the days read); only a clean match is shown as
paid; a reference from a file is drawn apart, with what cannot be seen in
it spelled out; and the tab is drawn from data and handed every word.

The next step, `node scripts/tour-check.mjs`, uses the same API and
dashboard for the tour and Get started (§9 2026-12-03). Signing in must
land on Overview with the tour open by itself. At each of the four widths,
as a first sign-in, it opens Get started (the tour must stay closed there),
then Overview (it must open by itself, over the welcome card), walks every
step and again from the menu, and fails if a step's card is not wholly on
screen, covers what it lights, lights the wrong place (a sidebar row on a
wide screen, the menu button on a phone, which the step must then name),
or holds focus outside it; then the arrow keys, Escape, neither the tour
nor the welcome card coming back after a reload, the tour from search and
from Get started, and the page's three ways and questions. Once, at
1366px, it switches Test mode on from Get started and checks the tour does
not open by itself there, the welcome card and the tour say the page is in
Test mode, and the banner takes it back. `SHOTS=1` saves a screenshot of
every step in `tour-check/`. The layout check puts the tour aside when it
signs in, so the pages it looks at are not under it.

**When it fails:** the job's summary has a `layout-check` artifact with a
full-page screenshot of each failing page, named by width and path (the
tour check's in `tour-check/`), and the API and dashboard logs. Fix the page; never loosen the check to pass.
Hidden text (screen-reader only, a closed *How this works*, clamped lines)
is not counted, so a hit is something a person sees.

**Locally:**
```bash
UI_CHECK_PASSWORD=$(openssl rand -hex 16) python scripts/ui_server.py
```
then, in `apps/dashboard` with that same password exported:
```bash
npm run build && OKWAN_API_URL=http://127.0.0.1:8000 npm start
```
```bash
node scripts/layout-check.mjs
```
```bash
node scripts/tour-check.mjs
```

## Owner decisions

Open, and not this runbook's to make:

- A second on-call engineer, and their access. Tier 1 is the support
  assistant; everything after it is one person today.
- A support address customers write to (for example `support@okwan.ai`,
  which needs a mailbox: Resend only sends).
- The response targets above, before any contract states them.

### Moving the database beside the API (once)

Why: the API and the dashboard run in Oregon and the database in Ohio, so
every database round trip crosses the country, and a dashboard click
waits for 20 to 50 of them (§9 2026-12-02). Rehearsed locally with a role
without superuser rights, as Neon's is. About 20 minutes, with the API
off for about 5 of them. Every command runs in the Okwan Codespace;
nothing below is pasted into a chat.

1. Neon console → *New project*. Region **AWS US West 2 (Oregon)**, the
   same Postgres version as the current project (its *Settings*). Copy the
   new project's connection string, of the same kind as the current one
   (pooled or direct), and save it as the Codespaces secret
   `OKWAN_VAULT_DATABASE_URL_NEW`. Reopen the Codespace so it is set.
2. Check that `pg_dump --version` is at least the database's Postgres
   version. If not: `sudo apt-get install -y postgresql-client-17` (or
   the version's number).
3. Make the schema in the new database with the API's own migration (the
   tables, the `okwan_tenant` role and its row-level security). It lists
   no account, because the database is empty:

   ```bash
   OKWAN_VAULT_DATABASE_URL="$OKWAN_VAULT_DATABASE_URL_NEW" python -m okwan_vault tenant list
   ```
4. Render → `okwan` → *Suspend Service*. From here until step 7, the API
   answers nothing, so nothing is written while the data is copied.
5. Copy the data, then check it arrived:

   ```bash
   pg_dump --data-only --format=custom --no-owner --no-privileges "$OKWAN_VAULT_DATABASE_URL" -f okwan.dump
   pg_restore --data-only --no-owner --no-privileges --single-transaction --exit-on-error -d "$OKWAN_VAULT_DATABASE_URL_NEW" okwan.dump
   python -m okwan_vault tenant list
   OKWAN_VAULT_DATABASE_URL="$OKWAN_VAULT_DATABASE_URL_NEW" python -m okwan_vault tenant list
   ```

   pg_dump warns that `tenants` refers to itself. Postgres checks those
   references when the table's copy ends, so the order of its rows does
   not matter (rehearsed with an account stored after its merchants, into
   a new server, as a new Neon project is). The two lists must be the
   same. If the restore stops on an error,
   nothing was written (one transaction): resume the service (step 7)
   without changing anything and come back to it.
6. Render → `okwan` → *Environment*: set `OKWAN_VAULT_DATABASE_URL` to the
   new connection string. Set the Codespaces secret
   `OKWAN_VAULT_DATABASE_URL` to it too, so operator commands use it.
7. Render → `okwan` → *Resume Service*. When it is up:
   `https://api.okwan.ai/healthz` says `"vault": "postgres"`; sign in at
   `app.okwan.ai`; the Shopify card still says Connected (its tokens were
   copied, sealed, with the rest).
8. Delete `okwan.dump` from the Codespace: it holds every account's
   sealed credentials and records. Keep the old Neon project for a week
   as the way back (setting the old string back loses what was written
   since), then delete it.
9. Tell the engineer, so the privacy policy and the subprocessor list
   name Oregon for Neon.

### Switching on card payments (once)

In the company's Stripe account (Global Tech Startup LLC), live mode. Other
products take payments through the same account: nothing below may change a
setting that belongs to the whole account.

1. **Product:** Product catalogue → Add product "Okwan Pro", recurring,
   $99.00 USD monthly. Copy its **price id** (`price_...`).
2. **Customer portal:** Settings → Billing → Customer portal: allow
   cancelling (at the end of the billing period) and updating the payment
   method. Save.
3. **Webhook:** Developers → Webhooks → Add endpoint
   `https://api.okwan.ai/v1/billing/webhook`, with events
   `checkout.session.completed`,
   `checkout.session.async_payment_succeeded`,
   `customer.subscription.created`, `customer.subscription.updated`,
   `customer.subscription.deleted`;
   and, so a disputed payment is known the hour it arrives,
   `charge.succeeded`, `charge.dispute.created`,
   `charge.dispute.updated`, `charge.dispute.closed`,
   `charge.dispute.funds_withdrawn`, `charge.dispute.funds_reinstated`
   and `radar.early_fraud_warning.created`. Copy its **signing secret**
   (`whsec_...`). The key in step 4 needs nothing more for these: Stripe
   sends them, Okwan asks for nothing.
4. **Key:** Developers → API keys → Create restricted key, with write on
   *Checkout Sessions* and *Customer portal*, nothing else. Copy it
   (`rk_live_...`). Shown once.
5. On the Render `okwan` service, set `OKWAN_BILLING_PRO_PRICE_ID`,
   `OKWAN_BILLING_STRIPE_WEBHOOK_SECRET` and
   `OKWAN_BILLING_STRIPE_SECRET_KEY` to those three values, and redeploy.
   Health then shows *Card payments (Stripe): on*.
6. **Leave the account's own policy settings alone.** *Public details*
   (the Terms and Privacy addresses, the support email) and the Checkout
   settings *Legal policies* and *Return and Refund policies* belong to the
   whole Stripe account, and so would show on the other products' payment
   pages too. Okwan does not need them: its own text beside the pay button
   carries the policy and its links, per checkout, from the first one.
7. **The box to tick stays off.** `OKWAN_BILLING_REQUIRE_TERMS=on` makes
   Checkout ask the customer to tick agreement, but Stripe refuses every
   checkout with it unless the account's Terms address in *Public details*
   is set, which step 6 says not to set for Okwan alone. Keep it `off`
   unless the company gives the whole account one Terms page.

Keys go only into Render, never into chat, code or a screenshot.
