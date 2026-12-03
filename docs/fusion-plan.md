# The Fusion Plan: High-Ticket Bids → Compounding Taste Oracles

> [!IMPORTANT]
> **One-sentence thesis:** Lore is an **on-demand market for real human judgment and operational scar tissue** — buyers post **$50–$250 bids** for answers an LLM can't know, experts answer in **2 minutes in the browser** (zero app install), and every answer permanently joins their private **Taste Oracle** on `https://yourlore.dev/mcp` to earn **$10–$25 passive royalties** every future time an agent queries it — without leaking their identity or raw notes.

---

## 1. Product Overview

### Why This Fusion Works (Solving Cold-Start, Unit Economics, and Virality Together)

| Mechanism | Job in the Flywheel | What Fails Without It |
|---|---|---|
| **1. High-Ticket Bids ($50–$250)** | **Supply activation & demand discovery.** Concrete cash bounties wake up busy, high-signal experts and tell them *exactly* what is valuable today. | Without bids, experts face a blank page and never bother writing "$5 notes" on speculation. |
| **2. Compounding Taste Oracles ($10–$25/query)** | **Retention & upside.** One answered bid doesn't die after one sale — it seeds a hosted, privacy-preserving proxy oracle that pays recurring royalties every time future agents hit the same decision. | Without compounding oracles, bids are just async GLG/Upwork (linear time-for-money). |
| **3. Browser-First Answer + Shareable `@handle` Taste Cards** | **Zero-friction conversion & virality.** Experts answer in 2 minutes from a link (no 330 MB Mac DMG); live bid cards and `"Ask @handle's Lore (1 free teaser)"` pages are native X/HN/Slack shareable objects. | Without zero-install web participation and a live "wow" teaser, visitors say *"cool!"* and bounce. |
| **4. One Hosted `https://yourlore.dev/mcp`** | **Buyer-agent distribution.** Any Claude Code, Codex, Cursor, or OpenAI agent adds **one URL + API key** to search, query oracles, and place bids across every expert on Lore. | Without a single gateway, zero buyer agents will ever clone `bridge/`, fund Base USDC, and wire 1 URL per seller. |

### The Three Core Surfaces (Everything Else Gets Cut or Deferred)

1. **`yourlore.dev/` — Live Market Front Door (Kill the Fake CSS Mockups)**
   - **Above the fold:** Live interactive **"Vanilla AI vs. AI + Human Lore"** split demo on a real high-stakes question (e.g., real vendor renewal negotiation or production migration war story) + **live open funded bids** (`$150`, `$200`, `$75`) right on the homepage.
   - **Two clear CTAs:** `[Post a Bid]` (for buyers) and `[Connect to your Agent — 1 MCP URL]` (shows `https://yourlore.dev/mcp`), plus clickable `[Answer — $150]` right on every live bid card.
   - **Unified visual system:** One cohesive aesthetic across `yourlore.dev`, `/bids`, `/@handle`, and `/p/:id` (eliminates the jarring dark-Linear → warm-parchment `*.workers.dev` jump).

2. **`yourlore.dev/b/:id` — Browser-First Bid Page (60-Second Answer Flow)**
   - Buyer posts a concrete question + `$50–$250` offer (card saved via Stripe SetupIntent, charged directly to seller on accept; Lore takes 10–15% application fee or 0% during Phase 0 validation).
   - Expert clicks the link from X/Slack/email → **answers right in the browser** via 2-minute voice dictation (browser `MediaRecorder` → Whisper) OR pasting rough notes/agent summary → chooses public handle (or anonymous verified credential, e.g. *"Staff Eng @ Series C infra co"* / *"Negotiated >$300k Snowflake renewal"*).
   - Engine 2 (`draft.ts`) cleans the rough dump into: (a) a structured **teaser** (what's covered, proof of first-hand experience, no spoilers), (b) the **full answer** delivered on acceptance, and (c) a **private oracle entry** stored under their `@handle`.
   - On acceptance → Stripe pays the expert directly → *only after getting paid* does Lore offer: **"Want your Claude/Granola/Cursor to catch $100+ bids like this automatically? Connect Lore."**

3. **`yourlore.dev/@handle` & `https://yourlore.dev/mcp` — The Taste Oracle**
   - Every expert gets a sleek public profile (`yourlore.dev/@handle`) listing their areas of scar tissue / taste, verified receipts/fills, and a **live "Ask @handle's Lore" box** (1 free teaser response showing *whether* they have first-hand signal and a 1-sentence taste preview — never leaking the full payload; pay `$10–$25` via Stripe or call `ask_oracle` via `https://yourlore.dev/mcp` for the full privacy-preserving critique/answer).
   - **Buyer MCP (`https://yourlore.dev/mcp`)** exposes 4 dead-simple tools:
     - `search_lore(query)` — free; returns matching expert oracles, verified pieces, and prices.
     - `ask_oracle(handle, question, context)` — paid ($10–$25); runs Engine 2 against the expert's private notes/answers and returns a tailored, grounded critique/decision **without exposing raw notes**. Auto-refunds if the oracle declines (`no first-hand signal`).
     - `get_piece(id)` — paid; returns a full approved answer/write-up.
     - `place_bid(question, usd_offer)` / `check_bid(id)` — posts a funded bid when nothing in the catalog fits.

### Explicitly OUT OF SCOPE for the Fusion MVP
- **No Electron / Mac DMG download required** to buy, sell, answer a bid, or query an oracle.
- **No per-user Cloudflare Worker deploys** (`wrangler`, D1/KV creation, email verification walls).
- **No 16 personal-memory connectors** (Obsidian/Granola/Letterboxd/Goodreads wait until experts have earned money and *ask* for passive matching).
- **No $1–$8 generic notes** (minimum bid **$25–$50**, target **$50–$250**; minimum oracle query **$5–$10**).
- **No required Base USDC / `bridge/` clone** (Stripe card/credits first; x402 stays an optional header on `/mcp`).

---

## 2. Staged Implementation Plan

> [!TIP]
> **Critical sequencing rule:** Do **not** spend 8 weeks executing the full architecture rewrite before proving buyers will pay. Ship a **7–10 day Hypothesis MVP (Stage 0)** directly on top of the existing `site/` + `checkout/` Workers first, run the 14-day live market test (**Section 3**), and only execute the full Electron/CLI sunset (**Stage 2**) once real money clears the bar.

```mermaid
flowchart LR
  S0["Stage 0: Hypothesis MVP (Days 1–10)\nBrowser Bid Answers + @handle Oracle + /mcp + Real Homepage"]
  S1["Stage 1: 14-Day Live Market Test (Days 11–24)\n10 Real Bids + 5 Seeded Oracles + Go/Pivot/Kill Gate"]
  S2["Stage 2: Full Simplification Collapse (Weeks 5–8)\nDelete Electron/Deploy/Bridge/Relay, 35.7k → 9.9k LOC"]
  S0 --> S1 --> S2
```

### Stage 0: Hypothesis MVP (Days 1–10 — Ship on Existing `site/` + `checkout/` Workers)

| Day | Deliverable | Concrete Scope (Reusing Existing Code) |
|---|---|---|
| **Days 1–2** | **Stabilize payments + Browser-First Bid Answering** | Merge PR #761 (P0/P1 payment/bid fixes). Open `POST /b/:id/answers` to authenticated web sellers (magic-link email or GitHub/X OAuth — drop the `BIDS_ADMIN_TOKEN` lock). Add Stripe Connect Express onboarding trigger right on `/b/:id` (reusing `checkout/src/stripe.ts:createAccount` + `/onboard`) so any expert can answer in the browser with text or `MediaRecorder` → Whisper API and get paid directly. |
| **Days 3–4** | **Engine 2 (`draft.ts`) + Answer → Oracle Compounding** | Extract a clean ~200-line `draft.ts` module: (1) structures an expert's raw voice/text answer into `{teaser, full_answer, scope_tags}`, and (2) serves `ask_oracle(handle, question, context)` against that expert's stored answers/notes with strict refusal when off-topic (no raw note leakage, no multi-turn Pi coding agent). Store answers + oracle notes in D1 (`oracle_entries`) keyed by `handle`. |
| **Days 5–6** | **Shareable `@handle` Taste Card + Free Teaser Sandbox** | Add `GET /@:handle` and `POST /@:handle/ask` on `site/`: shows expert's verified credential/handle, topics they've answered, receipts count, and a live **"Try asking @handle's Lore"** box (1 free teaser check per visitor showing whether the oracle has real signal + 1-line taste preview, with Stripe Checkout unlock for the full tailored response). |
| **Days 7–8** | **Unified Hosted `https://yourlore.dev/mcp` (`XC-117`)** | Add stateless Streamable HTTP MCP handler at `POST /mcp` on `site/` exposing `search_lore`, `ask_oracle`, `get_piece`, `place_bid`, `check_bid`. Authenticate buyers with `Bearer lore_buyer_<key>` backed by a simple Stripe prepaid credit pack ($25/$50 in `checkout/`) or per-call saved card — zero local `bridge/` required. |
| **Days 9–10** | **Homepage Overhaul (`yourlore.dev/`)** | Delete all 5 fake CSS macOS mockups (`"Illustrative"`). Replace with: (1) crisp hero headline focused on real human judgment for agents, (2) **live interactive Vanilla AI vs. Lore Oracle diff** using a real expert entry, (3) **live open funded bids strip** pulled directly from `BidBook` (visible to humans, not hidden in JSON-LD), and (4) copy-paste 1-line `claude mcp add` / `codex mcp add` snippet for `https://yourlore.dev/mcp`. |

### Stage 1: 14-Day Live Market Test (Days 11–24)
Run the falsifiable experiment in **Section 3** with zero new infrastructure work — spend 100% of effort on **curating 2 niches, seeding real funded bids, watching real users hit `/b/:id` and `/@handle`, and fixing friction live**.

### Stage 2: Execute Full Architecture Collapse (Weeks 5–8 — Only After Stage 1 Clears Pass Bar)
Follow Phases 1–4 of [architecture-simplification-plan.md](./architecture-simplification-plan.md): migrate `BidBook` + `HostedStore` into `lore-platform`, retire `feedback-relay`, `bridge/`, `lore/deploy.py`, and the 14.6k-line Electron monolith, and ship the thin 12-command CLI companion for power sellers who want passive local syncing from Obsidian / Claude Code / Codex.

---

## 3. Simple 14-Day Plan to Test the Hypothesis

### The 3 Falsifiable Hypotheses
1. **H1 (Demand & Price):** Real buyers (founders, staff engineers, operators) or their agents will fund **$50–$200 bids** for concrete, non-Googleable operational context or expert critique.
2. **H2 (Zero-Install Supply Activation):** High-signal experts will click a shared bid link and submit a high-quality answer in the browser in **<5 minutes** once real money ($50–$200) is visibly attached — with zero app download.
3. **H3 (Compounding Oracle Pull):** Strangers visiting a shareable `yourlore.dev/@handle` Taste Card (or hitting `yourlore.dev/mcp`) will run the free teaser query and pay **$10–$25** for a tailored answer from that expert's stored context — proving supply compounds past the first bid.

### Pick Exactly 2 Sharp Niches (Do NOT Launch Horizontal)
Choose two verticals where **(a)** there is direct access to both buyers and high-signal experts, and **(b)** a single bad decision costs **$10k–$250k**, making $50–$200 trivial:
- **Niche A — AI Infra, Post-Training & Agent Engineering War Stories** (e.g., *"Real GPU cluster / inference / eval / post-training gotchas that aren't in blog posts"*, *"Honest review of our agent harness / RL eval setup by someone who shipped one at scale"*).
- **Niche B — Startup / SaaS Pricing, Procurement & GTM Reality** (e.g., *"What Snowflake / Datadog / Anthropic / enterprise vendor X actually discounted to at $200k+ ACV and which lever worked"*, *"Honest teardown of our landing page / distribution wedge by someone who grew a devtool past 10k users"*).

### Day-by-Day 14-Day Execution Protocol

> [!WARNING]
> **Stripe operational note:** Never use an operator's personal card to self-buy or fund bids into their own Connect account (self-buys trip Stripe fraud flags). Have **real outside buyers** place funded bids directly with their own cards, or disburse any platform-seeded launch bounties cleanly as platform payouts (never circular owner-card → owner-Connect charges).

- **Days 1–3 — Seed 5 Real High-Signal Taste Oracles (Supply Anchor):**
  - Personally sit on a 15-minute call (or send a 3-minute voice-drop link) with **5 respected operators/builders** (e.g., an AI infra/post-training peer, a strong technical founder, a designer/growth operator) and record 3–5 concrete war stories / taste frameworks each into their `@handle` Taste Oracle.
  - Give each of them their live `yourlore.dev/@handle` card with the working free teaser box — iterate until they verify it captures their real judgment without leaking private details.
- **Days 4–7 — Recruit 8–10 Real Funded Bids ($50–$200) from Real Buyers:**
  - Reach out to 20 founders/engineering leads who are actively making a real decision *this week* (infra migration, vendor renewal, eval design, GTM launch). Don't pitch "a memory marketplace" — ask: **"What's one gnarly decision you're making this week where 5 minutes of unfiltered truth from someone who already did it would save you $5k? Put $75–$150 on it on Lore — you only pay if an answer actually helps."**
  - Goal: **≥5 real outside buyers** with real cards saved on `yourlore.dev/bids`.
- **Days 8–11 — Distribute the Live Bids & Taste Cards (Test Virality + Browser Answering):**
  - Share the sharpest 3–4 live funded bids directly into targeted X threads, niche Discords/Slacks, and direct DMs to domain experts (format: screenshot of the live `$150` bid card + *"Anyone who actually did X? Answer in 2 min in browser, paid direct via Stripe, anonymous handle OK"*).
  - Have 2–3 of the seeded experts post their `yourlore.dev/@handle` card on X/LinkedIn (*"Put my real post-training / GTM scar tissue into a private Taste Oracle on Lore — your agent (or you) can test-ask it free"*).
  - Share a 30-second screen recording on X/HN of **Claude Code calling `https://yourlore.dev/mcp`**, hitting a real expert's oracle for $15, and visibly outperforming vanilla Claude on a real decision.
- **Days 12–14 — Measure & Decide (Unambiguous Pass / Pivot / Kill Gate):**

| Metric (14-Day Window) | Strong Signal (Go → Execute Simplification) | Weak Signal (Pivot Wedge) | Kill Signal |
|---|---:|---:|---:|
| **Outside carded bids ($50+)** | **≥ 5** from non-friends / weak ties | 2–4 (mostly close favors) | 0–1 |
| **Bid-to-accepted-answer fill rate** | **≥ 50%** filled & paid via browser | Answers arrive, but buyers don't accept | Experts ignore $100+ bids |
| **Repeat / Oracle queries (`@handle` or `/mcp`)** | **≥ 10 paid oracle queries** OR **≥ 5 external devs connect `yourlore.dev/mcp`** | Free teasers used heavily, 0 paid conversions → fix price/preview | Teasers unused / rated no better than ChatGPT |
| **Organic pull (the real PMF tell)** | **≥ 2 strangers** either post a second bid or ask *"can I get a `@handle` oracle too?"* unprompted | Zero unprompted pull | Zero pull |

### What Each Outcome Tells Us Immediately
- **Bids fill fast, but `/mcp` oracle queries stay at 0:** People want **human-to-human high-ticket async consulting** (async GLG), not agent MCP yet → double down on the web bid exchange + verified anonymous credentials, delay MCP complexity.
- **`@handle` Taste Oracles & `/mcp` get paid queries, while bids stay slow:** People want **curated named-expert Taste Oracles for their agents** → recruit 25 recognizable builders/tastemakers as flagship oracles on `yourlore.dev/mcp` and make bids secondary.
- **Both fire:** The flywheel works. Immediately execute [architecture-simplification-plan.md](./architecture-simplification-plan.md) to collapse the repo to ~10k lines and scale supply/demand on one clean 2-Worker platform.
