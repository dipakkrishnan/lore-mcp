# Architecture Simplification Plan (~72% Collapse)

> [!IMPORTANT]
> **Snapshot, not current.** Baseline measured against `main` @ `dd062d1c` (2026-11-06), which is now 75+ commits behind `main`; line counts, file paths and the cut list were **not re-checked** against current `main` (for example, desktop tests and `main.cjs` have since been reorganised). Re-measure before acting on any number below. The audit (`audit-2026-11-30.md`) counts 35,721 production lines and 108 CLI commands for the same commit; the 23-line and 106-vs-108 differences were not reconciled.
>
> At that commit: **35,698 lines** of production code + user skills (excluding 32,549 lines of tests and 36,911 lines of docs). This plan reduces the codebase to **~9,850 lines (-72.4%)** without a big-bang rewrite.

---

## Executive Summary & Surface Reduction

Lore's complexity is the compounding tax of three early bets that created dual runtimes everywhere:
1. **Per-user Cloudflare Worker deployment** (`lore/node/wrangler.jsonc` + `lore/deploy.py`, 1,222L) forced bundling `npm`, an `ELECTRON_RUN_AS_NODE` + `yargs` shim (`packaging/node.sh`), `wrangler`, fake D1/KV shims (`lore/node/src/hosted/{sql,kv}.ts`), and raw SQL-over-HTTP (`/owner/sql`) just to keep `*.yourlore.dev` and `*.workers.dev` sharing code.
2. **An OS-sandboxed local coding agent driving a CLI** (`app/desktop/src/agent.mjs` 1,303L + `@anthropic-ai/sandbox-runtime` + `LaunchKey` + 106 CLI subparsers in `lore/cli.py` 3,042L + 99 Electron IPC handlers + `state.cjs` 1,053L spawning `uv run lore` on every action) inflated CRUD and drafting into 14,623L of macOS-arm64-only desktop plumbing and a 7,167L `renderer.js`.
3. **Decentralized discovery & payment plumbing** (`dipakkrishnan/lore-marketplace` GitHub Issues + daily Action + N×3 MCP `discover` HTTP fan-out in `site/src/markets.js` + local cloned `bridge/` with throwaway EVM keys + circular service bindings across 5 Workers and 4 Durable Objects).

| Dimension | Before (`dd062d1c`) | After Simplification | Delta |
|---|---:|---:|---:|
| **Prod code + skills** | **35,698 lines** | **~9,850 lines** | **-72.4%** |
| **Cloudflare Workers** | 5 (+ `lore-qa`) | **2** (`lore-platform` + `lore-checkout`) | -60% |
| **Durable Object classes** | 4 (`LorePaidMCP`, `HostedStore`, `FeedbackQuota`, `BidBook`) | **1** (`TenantStore`) + 1 global D1 DB | -75% |
| **KV namespaces** | 1 per seller (`OAUTH_KV`) | **0** (SQLite inside DO/D1) | -100% |
| **Seller backends** | 2 (`*.yourlore.dev` DO + per-user `*.workers.dev`) | **1** (multi-tenant `lore-platform`) | -50% |
| **Agent / LLM loops** | 11 | **2** (`Capture/Recall` + `Query/Draft`) | -82% |
| **Buyer local setup** | Clone `bridge/`, fund EVM key, per-seller `--node` | **0 local code** (`https://yourlore.dev/mcp` + API key) | -100% |
| **Marketplace registry** | GitHub Issue → repo → daily cron → N×3 MCP fan-out | **1 D1 table** (`marketplace_listings` + FTS5) | Direct SQL |
| **CLI commands** | 106 subparsers (`lore/cli.py`, 3,042L) | **~12 commands** (~350L) | -89% |
| **Electron IPC & bundles** | 99 IPC + Electron + `uv` + wheels + `npm` + `wrangler` + `whisper.cpp` + `sandbox-runtime` | **0** (Web App `yourlore.dev/app` + optional thin CLI) | -100% |

---

## 1. Target Architecture

```mermaid
flowchart LR
  subgraph Clients
    Web["Web Browser (yourlore.dev /app, /@handle, /bids)"]
    BuyerAgent["Buyer Agents (Claude, Codex, Cursor)"]
    PersonalAgent["Personal Agents (Claude, ChatGPT, Grok)"]
    ThinCLI["Optional Thin CLI (Obsidian, ~/.claude, ~/.codex)"]
  end

  subgraph W1["Worker 1: lore-platform (yourlore.dev)"]
    Routes["SSR Pages + /app API + /events"]
    BuyerMCP["Unified Buyer MCP (/mcp)"]
    OwnerMCP["Personal Agent MCP (/agent/:store)"]
    Engines["2 Bounded LLM Engines (capture.ts, draft.ts)"]
    D1[("Global D1: stores, listings+FTS5, bids, ledger, sales")]
    DO[("TenantStore DO: 1 native SQLite per owner")]
  end

  subgraph W2["Worker 2: lore-checkout (checkout.yourlore.dev)"]
    Stripe["Stripe Connect + Prepaid Credits + Webhooks"]
  end

  Web --> Routes
  BuyerAgent --> BuyerMCP
  PersonalAgent --> OwnerMCP
  ThinCLI --> Routes
  Routes --> D1
  Routes --> DO
  BuyerMCP --> D1
  BuyerMCP --> Engines
  OwnerMCP --> DO
  Engines --> DO
  Routes -->|Service Binding| Stripe
  Stripe -->|PLATFORM_RPC Service Binding| Routes
```

### Key Architectural Decisions

1. **Keep 2 Workers (not 1) for Stripe secret isolation:**
   - **Worker 1 (`lore-platform`, `yourlore.dev`)** owns the Web App (`/app/*`, `/api/v1/*`), unified Buyer MCP (`/mcp`), Owner Personal Agent MCP (`/agent/:store_id`), edge-cached SSR pages (`/@:handle`, `/p/:id`, `/marketplace`, `/b/:id`), PostHog `/events`, and the 2 LLM engines. Uses path routing so we kill the `*.yourlore.dev/*` wildcard routing trap (keeping only a temporary redirect shim for legacy 12-char subdomains during migration).
   - **Worker 2 (`lore-checkout`, `checkout.yourlore.dev`)** stays pure WebCrypto + `fetch` (~550L, no `nodejs_compat`, no AI/markdown deps) as the sole holder of `STRIPE_SECRET_KEY`, webhook secrets, and `ACCOUNT_TOKEN_SECRET`. Talks back to `lore-platform` over one internal `PLATFORM_RPC` Service Binding — zero arbitrary-origin HTTP callbacks.
2. **Native DO SQLite + 1 Global D1 (zero shims):**
   - `TenantStore` DO uses `this.ctx.storage.sql` directly for per-owner private memories, drafts, inbox items, and OAuth tokens — deleting `hosted/sql.ts` and `hosted/kv.ts`.
   - Global D1 (`lore_platform`) holds `stores`, `marketplace_listings` (+ `marketplace_fts`), `bids`, `bid_answers`, `buyer_accounts`, `buyer_ledger`, `sales`, `views`, and `feedback` — making marketplace search and `/bids` <10ms SQL queries.
3. **Collapse 11 Agent / LLM Loops → 2 Bounded Structured Engines:**

| Current Loop(s) | Action | Target |
|---|---|---|
| `capture`, `synthesize`, `judge` (`JUDGE_TOOLS`), `lore-store` | **MERGE** | **Engine 1: `engines/capture.ts`** (structured JSON extraction + work/personal + sellable hint) |
| `publish`, `draftBidAnswer`, `runAnswer` (paid buyer proxy) | **MERGE** | **Engine 2: `engines/draft.ts`** (1–2 turn grounded JSON answer/refusal over FTS5-retrieved context; drops 6-turn D1-checkpointed Pi Agent) |
| `deploy` (`lore-enable-payments`), `setup` (`lore-onboard` RPG) | **UI FORM (0 LLM)** | Deterministic Settings & 3-step Onboarding forms |
| `nameRun` | **CODE (0 LLM)** | First 6 words of input / title |
| `checkin`, `evening`, `routine`, `lore-buy` | **DELETE** | Premature background nags & custom crons; `lore-buy` becomes `/mcp` tool schemas |

*Result: zero 60-turn OS-sandboxed `bash` coding agent, zero `@anthropic-ai/sandbox-runtime`, zero `LaunchKey`, zero filesystem-mutation prompt-injection surface.*

4. **Web-First App + Optional Thin Local CLI:**
   - Cloud OAuth/feeds (`Notion`, `Granola`, `Readwise`, `Substack`, `Medium`, `Bluesky`, `Blog`, `Letterboxd`, `Goodreads`), browser drag-and-drop exports (`ChatGPT`, `Claude`, `Google Maps`, PDFs, Markdown), and browser `MediaRecorder` → Whisper API (~$0.002–$0.006/min) all work cross-platform (Mac, Windows, Linux, mobile).
   - Only truly local sources (`Obsidian`, `~/.claude/projects/*/memory`, `~/.codex/memories`) need the optional thin `uv tool install lore && lore sync` companion CLI (~12 commands).

---

## 2. File-by-File Cut List

### DELETE Outright (22,223 prod + skills lines)
- **Per-user Cloudflare Deploy & Dual-Backend Shims (2,163L):** `lore/deploy.py` (1,222L), `lore/cloudflare.py` (138L), `lore/hosted.py` (208L), `lore/marketplace.py` (118L), `lore/node/wrangler.jsonc` (106L), `lore/node/src/hosted/{index,sql,kv,owner}.ts` (371L), `.github/workflows/deploy-qa.yml`.
- **Buyer Local Bridge & Skill (428L):** `bridge/src/index.ts` (307L) + `bridge/scripts/*`, `plugins/lore/skills/lore-buy/SKILL.md` (121L).
- **Feedback Relay Worker & Client (1,271L):** `feedback-relay/src/*` (614L), `feedback-relay/wrangler.jsonc`, `.github/workflows/deploy-feedback-relay.yml`, `lore/feedback.py` (417L), `lore/usage.py` (240L).
- **Excess Agent Loops, Automation & Skills (2,493L):** `lore/automation.py` (877L), `lore/blueprint.py` (264L), `plugins/lore/skills/{lore-onboard,lore-enable-payments,lore-check-in,lore-synthesize,lore-capture,lore-publish,lore-store}/**` (1,352L).
- **Electron Monolith & Bundled Runtimes (14,623L):** `app/desktop/src/**` (14,366L across 26 files including `renderer.js` 7,167L, `agent.mjs` 1,303L, `state.cjs` 1,053L, `main.cjs` 885L), `app/desktop/packaging/**` (257L), `app/desktop/forge.config.js`.
- **Desktop/CLI Glue Replaced by Server API (1,245L):** `lore/{snapshot,ui,cards,bids,collection,capture,signin}.py`.

### COLLAPSE / MERGE (12,645L → ~9,050L)
- `lore/node/src/*.ts` (2,700L) + `site/src/*.js` (2,020L) → **`platform/src/` (~4,300L)**: `tenant.ts`, `catalog.ts`, `buyer-mcp.ts`, `owner-mcp.ts`, `pages.ts`, `engines/{capture,draft}.ts`, `api.ts`, `connectors.ts`.
- Deleted `app/desktop/src/` (14,366L) → **`web/src/` (~2,800L)**: ~12 modular files (<300L each).
- `lore/{cli,store,sources,inbox,agents}.py` (7,925L) → **Thin `cli/` (~1,950L)**: ~12 commands (`login`, `logout`, `status`, `sync`, `import`, `capture`, `search`, `memories`, `export`, `serve`) + local folder readers only.

### KEEP (~800L)
- **`checkout/src/*.ts` (652L → ~550L)**: Worker #2 (`lore-checkout`), adding prepaid credit packs + 1-way `PLATFORM_RPC` Service Binding.
- **`lore/mcp.py` (243L)**: Offline/self-host `lore serve` escape hatch.
- **`lore/node/src/seal.ts` (44L)**: Preserved for optional Hybrid E2EE mode.

---

## 3. Four-Phase Migration Plan

> [!TIP]
> **Sequence note:** Do **not** execute all 4 phases before validating market demand. See [fusion-plan.md](./fusion-plan.md) for the **Stage 0 (7–10 day) Hypothesis Test** that ships browser-first bid answering + Taste Oracles + `/mcp` first, then executes Phases 1–4 below once real buyers pay.

1. **Phase 1 — Unify Cloud Backend & Kill GitHub Registry (Weeks 1–2):**
   - Stand up `lore-platform` with global D1 + `TenantStore` DO. **Existing `*.yourlore.dev` store data does not migrate by itself:** `HostedStore` lives in the Worker script `lore-hosted` (`lore/node/wrangler.hosted.jsonc`), and `renamed_classes` only renames a class *within one script*. Pick one of:
     - **(a) Deploy `lore-platform` as the existing `lore-hosted` script** (rename the script's role, keep its Durable Object namespace) and apply a `renamed_classes` migration `HostedStore → TenantStore` there; or
     - **(b) Create `lore-platform` as a new script** and use a `transferred_classes` migration (`from: HostedStore`, `from_script: lore-hosted`, `to: TenantStore`) in the new script's config. Cutover order: deploy the new script with the migration and bindings → verify a sample store reads its SQLite data as `TenantStore` → move the `*.yourlore.dev` route and service bindings to `lore-platform` → only then remove the class from `lore-hosted`.
     - **Before either:** export every store (`lore export`) or snapshot the Durable Object data, and keep the previous script and routes deployable so the cutover can be rolled back. Exact `transferred_classes` semantics should be confirmed against current Cloudflare docs before Phase 1 starts; this plan has not tested them.
   - Fold `yourlore-site` + `feedback-relay` `/events` into `lore-platform`; migrate `BidBook` DO → D1 `bids`/`bid_answers`; seed D1 `marketplace_listings` and archive the GitHub Action.
   - Add `POST /accounts/rebind` on `lore-checkout` so existing Stripe Connect `acct_*` metadata rebinds from `*.workers.dev` → `https://yourlore.dev/s/<store_id>`.
   - *Exit criteria:* 5 → 3 Workers; new sellers go live with zero Cloudflare account.
2. **Phase 2 — Unified Hosted Buyer MCP (`https://yourlore.dev/mcp`) & Kill `bridge/` (Weeks 3–4):**
   - Add non-withdrawable Stripe prepaid credit packs ($10/$25/$50) in `lore-checkout` → `PLATFORM_RPC` credits D1 `buyer_accounts.balance_cents`.
   - Ship stateless `POST https://yourlore.dev/mcp` (`search_catalog`, `get_publication`, `ask_seller`, `place_bid`, `check_bid`) supporting `Bearer lore_buyer_<key>` AND optional x402 `PAYMENT-SIGNATURE`.
   - Replace 6-turn `answer.ts` with Engine 2 (`engines/draft.ts`); run `lore migrate-store` for existing `*.workers.dev` stores; delete `bridge/`, `lore/deploy.py`, `lore/cloudflare.py`, `lore/node/wrangler.jsonc`.
   - *Exit criteria:* 3 → **2 Workers**; any buyer agent connects to 1 URL and buys across sellers in <500ms.
3. **Phase 3 — Collapse 11 Loops → 2 Engines & Launch `yourlore.dev/app` (Weeks 5–7):**
   - Ship `engines/capture.ts`, `engines/draft.ts`, cloud connectors, browser voice → Whisper API, and modular Web App (`yourlore.dev/app`).
   - Ship one-click `~/.lore/lore.db` importer preserving all 24-char `public_id`s so existing `/p/<id>` links never break.
   - *Exit criteria:* Landing → capture → publish → Stripe Connect → first paid MCP call in <3 min in any browser.
4. **Phase 4 — Decommission Electron Monolith & Ship Thin CLI (Week 8):**
   - Trim `lore/` CLI to ~12 commands (~2,200L); delete `app/desktop/**`, `lore/automation.py`, `lore/blueprint.py`, `lore/snapshot.py`, and `plugins/lore/skills/*`.
   - Point `/download` to `yourlore.dev/app` with optional `uv tool install lore` for Obsidian / Claude Code / Codex sync.
   - *Exit criteria:* Prod codebase ≤10,500L; CI runs in <60s.

---

## 4. Hard Tradeoffs & Explicit Mitigations

1. **Private-Memory E2EE Sovereignty:** Published pieces/oracles are already plaintext on Cloudflare; only private memories shift to a standard SaaS trust model (physical per-tenant `TenantStore` DO isolation + zero-retention LLM APIs + 1-click `lore export`/delete). *Escape hatch:* If private-memory E2EE proves non-negotiable for top sellers, keep **Hybrid Mode** (`seal.ts` + local CLI `~/.lore/lore.db` for private memories, hosted platform for approved oracles/marketplace/bids — still cuts ~65% of the codebase).
2. **Stripe Stored-Value & Chargeback Risk on Prepaid Credits:** Keep Connect **Direct Charges** for human browser web purchases and ≥$50 bids (funds never touch Lore's balance). For high-frequency MCP API calls, sell strictly **non-withdrawable, non-transferable API usage credits** (like OpenAI/Anthropic credits, never a cash wallet) with a 7–14 day payout hold before seller Connect transfers, $25 first-time pack cap, and Stripe Radar — or use Stripe Billing Metered Usage on a saved card.
3. **Platform LLM & Transcription Costs:** Shifts Workers, Whisper (~$0.002–$0.006/min), and hosted LLM inference onto Lore. Offset with a 10–15% marketplace take rate on paid bids/queries and per-tenant rate limits.
