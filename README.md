# Square POS Sales: Multi-Shop Sales & Expense Platform

**A multi-user web platform that collects cash and card sales from several Square Point of Sale accounts, shows them on a live dashboard, and keeps Excel reports up to date automatically.** An optional expense module adds approvals, receipts and a month-end close.

I designed and built it to run the daily sales reporting for real shops in the UAE. This public version is a **showcase copy**: business names, domains and settings have been replaced, it has no real sales data, and it runs completely on a built-in **mock Square server** with fake shops.

**Author:** [Heba Daher](https://github.com/HebaDaher) · Computer Science, Canadian University Dubai

---

## Why it is interesting

| Area | What the project does |
|---|---|
| **Correctness with money** | Every payment and refund is stored once by its Square ID, so syncs are safe to repeat. A shop's sync is saved completely or not at all. Different currencies are never added together. A payment Square doesn't identify is never guessed: it goes to a *Needs review* list. |
| **Near-real-time sync** | Checks Square every minute for new or changed sales, re-reads a safety window, and backs off on `429` responses using `Retry-After`. After any gap it re-checks recent days in full. |
| **Security** | Square OAuth (no Square passwords), Argon2id password hashing (OWASP settings), two-step verification (TOTP, RFC 6238) with hashed recovery codes, encrypted tokens, CSRF protection, session time-outs and per-shop access for invited team members. |
| **Audit trail** | Expense history is append-only, enforced by database triggers, and chained with SHA-256 fingerprints so tampering is detectable. |
| **Reliability** | Encrypted (AES-256-GCM) backups to a separate private repository, a restore check, and a rule that never uploads a backup before the existing one has loaded, so history can't be overwritten with an empty database. |
| **Real-world constraints** | In the UAE, Square only *records* card payments taken on a bank machine, so the app lets the owner map those "Other" payment names (e.g. "Visa") to card money. Business days can have a cut-off (e.g. a shop that closes at 2 a.m.). |
| **Testing** | 200+ automated tests (pytest) against a simulated Square API with 4 merchants in 4 currencies and switches that inject failures. |

## Architecture

```mermaid
flowchart LR
    subgraph Users
      O[Owner] --- T[Team members<br/>per-shop access]
    end
    Users -->|HTTPS| W[Flask web app<br/>app/web.py]
    W --> A[Auth · MFA · CSRF<br/>auth.py mfa.py security.py]
    W --> D[(SQLite<br/>payments · refunds · shops)]
    S[Scheduler + live sync<br/>scheduler.py live_sync.py sync.py] --> D
    S -->|OAuth, read-only| Q[Square API<br/>or mock_square/]
    D --> R[Reports<br/>reports.py]
    R --> X[Excel · PDF<br/>excel.py pdf.py]
    X --> OD[OneDrive app folder<br/>onedrive.py]
    D --> B[Encrypted backup<br/>backup.py]
    W --> E[Expenses module<br/>finance.py expenses.py receipts.py audit.py]
```

## Features

- **Connect many Square accounts** through Square's own sign-in page with read-only permissions (`MERCHANT_PROFILE_READ`, `PAYMENTS_READ`).
- **Dashboard** of cash, card, refunds and net totals per shop and per day, with sync status for every shop.
- **Excel exports:** choose the shops, a row per day, week, month or year, and a date range. A full workbook adds Daily, Weekly, Monthly, Yearly, an All Shops Summary with live formulas, and Needs Review sheets. Optional **OneDrive** sync keeps one file per month updated within minutes.
- **Teams:** invite people with access to only the shops they need. Sales access and expense access are separate.
- **Expenses** (optional, `EXPENSES_ENABLED=1`):
  - roles (Owner, Accountant, Branch Manager, Staff) and a review workflow in which nobody approves their own expense
  - shared costs split between branches, VAT, recurring expenses and duplicate detection
  - receipts in a private, encrypted, versioned bucket, opened through 60-second links
  - month-end close, partner accounts, and a "sales vs expenses" page

## Try it locally (no Square account needed)

```bash
pip install -r requirements-dev.txt

# run the test suite (200+ tests against the simulated Square API)
python -m pytest -q

# or run the app against the mock Square server
export SQUARE_BASE_URL=http://127.0.0.1:8081 MOCK_REDIRECT_URL=http://127.0.0.1:8080/oauth/callback
export SQUARE_APPLICATION_ID=sandbox-sq0idb-TESTAPP SQUARE_APPLICATION_SECRET=sandbox-sq0csb-TESTSECRET-abcdefghijkl
export MOCK_APP_ID=$SQUARE_APPLICATION_ID MOCK_APP_SECRET=$SQUARE_APPLICATION_SECRET
export TOKEN_ENCRYPTION_KEY=$(python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())")
export SESSION_SECRET=dev PUBLIC_BASE_URL=http://127.0.0.1:8080
python -m mock_square.server &        # simulated Square on :8081 (fake shops in USD, GBP, JPY, AED)
flask --app app.web run -p 8080       # open http://127.0.0.1:8080, sign up, then connect a fake merchant
```

## Repository layout

| Path | Purpose |
|---|---|
| `app/web.py` | routes, pages, sign-up/log-in, team access |
| `app/sync.py`, `app/live_sync.py`, `app/scheduler.py` | daily and minute-by-minute collection from Square |
| `app/square_client.py` | small Square REST client (OAuth, merchants, locations, payments, refunds) |
| `app/reports.py`, `app/excel.py`, `app/export.py`, `app/pdf.py` | totals, Excel workbooks and PDF reports |
| `app/auth.py`, `app/passwords.py`, `app/mfa.py`, `app/security.py` | accounts, Argon2id, TOTP, encryption, CSRF |
| `app/finance.py`, `app/expenses.py`, `app/receipts.py`, `app/audit.py` | expense module and audit chain |
| `app/backup.py`, `app/restore_check.py` | encrypted backups and restore check |
| `mock_square/` | simulated Square API with sample data and failure switches |
| `tests/` | pytest suite |
| [`docs/SETUP.md`](docs/SETUP.md) | full hosting, Square app and operations guide |

## Links

- **Repository:** https://github.com/HebaDaher/square-pos-showcase
- **Setup guide:** https://github.com/HebaDaher/square-pos-showcase/blob/main/docs/SETUP.md
- **Author:** [Heba Daher](https://github.com/HebaDaher)

## More projects by Heba

- [VERA](https://github.com/HebaDaher/vera-study): graduation project: verifiable, human-confirmed AI-assisted research data analysis (study tool + prototypes)
- [Meal Planner & Ingredient Checker](https://github.com/HebaDaher/meal-planner): HCI project: allergen and sugar checking for real packaged food, with usability tracking
- [SheetSender](https://github.com/HebaDaher/sheetsender): hosted web app that sends consented customers email or WhatsApp messages from one Excel file per shop
- [AI Medicine Recommender](https://github.com/HebaDaher/-aI-searching-for-medicine-part2-): Prolog knowledge base + Flask: ranks medicines by how many symptoms they match
- [Independent Set](https://github.com/HebaDaher/independentset): NP-completeness proof and greedy vs brute-force visualizer
- [0/1 Knapsack Visualizer](https://github.com/HebaDaher/01knapsack): animated dynamic-programming table, traceback and greedy counterexample
- [HCI Study Tool](https://github.com/HebaDaher/hci-study): interactive lessons on business-function analysis and screen design
- [File Transfer Application](https://github.com/HebaDaher/File-Transfer-Application): TCP client/server for uploading, downloading and listing files
- [Configurable FSM in VHDL](https://github.com/raafehmd/BCS-307-Digital-Systems-Project) (team project, BCS 307 Digital Systems): ROM-driven finite-state-machine core with four controllers. I worked on the vending-machine controller and its testbench, the traffic-light testbench and the configuration ROM
- [StreamVault](https://github.com/HebaDaher/StreamVault) (team project, Database course, Spring 2026): streaming and analytics web app with Java Servlets/JSP, MySQL and MongoDB. Original repository by Sara Ammar
