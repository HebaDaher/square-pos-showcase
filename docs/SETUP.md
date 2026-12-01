# Setup and operations guide

Full guide for running your own copy. For an overview, see the [README](../README.md).

## Hosting and environment variables for the multi-user version

Extra environment variables for this version:

| Variable | Value |
|---|---|
| `PUBLIC_BASE_URL` | `https://pos.example.com` |
| `OWNER_EMAIL` | the owner's email address |
| `RESEND_API_KEY` | from resend.com → API Keys (for confirmation / reset emails) |
| `MAIL_FROM` | e.g. `Square POS <no-reply@example.com>` (domain verified in Resend) |
| `MS_CLIENT_ID` | Microsoft app (Azure portal → App registrations) → Application (client) ID |
| `MS_CLIENT_SECRET` | that app → Certificates & secrets → New client secret → **Value** |

Optional: `SESSION_IDLE_MINUTES` (default 120) and `SESSION_MAX_HOURS` (default 12) — a login
ends after that long without use, and in any case after that many hours.

`APP_PASSWORD` is no longer used. Microsoft app registration: name **Square POS Sales**,
supported account types **"Accounts in any organizational directory and personal Microsoft
accounts"**, redirect URI (Web) `https://pos.example.com/onedrive/callback`, API permissions
`Files.ReadWrite.AppFolder`, `User.Read`, `offline_access` (Microsoft Graph, delegated).

Hosting: Render **Starter** instance (always on, ~US$7/month) with a **1 GB disk** mounted at
`/data` (~US$0.25/month); custom domain `pos.example.com` (CNAME to the Render address).


## Using it in the UAE — read this first

In the UAE, Square Point of Sale works for **recording** sales, but Square cannot process
cards itself. So:

- **Cash** recorded in Square POS is read as cash automatically.
- **Visa / Mastercard** taken on your bank's card machine is recorded in Square POS as an
  **"Other"** payment type (staff pick or type a name such as "Visa"). In the app's
  **Settings → Visa / card taken on a bank machine**, type those exact names
  (e.g. `Visa, Mastercard`). The app then counts them as card money — for past and future
  days. The same box shows every "Other" name it found in your data, so you can copy them.
- Tip: ask staff to always use the same name (e.g. exactly "Visa") for card payments.

## Step 1 — Create your Square app (one time, ~10 minutes)

1. Go to **https://developer.squareup.com** and sign in with any of your Square accounts.
2. Click **Create an application** (or **+** next to Applications). Name it, for example,
   *My Sales Sync*. Click **Save**.
3. Open the app. At the top, switch the toggle to **Sandbox** first (for testing).
4. Open the **OAuth** page (left menu). You'll see:
   - **Application ID** → this is `SQUARE_APPLICATION_ID`
   - **Application secret** → click *Show* → this is `SQUARE_APPLICATION_SECRET`
   - **Redirect URL** → leave it for now; you'll fill it in at Step 4.
5. Keep this tab open.

> The Sandbox and Production modes have **different** Application IDs and secrets.
> When you're ready for real sales, repeat steps 3–4 with the toggle on **Production**.

## Step 2 — Host it for free (Render free plan + GitHub backup + UptimeRobot)

Render's free plan runs the website at no cost. It has two limits, both handled:
it **sleeps** after 15 minutes without visitors (a free UptimeRobot check visits every
5 minutes, so it stays awake and collects on time), and its **disk is wiped on restart**
(the app saves its data to a private GitHub repository after every change and loads it
back automatically). One always-on site fits inside Render's 750 free hours per month.

1. **Code repository:** private GitHub repository `square-pos-sales` with these files.
2. **Backup repository:** a second, empty **private** repository, e.g. `square-pos-sales-data`.
   Keep it separate, so saving data never redeploys the website.
3. **Backup token:** GitHub → Settings → Developer settings → **Fine-grained tokens** →
   Generate new token → Repository access: **Only select repositories →
   square-pos-sales-data** → Permissions → Repository → **Contents: Read and write** →
   Generate. Copy the token (it is shown once).
4. **Render:** New → Web Service → the `square-pos-sales` repo → Language **Docker**,
   Region **Frankfurt**, Instance type **Free**. Health check path `/healthz`.

## Step 3 — Environment variables (Render → your service → **Environment**)

| Variable | Value |
|---|---|
| `SQUARE_ENVIRONMENT` | `production` |
| `DATA_DIR` | `/data` |
| `PUBLIC_BASE_URL` | your Render address, e.g. `https://square-pos-sales.onrender.com` |
| `TOKEN_ENCRYPTION_KEY` | click **Generate** (any long random value works) |
| `SESSION_SECRET` | click **Generate** |
| `SQUARE_APPLICATION_ID` | from Step 1 |
| `SQUARE_APPLICATION_SECRET` | from Step 1 |
| `BACKUP_GITHUB_REPO` | e.g. `your-user/your-private-backup-repo` |
| `BACKUP_GITHUB_TOKEN` | the token from Step 2.3 |

Never change `TOKEN_ENCRYPTION_KEY` afterwards: the saved Square connections are
encrypted with it (sales history is unaffected, but accounts would need reconnecting).

**Keep it awake:** create a free account at uptimerobot.com → **New monitor** → type
HTTP(s) → URL `https://<your address>/healthz` → interval **5 minutes** → Create.

## Step 4 — Tell Square where to send you back

1. Back in the Square Developer Console → your app → **OAuth** page.
2. In **Redirect URL** paste your address followed by `/oauth/callback`, e.g.
   `https://my-sales-sync.up.railway.app/oauth/callback` — exactly as shown at the bottom
   of the app's **Accounts & Shops** page. Click **Save**.

## Step 5 — Connect each Square account

1. Open your app address and log in with `APP_PASSWORD`.
2. Go to **Accounts & Shops**.
3. In **Import past sales when connecting**, choose how much history to import
   (e.g. *Last 365 days*). Click **Connect a Square account →**.
4. Square's own page opens. **Sign in to the Square account you want to add** and click
   **Allow**. (The app always asks Square to show the sign-in page, so you can choose a
   different account each time.)
5. You come back to the app. It shows the account and all its shops (Square locations)
   and starts importing.
6. Type a clear name for each shop in **Your shop name** and click **Save**.
7. Repeat steps 3–6 for every other Square account.
8. **Choose which accounts are collected:** each account has **Pause** / **Include again**.
   A paused account keeps its past sales in the reports but is not collected until you
   include it again.

**Permissions you grant** (shown by Square on the Allow screen) — read-only:
- `MERCHANT_PROFILE_READ` — your business name and the list of locations (shops), with
  their time zone and currency.
- `PAYMENTS_READ` — payments and refunds, including whether each payment was cash or card.

The app cannot take payments, change anything in Square, or see bank details.

**Testing with the Square Sandbox first (recommended):** in the Developer Console →
**Sandbox test accounts**, click **Open in Square Dashboard** for the default test account
*before* you click Connect (Square requires that test dashboard to be open in the same
browser). Then connect as above. When everything looks right, switch to production:
update `SQUARE_ENVIRONMENT`, `SQUARE_APPLICATION_ID` and `SQUARE_APPLICATION_SECRET` to the
**Production** values, add the same Redirect URL on the Production OAuth page, and connect
your real accounts.

## Step 6 — Set the schedule and business day

Go to **Settings**:

- **Daily collection times** — tick each day you want the money collected and choose its
  time (e.g. Monday–Thursday `06:00`, Friday off, Saturday `23:00`), time zone `Asia/Dubai`.
  The page shows the next collection. Each collection brings in the previous business day's
  completed cash and Visa/card sales, today's sales so far, and any refunds since last time.
- **Visa / card taken on a bank machine** — the "Other" payment names that are card money
  (see the UAE section above).
- **Business-day cut-off** — sales before this time (in each shop's own local time) count
  for the previous day. `00:00` = normal calendar days. For a shop that closes at 2 a.m.,
  use `03:00`. You can set a different cut-off per shop on **Accounts & Shops**.
- **Days to re-check on every sync** — default 3. Each sync also re-checks everything
  Square changed since the last successful sync, so late refunds are picked up.

To **change the schedule later**, change the times or ticks on Settings and click **Save settings**.

---

## How the numbers are calculated

| Column | Meaning |
|---|---|
| Cash Sales | Completed payments Square reports as `CASH` (incl. tips) |
| Card Sales | Completed payments Square reports as `CARD` (and external payments Square marks as card), incl. tips. Square gift-card redemptions are **not** counted as card |
| Total Cash + Card Collected (Before Refunds) | Cash + Card |
| Other / Unclassified | Wallets, gift cards, bank transfers, other external types, and anything Square gave no type for |
| Cash / Card / Other Refunds | Completed refunds, by the type of the **original** payment, on the day the refund was made |
| Net Cash + Card (After Refunds) | Cash + Card − cash refunds − card refunds |

- The app never guesses a payment type. Payments/refunds without a type Square identifies
  are counted in Other / Unclassified and listed on **Needs review** (and the Needs Review
  sheet) with their Square ID so you can check them.
- Only **completed** payments and refunds count (failed, cancelled, pending are excluded;
  if a pending one completes later, the next sync adds it).
- Different currencies are **never** added together. If you want one combined figure,
  choose *Convert with fixed rates I enter* on Settings and type your rates; the combined
  total appears as an extra box/section, and the per-currency figures stay unchanged.
- Weeks run Monday–Sunday.

## Live sales — updated every minute (UAE time)

- While the website is running it asks Square **every minute** for sales that are new or
  changed, for every collected shop. Today's Cash, Card and Total per shop are therefore at
  most about a minute behind the shop's Square app.
- **No duplicates:** every payment/refund is stored once under its Square ID, so seeing the
  same sale again only updates it. **No missed payments:** each check re-reads the last
  5 minutes as well, every 15 minutes today and yesterday are re-checked in full, and after
  any gap (restart, sleep, error) the shop gets a full re-check of recent days.
- **Square rate limits:** Square does not publish fixed limits; it answers `429` when busy.
  The check makes about 2 small requests per shop per minute, honours `Retry-After`, and
  waits longer (2 → 15 minutes) if Square keeps saying it is busy.
- **Day change:** all business days use Asia/Dubai (Settings → one time zone for all shops).
  The final collection runs at **23:59** UAE time; at 12:00 AM a new day's row starts at 0.
  Nothing is ever deleted — all past days stay in the dashboard, Excel and the backup.
- **Test shop:** shops named `test` are hidden from reports and Excel by default (their data
  is kept). Accounts & Shops → *In reports & Excel* switches any shop on or off.
- `/healthz` shows (without any amounts or secrets) when the last live check ran.
- **The website must stay awake** for minute-by-minute updates. Render's free plan sleeps
  after 15 minutes without visitors and shares 750 free hours a month across the whole
  Render workspace, so the always-on option is Render's paid instance ($7/month).

## The Excel workbook

**Excel page (main download):** choose
1. **Shops** — one, several or all (across all connected accounts);
2. **One row per** — Day, Week (Mon–Sun), Month or Year;
3. **Which dates** — a From/To range, or tick specific months (e.g. only September and October);
4. **Amounts** — sales as taken, or with cash/card refunds subtracted.

The sheet has one coloured group per shop (**Cash Payment · Card Payment · Total Payment**),
a **Total** group for all chosen shops (one per currency if currencies differ) and a
**Total** row at the bottom. Days/weeks with no sales are listed with 0.

**Full workbook** (link on the same page): Daily Sales, Weekly, Monthly, Yearly,
All Shops Summary and Needs Review sheets with all details.

- **Download:** Dashboard → **⬇ Download Excel**.
- **Name and location on the server:** `/data/workbooks/Square Point of Sale (POS).xlsx`.
  On the free plan this file is rebuilt from your backed-up data whenever needed. Dated copies of the last 30 versions are kept in
  `/data/workbooks/archive/`.
- It is rebuilt after every sync from the full stored history, so past dates are never
  removed or overwritten — new dates are added in order.
- **All Shops Summary:** change the yellow cells (From date, To date, Account, Shop) and
  the totals update. This sheet uses live formulas; Excel, Google Sheets and Numbers
  calculate them when the file opens. (A quick-look preview on a phone may show these
  formula cells empty — open the file in an app.)

## When something goes wrong

- The Dashboard's **Sync status by shop** table shows *Synced*, *Failed* (with the reason),
  or *Waiting for first sync*, plus the last successful sync time for each shop.
- Temporary Square problems (busy, outage, network) are retried automatically, first within
  the sync and then up to 3 more times, 30 minutes apart. Nothing is half-saved: a shop's
  sync is saved completely or not at all.
- Square connections renew themselves automatically (Square access tokens last 30 days;
  the app refreshes them a week early).
- *"Square no longer accepts this connection… Reconnect the account"* means the access was
  removed in Square. Click **Connect a Square account** and sign in to that account again;
  history is kept and no duplicates are created.

## Disconnecting an account

Accounts & Shops → **Disconnect & revoke access**. The app asks Square to revoke its access
and deletes the stored tokens. That account's past sales stay in your reports and workbook.
You can also remove access from Square's side at any time.

## Security summary

- No Square usernames, passwords or one-time codes are ever entered in, or stored by, this app.
- Access/refresh tokens are encrypted before storage with `TOKEN_ENCRYPTION_KEY`, which
  exists only in your host's secret variables.
- Tokens and secrets are never shown in the app, the workbook, or error messages, and are
  scrubbed from logs.
- The dashboard is protected by `APP_PASSWORD`; forms are protected against cross-site
  requests; the Square connection uses a one-time `state` check.

## For developers

```
pip install -r requirements-dev.txt
python -m pytest -q          # 200+ tests against a simulated Square API with sample data
```

Run locally against the simulator:

```
export SQUARE_BASE_URL=http://127.0.0.1:8081 MOCK_REDIRECT_URL=http://127.0.0.1:8080/oauth/callback
export SQUARE_APPLICATION_ID=sandbox-sq0idb-TESTAPP SQUARE_APPLICATION_SECRET=sandbox-sq0csb-TESTSECRET-abcdefghijkl
export MOCK_APP_ID=$SQUARE_APPLICATION_ID MOCK_APP_SECRET=$SQUARE_APPLICATION_SECRET
export TOKEN_ENCRYPTION_KEY=$(python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())")
export APP_PASSWORD=demo SESSION_SECRET=dev PUBLIC_BASE_URL=http://127.0.0.1:8080
python -m mock_square.server &        # simulated Square on :8081
flask --app app.web run -p 8080
```

Square API version pinned: `2026-09-16` (override with `SQUARE_API_VERSION`).
Endpoints used: `oauth2/authorize`, `oauth2/token`, `oauth2/revoke`, `v2/merchants/me`,
`v2/locations`, `v2/payments`, `v2/payments/{id}`, `v2/refunds`.

## Expense management (switched off until verified)

Expense pages live under `/expenses` and stay hidden unless the environment variable
`EXPENSES_ENABLED=1` is set, so merging this code changes nothing for current users.

- Roles: Owner (the account owner), Accountant, Branch Manager and optional Expense Staff, given
  per team member on **Expenses → People**. Sales access and expense access are separate; a person
  invited "for expenses only" can't open any sales page or export.
- Workflow: Draft → Pending review → Approved / Rejected / Needs correction. A returned expense is
  corrected and sent again under the same reference. Nobody reviews their own expense; returning or
  rejecting needs a reason; an expense with no receipt can only be approved by the owner.
- Shared expenses are entered once and split between branches (equal, percentages or fixed amounts,
  in fils; leftover fils go one at a time in branch order). Reports add up branch shares only.
- History: every action goes into `exp_events`, which database triggers make append-only and which
  is chained with SHA-256 fingerprints (checked on **Expenses → History**). Approved expenses and
  receipts can't be changed or deleted.
- Receipts: `app/receipts.py`. Live: a private, encrypted Backblaze B2 bucket through its S3 API
  (`RECEIPT_STORE=s3`, `RECEIPT_S3_ENDPOINT`); Amazon S3 also works. The site checks the bucket is
  private, encrypted and versioned before storing, and opens a receipt only after the role/branch
  check, through a 60-second link to that exact file version. The `local` store is for development
  only (**Render's own disk is wiped on restart**). Setup steps and costs: `docs/expense-launch-setup.md`.
- Advances (petty cash) are not expenses; balance = given - approved expenses from it - cash returned.
  Personal-funds expenses create an amount owed; reimbursements clear it without adding to totals.
- Month-end: accountant or owner closes a month (no open items allowed); only the owner reopens it
  or records an adjustment, always with a reason. Reports, Excel and PDF include adjustments.
- Partner accounts: withdrawals and management pay are recorded separately from expenses; an
  available balance appears only after the owner records figures both partners agreed.
- VAT per expense (optional "includes 5%" calculation, `VAT_RATE_BP`), recurring expenses (become
  drafts on their due date, once), duplicate check (same supplier + amount within 3 days, or the
  same receipt file), PDF export (built in, no new library) and a Sales vs expenses page that shows
  an operating result, never net profit.
- Assumptions to confirm: AED, 5% VAT, one company per Square account and one branch per shop (the
  "Create from my Square shops" button; more can be added by hand), the default category list.
