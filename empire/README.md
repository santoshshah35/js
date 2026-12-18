# Autonomous Digital Business Network (MVP)

A self-hosted system of AI agents that **research → build → QA → launch → market → sell → account → reinvest → spawn**
digital-product businesses, within hard financial and permission limits set by the owner.

Digital products only. No inventory, shipping, or physical fulfilment: the scorer rejects those ideas outright.

## What works today

| Lifecycle step | Implementation | Status |
|---|---|---|
| Market research | `app/research/` collects evidence from Reddit, Hacker News, Stack Exchange and Google Autocomplete. Claude turns it into opportunities, and each one must cite collected evidence IDs. Live web search checks competitors, and any competitor URL the search did not actually return is dropped. | Working. Needs `ANTHROPIC_API_KEY` |
| Opportunity scoring | `app/research/scoring.py` scores deterministically from the evidence: demand, pain, willingness to pay, competition, feasibility, recency and acquisition. It hard-rejects physical goods, high-liability niches, and product kinds the system can't build yet. | Working |
| Product creation | `app/products/builder.py` builds three kinds: a **guide** (multi-chapter ebook, HTML + Markdown), a **spreadsheet template** (real `.xlsx` with working formulas), and a **web tool** (self-contained HTML/JS app). Each one also gets a brand identity and a zipped delivery bundle. | Working |
| Quality testing | `app/products/qa.py` runs placeholder detection, length and structure checks, xlsx and formula validation, a headless-browser run of web tools (it fails on JS errors), and an independent model review. Failures loop back to the builder with feedback, up to 3 attempts, and then the business is marked failed rather than shipping something weak. | Working |
| Website & storefront | `app/launch/` generates the landing page (headline A/B variants), blog, sitemap, and privacy, terms and refund pages. Sales copy is filtered for claims it can't back up, such as testimonials, customer counts or income claims. | Working |
| Payments | Gumroad and Lemon Squeezy: listing verification, sales sync from their APIs, and sale webhooks (Lemon Squeezy HMAC signature, Gumroad secret Ping URL). The platform delivers the file automatically on purchase. | Working. Needs your account |
| Marketing | `app/growth/` does keyword research, then writes SEO articles and **auto-publishes them to the business's own site**. It drafts social and community posts for **owner approval**, because posting needs your accounts and communities have self-promotion rules. | Working |
| Sales | `app/sales/` tracks the funnel with a cookieless, daily-rotating visitor hash and bot filtering. It counts views, checkout clicks and leads (email capture requires consent), runs an A/B significance test (z-test, 95%) and diagnoses conversion problems. | Working |
| Finance | `app/finance/ledger.py` computes per-business P&L from real sales only (test-mode and refunded orders are excluded) minus fees and metered API, hosting and other costs. It splits profit into reinvest / reserve / owner shares by policy. | Working |
| Agent factory | `app/factory/spawner.py` funds a child business agent from reinvestment capital only when every gate passes (below). The child gets its own ID, budget, workspace, memory, permissions and four role agents, and inherits its parent's playbooks. | Working |
| Memory & learning | `app/memory.py` stores lessons, failures, experiments and playbooks per agent. They feed into research prompts and are inherited by children. | Working |
| 24/7 operation | Worker loop with retries and exponential backoff, crash recovery, a Redis tick lock, heartbeat, `/health`, kill switch and Docker `restart: unless-stopped`. | Working |
| Dashboard | Owner-only (HTTP Basic + CSRF origin check). Shows KPIs, revenue chart, rankings, the agent tree, memory, research reports with clickable evidence, approvals, the policy editor and the event log. | Working |

### Not in this MVP, stated plainly

* **Full SaaS products** (auth, subscription billing, multi-tenant database) are not built autonomously yet. Opportunities of that kind are rejected as "not yet buildable" rather than shipped half-done.
* **Creating the listing on Gumroad or Lemon Squeezy is an owner step.** Neither platform lets an API client create products or upload files, and the payout account, KYC and tax identity must legally be yours. The agent prepares everything (file, price, description, steps). You paste back the product ID and checkout URL, and the system verifies it through the API and takes over from there.
* **Domain registration, paid ads and email sending** are not automated. Paid ads stay off until a budget exists. Leads are captured with consent, but sending needs an email provider you choose.
* Real research sources weren't reachable from the build sandbox, so they are tested with recorded-shape mocks. Reddit sometimes blocks anonymous API traffic. Failures show up in the event log, and research refuses to run on fewer than 10 evidence items.

## Payment providers and Nepal (owner country)

Researched 2026-12-18. **None of these is confirmed for Nepal**, and the system never assumes one works:

| Provider | Finding |
|---|---|
| Gumroad | Pays out via PayPal and bank to 100+ countries per third-party sources. Nepal is not confirmed, and PayPal accounts in Nepal historically can't receive money. Check Settings → Payments. |
| Lemon Squeezy | Bank payouts to 79 countries plus PayPal to 200+. Nepal was not found in the visible bank list. Check the supported-countries page. |
| Stripe | Nepal is not listed as supported. Using it would need an entity in a supported country, which is a legal and tax decision for you. |
| Paddle | Supports most countries except a sanctions list. Unverified for Nepal, and not integrated. |

The listing approval shows this table, and only you can pick the provider, after confirming that you can actually withdraw from it.

## Expansion gates (all must pass)

A business may fund a child agent only if it is **live**, has **≥ N real sales**, has **net profit ≥ threshold**, its **reinvestment pool covers the child budget** (earlier grants are subtracted), its **reserve covers 30 days of its costs**, it is under the **agent and generation limits**, it has **no earlier child still pre-launch**, the **cooldown** has passed (it shortens as profit grows), and the research pool holds a **viable unclaimed opportunity**. The owner can disable expansion entirely.

Default split: **50% reinvest / 30% reserve / 20% owner**, configurable, and it must sum to 100.

## Safety model

* Agents **read** policy and never write it. Only owner-authenticated routes change policy, budgets or permissions.
* Env-level **hard caps** (`HARD_MAX_AGENTS`, `HARD_MAX_GENERATION`, `HARD_DAILY_API_USD`, `HARD_MAX_CHILD_BUDGET_USD`) clamp every policy value. Not even the dashboard can exceed them.
* Every model call is checked against the business budget and the daily API cap **before** it runs, and recorded at actual token cost after it runs.
* Budget exhaustion pauses the business. Repeated losses or no sales also pause it (thresholds are configurable). There's a global **kill switch**.
* Revenue comes only from signed webhooks or the platform API. If no model key is configured, agents block and report it. They never invent output.

## Run it free on GitHub (no server)

This mode puts the storefront websites on **GitHub Pages** and runs the agents every hour on **GitHub Actions**. Both are free for this public repository. The workflow is in `.github/workflows/empire.yml`.

| Part | Where it runs |
|---|---|
| Landing pages, blog, legal pages | GitHub Pages: `https://santoshshah35.github.io/js/<product>/` |
| Agents (research, build, QA, marketing, finance, spawning) | GitHub Actions, hourly |
| Memory and database | A free hosted Postgres, because Actions machines are wiped after every run. Product files are stored in the database too. |
| Sales | Pulled from the Lemon Squeezy or Gumroad API every hour, since a static site can't receive webhooks |
| Dashboard and approvals | Your own computer, connected to the same database. It is never published, because financial data must stay private. |

**Setup steps:**

1. **Free database:** create a project at [neon.tech](https://neon.tech) (free tier) and copy its connection string (`postgresql://…`).
2. **Repo secrets:** in GitHub, go to **Settings → Secrets and variables → Actions → New repository secret** and add:
   * `DATABASE_URL`: the Neon string
   * `ANTHROPIC_API_KEY`
   * `LEMONSQUEEZY_API_KEY` and `LEMONSQUEEZY_STORE_ID`, or `GUMROAD_ACCESS_TOKEN`
   * optional: `NOTIFY_WEBHOOK_URL`
3. **Pages:** go to **Settings → Pages → Build and deployment → Source: GitHub Actions**.
4. **Merge this code into `main`.** Scheduled workflows only run from the default branch, and Pages deploys only from it.
5. **Start it from your computer:** run the dashboard against the same database, then press **Start first business agent**:
   ```bash
   cd empire && pip install -r requirements.txt
   DATABASE_URL='postgresql://…neon…' OWNER_PASSWORD=pick-one DEPLOY_MODE=github \
   SITE_BASE_URL=https://santoshshah35.github.io/js uvicorn app.api.main:app
   # open http://localhost:8000  (user: owner)
   ```
   You can close the dashboard afterwards. The agents keep working hourly on GitHub. Open it again to approve listings and see results.
6. To run immediately instead of waiting for the hour, use **Actions → empire → Run workflow**.

**Limits of GitHub mode:**
* No checkout-click tracking, email capture or per-visitor A/B split on static pages. Sales still come in through the provider API.
* Sales show up within about an hour, not instantly.
* Because the repo is public, the Actions logs are public too. The worker logs only warnings and errors there (`LOG_LEVEL=WARNING`). Secrets are masked by GitHub. Real financial data lives only in your private database.

## Run it on a server

```bash
cp .env.example .env        # fill in the values
docker compose up -d --build
open http://localhost:8000  # user: owner / OWNER_PASSWORD
```

First run: check **Settings** (budgets, split, thresholds), then press **Start first business agent** on the overview. You can also set `auto_start_first_business`. The worker then runs research, build, QA and launch prep, and leaves a listing task under **Approvals**.

Local dev without Docker: `pip install -r requirements.txt && uvicorn app.api.main:app` plus `python -m app.worker` (SQLite by default).

Tests: `pytest`. The end-to-end test drives the whole lifecycle with a fake model, mocked HTTP and a test-signed webhook. That proves the pipeline logic, not real-world revenue.

### Credentials you need to supply

| Variable | Needed for |
|---|---|
| `ANTHROPIC_API_KEY` | everything the agents write or decide |
| `LEMONSQUEEZY_API_KEY` + `LEMONSQUEEZY_STORE_ID` + `LEMONSQUEEZY_WEBHOOK_SECRET` (or Gumroad `GUMROAD_ACCESS_TOKEN` / `GUMROAD_SELLER_ID` / `GUMROAD_PING_SECRET`) | listing verification, sales sync, webhooks |
| `PUBLIC_BASE_URL` | server mode only: a public HTTPS URL, so customers can reach landing pages and platforms can reach webhooks |
| `OWNER_PASSWORD`, `POSTGRES_PASSWORD` | dashboard and database |
| `NOTIFY_WEBHOOK_URL` (optional) | alerts for approvals, sales and errors |
