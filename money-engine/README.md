# AI Money Engine — MVP

An autonomous AI business system. A master (CEO) agent runs 24/7. It researches
low-capital online business opportunities, launches them as real websites that take
Stripe payments, runs marketing, sales, support and finance, and tracks real profit.
When the profit rules allow, it spawns child agents that each run their own business.
Every spend and every risky action goes through hard safety controls.

> **Honesty first.** The software is built and tested; this repository does not claim
> that it has earned money. Revenue enters the ledger only from paid Stripe Checkout
> Sessions (verified against Stripe's API) or from records the owner enters. In
> `development` mode the LLM can be mocked and sales simulated. Those records carry
> `simulated=true`, show a SIMULATED badge, and are excluded and *refused* in
> `production` mode.

## Architecture

```
                ┌──────────────── Dashboard (/)  ── owner: approve, pause, configure, kill switch
                │
 FastAPI (app/api.py) ── /s/<slug>/ public business sites ── /webhooks/stripe
                │                                   │
           PostgreSQL  ◄──── tasks / ledger / audit ────►  Worker (app/worker.py, 24/7 loop)
                                                          │
            CEO agent (ceo.py): schedules every agent, evaluates, pauses losers, records lessons
              ├─ Research agent (research.py)   opportunities → 9-criterion score → select
              ├─ Builder agent (builder.py)     plan → brand → product → landing page → Stripe link
              ├─ Marketing (operations.py)      SEO articles, sitemap
              ├─ Sales (operations.py)          opt-in follow-ups; cold outreach only with approval
              ├─ Support (operations.py)        answers inquiries, escalates refunds/legal
              ├─ Finance (operations.py)        Stripe sync, fees, profit share to parent
              └─ Agent factory (factory.py)     template → child agent, enforces expansion rules
     Every action goes through app/safety.py (permissions, limits, approvals, kill switch, audit)
     and app/llm.py (provider abstraction plus cost tracking for every call)
```

| Module | Responsibility |
|---|---|
| `app/models.py` | Schema: agents, opportunities, businesses, content, leads, inquiries, transactions, tasks, memory, approvals, audit log, API usage, policy, system state |
| `app/safety.py` | Role→tool permissions, per-agent and global spend limits, budget, LLM rate limit, approval workflow, kill switch |
| `app/finance.py` | Idempotent ledger, P&L, policy split (reinvest / operating / owner), treasury, fraud flags, profit share |
| `app/llm.py` | Anthropic (official SDK, structured JSON output) / OpenAI / mock (dev only); records cost of each call as an expense |
| `app/integrations/` | Stripe (payment links, session sync, webhook signature), SMTP, static site publisher |
| `app/worker.py` | DB-backed queue, `FOR UPDATE SKIP LOCKED` claims, retries with exponential backoff, stale-task recovery, heartbeat |

### Agent lifecycle
`research` → `building` → `operating`. During operating, the CEO rotates finance sync
(15 min), support (when inquiries are open), sales (6 h) and marketing (daily).
Once an hour the CEO evaluates every agent:
- It pauses an agent whose loss exceeds `max_loss_per_agent` after `loss_grace_days`, or whose budget is exhausted.
- It marks an agent failed after `max_consecutive_failures` failed tasks.
- It writes performance "lessons" (views, checkout clicks, profit) into memory. The research agent reads them next time.
- It asks the factory to spawn a child.

### Spawning rules (all must pass; see `factory.spawn_eligibility`)
Kill switch off · autonomous spawning on · `max_agents`, `max_depth`, `max_children_per_agent` and cooldown not exceeded ·
available reinvestment ≥ `new_agent_budget` · operating reserve ≥ last-30-day expenses ·
parent operating profit ≥ `min_agent_profit_to_spawn` · in production, the network must have real (non-simulated) revenue.
If `new_agent_budget` ≥ `approval_threshold`, the owner must approve the spawn.
A child receives the parent's best unused, non-duplicate, low-risk opportunity. It has its own ID, budget,
workspace folder, ledger rows and logs. It sends `parent_profit_share_pct` of its profit to the parent.
Agents replicate configuration and workflows, never the model.

### Why the first businesses are digital products
The MVP selects only opportunities with `fully_automatable=true`, meaning AI-written guides, templates and toolkits.
The system can deliver these itself: after payment, Stripe redirects to `/s/<slug>/thanks`. That page verifies
the session with Stripe, records the sale and shows the product. Service businesses (for example websites for
clients) are still researched and scored. Selecting one needs owner approval (`human_fulfilled_service`),
because a person must deliver the work.

## Website hosting
`SITE_HOST=cloudflare_pages` publishes each business as its own Cloudflare Pages project. Every site gets
a free HTTPS address, `https://<business-name>.pages.dev/`. The engine creates the project through Cloudflare's API
and uploads the pages with Wrangler. It redeploys whenever the marketing agent adds an article. The free plan allows 100
projects per account. During your first 48 hours on Pages, Cloudflare limits how many new projects you can create.
`SITE_HOST=local` serves the sites from this server at `/s/<slug>/` instead.

Cloudflare's Pages docs list no ban on selling (I checked the published limits page). I couldn't read Cloudflare's
general terms from the build environment, so read them yourself before going live.
**Why not GitHub Pages:** GitHub's rules say Pages "is not intended for or allowed to be used as a free web-hosting service
to run your online business, e-commerce site, or any other website that is primarily directed at either facilitating
commercial transactions…". The code can still live on GitHub.

The sites are static, so what works depends on whether this engine's server is reachable from the internet
(an `https://` `PUBLIC_BASE_URL`):

| | Engine server public | Engine on a private machine |
|---|---|---|
| Buy button | Goes through `/s/<slug>/buy` (counts clicks), then to Stripe | Goes straight to Stripe |
| After payment | Download page `/s/<slug>/thanks` (checked with Stripe) | Stripe confirmation page, then the worker **emails** the product (needs `SMTP_*`) |
| Contact / signup | Forms post to the engine; the support agent answers | `mailto:` link to `SUPPORT_EMAIL`, no signup form |
| Page views | Counted by a 1×1 pixel | Not counted |

If neither a public server nor SMTP is configured, the builder **won't enable payments**, because nobody could receive
what they paid for.

The agents themselves still need a machine that is always on, such as a small VPS or a computer you leave running.
Cloudflare hosts only the websites.

## Full autonomy ("god mode")
The Render blueprint sets `AUTONOMY=full`, `HARD_DAILY_SPEND_CAP=20` and `AUTO_START_BUDGET=10`:
- The first agent starts by itself as soon as the AI key is set.
- There are no approval prompts for spending or spawning, and the network may grow to 20 agents.
- Total spending can never exceed the hard daily cap. The cap is set on the server, and the dashboard cannot raise it.
- Each agent's budget and daily limit still apply, and the emergency stop still works.
- Cold emails to strangers, legal commitments, refunds, account ownership changes and service businesses that need a
  person still wait for your approval. These protect you legally, so autonomy never skips them.

You can switch autonomy off on the dashboard (Policy → Full autonomy).

## Safety controls
- **Kill switch**: the dashboard's EMERGENCY STOP blocks all spending and task execution and cancels queued tasks.
- **Spending**: each agent has a daily limit and a total budget. There is also a global daily limit. Any spend ≥ `approval_threshold` needs owner approval.
- **Approvals are always required for**: cold outreach email, legal commitments, account ownership changes, refunds, large payments, service businesses, and spawns above the threshold.
- **Permissions**: each role has its own tool set. For example, sales cannot create payment links, and only the factory can spawn.
- **Audit**: every allowed and denied decision is logged. Audit entries, approvals and notifications survive even when the surrounding task rolls back.
- **Fraud and duplicates**: the system flags sale spikes, refund ratios above 30% and velocity bursts. Network-wide similarity checks block duplicate niches and businesses.
- **Secrets** live only in environment variables. They are never stored in the DB or returned by the API, which shows configured / missing only.
- **Email** follows anti-spam basics: unsubscribe link, postal address and List-Unsubscribe header. The system never sends cold outreach on its own.

## Credentials you must provide

| Variable | Needed for | Without it |
|---|---|---|
| `ANTHROPIC_API_KEY` (or `OPENAI_API_KEY` + `LLM_PROVIDER=openai`) | All agent thinking | Production cannot run; dev can use `LLM_PROVIDER=mock` |
| `STRIPE_SECRET_KEY` | Payment links and revenue sync | Businesses publish sites but cannot take payments (`site_published`) |
| `STRIPE_WEBHOOK_SECRET` | Instant revenue via `/webhooks/stripe` | Polling sync every 15 min still works |
| `SITE_HOST=cloudflare_pages`, `CLOUDFLARE_ACCOUNT_ID`, `CLOUDFLARE_API_TOKEN` (permission: Account › Cloudflare Pages › Edit) | Public websites on `*.pages.dev` | Sites are served by this server (`SITE_HOST=local`) |
| `PUBLIC_BASE_URL` (https, public) | Download page, forms, click/view tracking | Products are delivered by email instead (see Website hosting) |
| `SMTP_*`, `BUSINESS_POSTAL_ADDRESS`, `SUPPORT_EMAIL` | Product delivery by email, support replies, opt-in emails | Replies stored as `drafted`; with no public server, payments stay off |
| `ADMIN_TOKEN` | Dashboard/API auth (required in production) | Dev only: API open |
| `NOTIFY_WEBHOOK_URL` | Slack/Discord/n8n alerts | Alerts appear only on the dashboard |

The default model is `claude-opus-5-5` at `LLM_EFFORT=low`. Set `LLM_MODEL` and the two price variables to
change model and cost tracking. On supported models, server-side refusal fallbacks are on (`LLM_FALLBACKS=off` disables them).

## Run it on your Mac (free, 24/7 while the Mac is on)

Open **Terminal** (Spotlight → "Terminal") and paste:
```bash
curl -fsSL https://raw.githubusercontent.com/santoshshah35/js/main/money-engine/mac/install.sh | bash
```
The installer:
- puts everything in `~/MoneyEngine`, including its own Python and Node.js, so you don't need to install anything first;
- asks for your keys with the input hidden;
- starts the engine and opens the dashboard at http://localhost:8000. It prints the dashboard password.

After that, a login item starts the engine whenever you log in, restarts it if it stops, and keeps the Mac awake
while it runs. Keep the Mac plugged in. A MacBook with its lid closed sleeps unless an external display is attached.
Run the same command again to update; your settings and data are kept. Add `--reconfigure` (as `| bash -s -- --reconfigure`)
to enter your keys again. Stop or start the engine with `~/MoneyEngine/stop.sh` and `~/MoneyEngine/start.sh`.

The installer asks which AI the agents use:
- **Google Gemini:** free tier, the default. Get a key at aistudio.google.com/apikey. The engine picks the newest
  Flash model automatically (override with `GEMINI_MODEL`). Free-tier limits are small, so agents pause and retry
  when a limit is hit. Google may use free-tier data to improve its products.
- **Anthropic Claude:** paid, best quality.

Your Mac isn't reachable from the internet, so set these up for customers:
- **Cloudflare keys:** the business websites go on Cloudflare Pages.
- **Gmail + app password:** buyers receive their product by email. Without email, payments stay off.
- You don't need a Stripe webhook: the engine checks Stripe for new payments every 15 minutes.

## Go live on Render (24/7)

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/santoshshah35/js)

`render.yaml` (repository root) creates one always-on web service and a PostgreSQL database. The web service runs the
dashboard, the sites and the worker together (`EMBEDDED_WORKER=true`). Render lists every resource and its monthly
price, and you approve before anything is created. The web service uses the `starter` plan because the free plan
sleeps when idle, which would stop the agents.

1. Sign up at render.com with your GitHub account.
2. Click the button above, or in Render choose **New → Blueprint** and pick this repository.
3. Paste your keys when Render asks: `ANTHROPIC_API_KEY`, `STRIPE_SECRET_KEY`, and the two Cloudflare values.
   You can leave some blank and add them later under the service's **Environment** tab.
4. Click **Apply**. The first build takes a few minutes.
5. Open `https://money-engine.onrender.com` (Render shows the exact address). Copy `ADMIN_TOKEN` from the
   **Environment** tab, paste it into the dashboard's token box, then create your first agent with a small budget.
6. In Stripe, add a webhook to `https://<your-address>/webhooks/stripe` (events `checkout.session.completed` and
   `charge.refunded`). Put its signing secret in `STRIPE_WEBHOOK_SECRET`.

## Run it

**Development (no keys needed; everything simulated is labeled):**
```bash
cd money-engine
pip install -r requirements.txt
export MODE=development LLM_PROVIDER=mock
uvicorn app.api:create_app --factory --port 8000 &   # dashboard: http://localhost:8000
python -m app.worker                                 # the 24/7 loop
```
Create a root agent on the dashboard. Within a few ticks it researches, builds and publishes a site.
Use "simulate sale" to exercise finance and spawning.

**Tests:** `python -m pytest -q`

**Production on a VPS (24/7):**
```bash
cp .env.example .env    # set MODE=production, ADMIN_TOKEN, POSTGRES_PASSWORD, API keys, Stripe, PUBLIC_BASE_URL
docker compose up -d --build
```
Put a reverse proxy with HTTPS (Caddy or nginx) in front of port 8000 and point a domain at it.
In Stripe, add a webhook to `https://<domain>/webhooks/stripe` for `checkout.session.completed` and `charge.refunded`.
Then create one root agent with a small budget, for example $10. Leave `require_real_revenue_before_spawn` on
until that first agent has earned real money.

## Owner API (Bearer `ADMIN_TOKEN`)
`GET /api/overview`, `/api/timeseries`, `/api/agents`, `/api/businesses`, `/api/opportunities`, `/api/tasks`,
`/api/transactions`, `/api/approvals`, `/api/audit`, `/api/notifications`, `/api/inquiries`, `/api/policy` ·
`POST /api/agents` · `PATCH /api/agents/{id}` · `POST /api/agents/{id}/{pause|resume|terminate|spawn|run}` ·
`POST /api/approvals/{id}/{approve|reject}` · `PUT /api/policy` · `POST /api/kill-switch` ·
`POST /api/transactions/manual` (owner-entered real income or expenses, deduplicated by reference) ·
`POST /api/leads/import` · `POST /api/worker/tick` · `POST /api/dev/simulate-sale/{id}` (dev only, 403 in production)

## Known limits / next steps
- Research relies on the LLM's knowledge, not live market data. The next step is web search or keyword-volume APIs.
- SEO traffic needs a real domain and time. A new site rarely earns sales in its first weeks.
- One worker process is enough. The queue already supports several workers on PostgreSQL.
  Redis and n8n aren't required; n8n can consume `NOTIFY_WEBHOOK_URL`.
- Agent isolation is logical: separate workspace folder, ledger, budget, permissions and task stream.
  Running each agent in its own container would be a later step.
- The system does not pay infrastructure bills automatically. Enter hosting costs with `/api/transactions/manual`
  so that profit stays accurate.
