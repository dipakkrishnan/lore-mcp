/** Who brought a memory in or wrote into it (APP-213): one of the owner's agents, an app, one of their routines, or the
 * owner. `mark` names its picture: the agent's app, the app's id, "clock", or "pen" and "file" for what the owner brought. */
type Contributor = { kind: "agent" | "app" | "routine" | "capture"; id: string; label: string; mark: string };

/** A contributor as a memory lists it, newest first; "lore" is Lore's own writing with nobody else on record. */
type MemorySource = { kind: Contributor["kind"] | "lore"; id: string; label: string; mark: string; at: string | null };

type MemoryItem = {
  id: number;
  title: string;
  project_label: string;
  status: "private" | "discarded";
  updated_at: string;
  sources: MemorySource[];
  /** When it arrived, as a number that only grows and is never reused, as an id can be (APP-212). */
  arrival: number;
  /** What a reading judged of it (APP-235); null when none has. Optional: an installed CLI older than this app omits it. */
  verdict?: Verdict | null;
  /** The memories it grows out of (`to`) and that grow out of it (`from`), each with the reason (CAP-002). Optional: an older CLI omits it. */
  links?: MemoryLink[];
};

type MemoryLink = { id: number; title: string; reason: string; direction: "to" | "from" };

type PublicationItem = {
  id: number;
  public_id: string;
  title: string;
  topic: string;
  state: "approved" | "revoked";
  live: boolean | null;
  /** The bid this piece answers (APP-274); empty when it answers none. */
  bid?: string;
  /** The memories it was drafted from, and when it last changed; absent from a CLI older than APP-282. */
  provenance?: number[];
  updated_at?: string;
};

/** A named set of pieces sold together at one price (MON-044). */
type CollectionItem = {
  id: number;
  public_id: string;
  title: string;
  /** 0 when it isn't on sale. */
  price_usd: number;
  on_sale: boolean;
  pieces: Array<{ id: number; public_id: string; title: string }>;
  /** What its pieces cost one by one at the store's price; 0 when no price is set. */
  value_usd: number;
};

type NewCollection = { id: number; public_id: string; title: string };

type Snapshot = {
  version: 1;
  home: string;
  setup: {
    sources_configured: boolean;
    blueprint_configured: boolean;
    profile_configured: boolean;
    // Anonymous usage events (APP-058): on unless turned off, sent only once the notice was shown.
    telemetry_enabled?: boolean;
    telemetry_noticed?: boolean;
    // Whether the owner was told, once, that Lore's own routines are on (AUT-009).
    automations_noticed?: boolean;
    // When Lore reads the connected apps, when it last did, and whether it missed an hour while closed (AUT-006).
    // Optional: an installed CLI older than this app omits it.
    schedule?: { paused: boolean; cadence: Routine["cadence"]; hour: number; day: number; last_run: string | null; missed: boolean } | null;
  };
  // Whether this build has a feedback relay pinned in. Optional: an
  // installed CLI older than this app omits it, and no relay is the safe
  // reading of its absence.
  feedback?: { available: boolean };
  library: {
    counts: { private: number };
    sources: SourceEntry[];
    items: MemoryItem[];
  };
  publications: {
    counts: { active: number; revoked: number };
    items: PublicationItem[];
  };
  // Optional: an installed CLI older than collections (MON-044) omits it.
  collections?: { items: CollectionItem[] };
  pricing: {
    publication_usd: number | null;
    answer_usd: number | null;
    answer_enabled: boolean;
    // Absent from a CLI older than MON-040's free copies.
    free_copies?: number;
  };
  node: {
    url: string | null;
    /** Where the owner's agents save: their own store's, or the one Lore hosts (XC-088); absent from an older CLI. */
    agents?: string | null;
    /** False while the store is online only for the owner's agents, with nothing for sale (XC-069). */
    selling: boolean;
    /** Whether the store online is the one this Lore ships (APP-231); absent from a CLI older than that. */
    store?: "current" | "outdated" | "unknown";
    live: {
      state: "online" | "not_configured" | "unreachable";
      network: string | null;
      // What the node itself advertises, which is the price baked in at its
      // last deploy — not `pricing.publication_usd`, which is what the owner
      // last saved. Null when unreachable, or when the node predates the field.
      price_usd: number | null;
      payout: string | null;
    };
  };
  // Optional on purpose: an installed CLI older than this app has no `jobs` in
  // its snapshot, and Today must render without it rather than throw.
  jobs?: { items: JobItem[] };
  // Open bids the owner's memories answer, best first (APP-274). Added by the app, not the CLI.
  bidMatches: BidMatch[];
  // Every open bid the last look read, less the dismissed, in the board's order (APP-288). Added by the app.
  bidBoard: BoardBid[];
};

type JobItem = {
  id: number;
  kind: "capture" | "synthesis" | "deploy" | "push";
  status: "running" | "succeeded" | "failed" | "incomplete";
  title: string;
  summary: string;
  count: number | null;
  cost_usd: number | null;
  started_at: string;
  finished_at: string | null;
};

/** One settled paid call, as the node's ledger records it. */
/** The newest sale already announced, kept across launches; empty fields mean the ledger was read empty. */
type SeenSale = { sold_at: string; key: string };

/** Where this copy of Lore stands against the latest release. `outside`: not in Applications, so it can't replace itself. */
type AppUpdate = { version: string; state: "current" | "checking" | "downloading" | "ready" | "offline" | "outside"; newer?: boolean };

type Sale = {
  kind: "publication" | "answer";
  item_id: string;
  title: string;
  price_usd: number;
  network: string;
  payer: string;
  tx: string;
  sold_at: string;
  /** A paid answer that ended refused or failed; absent from stores deployed before it existed. */
  refund_owed?: boolean;
};

/** Where a source stands, as its last read left it. */
type SourceState = "connected" | "nothing_found" | "needs_permission" | "unreachable" | "off";

/** One place memories come from. Everything past `imported` is STO-003's; an
 * installed CLI older than this app omits it, and the row renders the old way. */
type SourceEntry = {
  name: string;
  label: string;
  enabled: boolean;
  imported: number;
  /** What this connect brought in that Lore did not have; absent from a CLI older than AUT-005. */
  added?: number;
  kind?: SourceKind;
  locator?: string;
  owned?: boolean;
  connector?: string | null;
  /** Which app one of the owner's personal agents is (APP-207). */
  app?: AgentApp | null;
  refresh?: boolean;
  state?: SourceState;
  last_read_at?: string | null;
};

/** One place an app offers to connect, found without asking the owner. */
type SourceChoice = { label: string; locator: string; open: boolean };

/** An app as the CLI's catalog offers it: what to call it, what Lore reads there, what the owner picks. */
/** How Lore reads a place: a folder, an export file, a feed, or an app's own server it signs in to. */
type SourceKind = "folder" | "export" | "feed" | "mcp" | "agent";

type SourceApp = { id: string; name: string; what: string; unit: string; item: string; kind: SourceKind; refresh: boolean; placeholder: string; guide?: string };

type SourceRead = { name: string; label?: string; connector?: string | null; app?: AgentApp | null; added: number; updated: number; unchanged: number; errors: number; state: SourceState; memories?: Array<{ id: number; title: string }> };

/** New items a connected app brought in, waiting to be read through: "23 new Granola meetings". */
/** `title` and `phase` are worded once: what Today and the notification call it, and its row while it reads. One of the
 * owner's own routines carries their sentence as `ask`, and no app or items; one of their personal agents, its name as `from`. */
/** `judge` is what one of the owner's agents saved, by memory id: memories already, which a reading only judges. */
type Reading = { name: string; label: string; item: string; added: number; title: string; phase: string; ask?: string; from?: string; by: Contributor; judge?: Array<{ id: number; title: string }> };

/** What a reading hands back: how many items it read, and each topic file it wrote. */
type ReadingReport = { read: number; memories: Array<{ file?: string; id?: number; worth_selling: boolean; why: string }>; missing?: string; collections?: Array<{ title: string; memories?: number[]; files?: string[] }> };

/** APP-246: a collection an automation suggests: its name (an existing one's, to add to it), the memories it should
 * hold, and the automation that suggested it. The owner reviews it in Lore's own picker before anything changes. */
type CollectionSuggestion = { at: string; title: string; memories: number[]; from: string };

/** One memory a reading wrote, as Today lists it. Work is never offered for sale. */
type ReadyMemory = { id: number; title: string; sell: boolean; work: boolean; why: string };
type Verdict = Pick<ReadyMemory, "sell" | "work" | "why">;

/** One finished reading, kept on Today until the owner clears it; `seen` once they have looked. */
/** Which memories the owner has had on screen, by arrival (APP-212); one that arrived after `since` and is not in
 * `arrivals` is New. */
type SeenMemories = { since: number; arrivals: number[] };

type ReadyRun = { title: string; read: number; memories: ReadyMemory[]; at: string; seen: boolean; from?: string; by?: Contributor };

/** Which run one Today card shows: when it finished, and who it was, if anyone. */
type ReadyKey = { at: string; by: string | null };

/** Something Lore does on its own at a set hour, as `lore automation list` describes it. `due`: the app owes it a run now. */
type Routine = { id: string; kind: "read" | "checkin" | "ask"; name: string; about: string; built_in?: boolean; cadence: "daily" | "weekdays" | "weekly"; hour: number; day?: number; paused?: boolean; last_run: string | null; result: string; next_run: string; due: boolean };

/** When a routine runs: every day, every weekday, or once a week on `day` (0 is Monday). */
type RoutineTime = { cadence: Routine["cadence"]; hour: number; day: number };

/** What running a routine did: the routine as it now stands, and what its kind brought. Reading apps hands back what
 * each app brought in; the check-in, what came in since it last judged (`mark`: the newest), or `missed` when it ran
 * too late to ask; one of the owner's own, its sentence as `ask`. */
type RoutineRun = { routine: Routine; reads?: SourceRead[]; items?: CheckInItem[]; mark?: number; missed?: boolean; ask?: string };

/** One item Lore brought in since the last check-in, as the check-in judges it. */
type CheckInItem = { id: number; title: string; source: string };

/** What the evening check-in looks over, and the newest item among them. */
type CheckInJob = { items: CheckInItem[]; mark?: number };

/** The model's structured answer; the app, not the model, decides whether anything is posted. */
type CheckInVerdict = { reach_out: boolean; why: string; questions: Array<{ question: string; memory: number }> };

/** A posted check-in: its questions, each tied to an item, and whether it waits, was answered, or expired. */
type CheckIn = { questions: Array<{ question: string; memory: number; title: string }>; why: string; at: string; state: "waiting" | "answered" | "expired" };

/** The apps a personal agent can be (CAP-036). */
/** Where the first-run chat stands (APP-215), and the agent it is waiting on. */
type FirstRunState = { state: "started" | "skipped" | "done"; source?: string };
/** How far a new owner got through the first-run chat, as a usage event (contracts/usage_events.json). */
type FirstRunStep = "apps" | "agent" | "store" | "link" | "saved" | "skipped";

/** How Lore is drawn: as the Mac is set, or always light or dark (APP-225). */
type AppearanceChoice = "system" | "light" | "dark";

type AgentApp = "grok" | "muse" | "chatgpt" | "claude" | "instinct" | "other";

/** What `lore agents connect` and `lore agents key` hand back: the agent, with how many saves its store has counted so far, and what to paste into it, shown once. */
type AgentKey = { source: string; agent: { id: string; name: string; app: AgentApp; saved: number }; mcp_url: string; connector_url: string; key: string; header: string; prompt: string };

/** One connected personal agent, as `lore agents list` reads it from the store. */
type AgentEntry = { source: string; name: string; app: AgentApp; saved: number; waiting: number; last_saved_at: string | null; memories: number; revoked: boolean; signed_in?: boolean };

/** An app asking to sign in to the owner's store (XC-068): the code its page shows, and the agent Lore takes it for. */
type SignInRequest = { id: string; code: string; client: string; app: AgentApp; name: string; created_at: string; expires_at: string };

/** What `lore agents waiting` reads: saves waiting by source, and apps asking to sign in (absent from an older CLI). */
type AgentsWaiting = { waiting: number; sources: string[]; sign_ins?: SignInRequest[] };

/** One agent the owner let sign in. */
type AllowedAgent = Pick<AgentKey, "source" | "agent" | "mcp_url">;

type SourceRemoval = { name: string; removed: boolean; memories: { kept: number; deleted?: number } };

type FeedbackReceipt = {
  url: string;
  number: number;
};

type SearchHit = {
  id: string;
  title: string;
  project: string;
  content: string;
  status: string;
  updated_at: string;
};

declare const marked: { parse(source: string, options?: { async?: false }): string; use(options: { renderer?: Record<string, () => string> }): void };
/** src/markdown.js, loaded before renderer.js: untrusted markdown as a scrubbed `div.md`. */
declare function markdown(text: string): HTMLDivElement;

type Memory = {
  id: number;
  title: string;
  content: string;
  project: string;
  source: string;
  source_path: string;
  status: string;
  updated_at: string;
  sources: MemorySource[];
  verdict?: Verdict | null;
};

type ProposedMemory = {
  title: string;
  content: string;
  project?: string;
  source_path?: string;
  /** Earlier memories this one grows out of, as the agent proposed them (CAP-002). */
  related?: ProposedLink[];
};

type ProposedLink = { id: number; title?: string; reason: string };

type SavedMemory = { id: number; status: string; title: string };

/** What the owner did with a memory card: the entries as edited, plus anything they said. */
type MemoryDecision = { entries: ProposedMemory[]; note?: string };

/** What the agent hears back: the memories Lore saved, or the owner's correction to revise. */
type MemoryOutcome = { saved: SavedMemory[] } | { entries: ProposedMemory[]; note: string };

type PublicationCandidate = {
  title: string;
  teaser: string;
  sample?: string;
  useful_if?: string;
  not_useful_if?: string;
  content: string;
  kind: "claim" | "content";
  topic: string;
  provenance: number[];
  // The bid this draft answers (APP-274); absent on a piece drafted on its own.
  bid?: string;
};

/** An open bid on yourlore.dev, as the app keeps it. */
type BoardBid = { id: string; question: string; usd: number; market: string; url: string; expires: string; card?: boolean };

/** An open bid on yourlore.dev that the owner's memories answer, matched on this Mac (APP-274). */
type BidMatch = {
  bid: BoardBid;
  /** Only memories that each answer the bid on their own, best first. */
  memories: Array<{ id: number; title: string }>;
  /** The best memory's score; `strength` is how the app should label it. */
  score: number;
  strength: "strong" | "good";
};

/** What the Inbox is drawn from (APP-283), each part already narrowed to what still needs the owner. */
type InboxInput = {
  bids: BidMatch[];
  drafts: PublicationCandidate[];
  /** Bids whose answer Lore is drafting now. */
  drafting: Set<string>;
  /** Bids whose answer the owner approved. */
  answered: Set<string>;
  /** Pieces on sale with new free parts to approve. */
  updates: number;
  offer: { label: string; action: string } | null;
  problems: Array<{ key: string; name: string; says: string; verb: string }>;
  /** The next step; `what` names the changes it is about, when there are some. */
  step: { label: string; action: string; mark: string; what?: string } | null;
  checkIn: CheckIn | null;
  tasks: TaskRecord[];
  reading: TaskRecord | null;
  ready: Array<{ key: string; from: string; title: string; memories: number; selling: number; saves: number; at: string }>;
  suggestions: Array<{ at: string; title: string; count: number }>;
  sales: Sale[];
  help: boolean;
};

/** One Inbox row: a glyph, one sentence (lead in secondary, title in primary, tail in secondary), its age and one verb. */
type InboxRow = {
  key: string;
  kind: "bid" | "draft" | "step" | "problem" | "checkin" | "task" | "reading" | "memories" | "suggestion" | "sale" | "help";
  glyph: string;
  /** Money the row is about, shown first: a bid's "$40", a sale's "+$8". */
  amount: string;
  lead: string;
  title: string;
  tail: string;
  at: string | null;
  verb: string;
  /** Whether Done (hover, or E) clears it. */
  done: boolean;
  ref?: string;
};

/** What the Bids page lists from (APP-288): only what the app already read, never a request of its own. */
type BidsInput = {
  matches: BidMatch[];
  board: BoardBid[];
  tab: "matches" | "all";
  drafting: Set<string>;
  drafted: Set<string>;
  answered: Set<string>;
};

/** One Bids row: amount · question · market · time left, or where the owner's answer stands · match strength (0 is none). */
type BidRow = {
  id: string;
  amount: string;
  question: string;
  market: string;
  left: string;
  pill: { label: string; tint: string } | null;
  strength: 0 | 2 | 3;
};

/** Inventory's text tabs (APP-282): every memory and piece is exactly one of these, so their counts add up to All. */
type Shelf = "all" | "private" | "draft" | "sale";

/** One Inventory row: a memory, a draft waiting on the owner, or a piece approved or taken down; `from` is the memory
 * it came from, when one is still kept. */
type InventoryRow =
  | { key: string; kind: "memory"; shelf: "private"; item: MemoryItem; from?: MemoryItem }
  | { key: string; kind: "draft"; shelf: "draft"; item: PublicationCandidate; from?: MemoryItem }
  | { key: string; kind: "piece"; shelf: "sale" | "private"; item: PublicationItem; from?: MemoryItem };

type BidState = "unmatched" | "matched" | "drafting" | "drafted" | "approved" | "expired" | "dismissed";

/** What a bid's page reads its state from. */
type BidLook = { match: BidMatch; drafting: boolean; draft: PublicationCandidate | null; approved: boolean; dismissed: boolean };

declare const Inbox: typeof import("./inbox.js").Inbox;
declare const MemoryText: typeof import("./memorytext.js").MemoryText;
/** The words the model drafted for a bid's answer; the app adds what it is drawn from and which bid it answers. */
type BidDraft = { title: string; teaser: string; content: string; useful_if: string; not_useful_if: string };

/** New free parts for a piece already on sale; its link, price and paid content stay. */
type PublicationExtras = {
  publication_id: number;
  sample: string;
  useful_if: string;
  not_useful_if: string;
};

/** A staged update beside the live piece it changes. */
type ExtrasCandidate = {
  extras: PublicationExtras;
  piece: { title: string; teaser: string; kind: "claim" | "content"; topic: string; sample: string; useful_if: string; not_useful_if: string };
};

type AgentTask = "capture" | "setup" | "publish" | "deploy" | "synthesize" | "checkin" | "evening";
type TaskState = "needs_you" | "working" | "stopped" | "done";

type TaskRecord = {
  version: 1;
  kind: AgentTask;
  title: string;
  state: TaskState;
  phase: string;
  updatedAt: string;
};

type BlueprintFields = {
  version: 1;
  name: string;
  persona: "storyteller" | "schoolteacher" | "professor" | "executive" | "sage";
  organizing_axis?: "chronological" | "theme" | "project" | "knowledge";
  topic_outline: string[];
  focus_topics: string[];
  general_areas: string[];
  storytelling: string;
};

type Line = { text: string; owner: boolean; stopped?: boolean; saved?: SavedMemory[]; steps?: Step[]; open?: boolean };

type StepKind = "read" | "read-memory" | "write" | "write-memory" | "edit" | "edit-memory" | "look" | "draft" | "extras" | "listing" | "push" | "deploy" | "sales" | "status" | "price" | "profile" | "shape" | "capture" | "answers" | "open-store" | "open" | "work";

/** One tool call of a working thread, as the owner sees it: what kind of step, and when it started and ended. */
type Step = { id: string; kind: StepKind; started: number; ended?: number };

interface Window {
  lore: {
    snapshot(): Promise<Snapshot>;
    retrySetup(): Promise<void>;
    agentStatus(): Promise<AgentStatus>;
    prompt(input: { text: string; task: AgentTask; from?: AgentTask; memory?: number; source?: string; files?: string[] }): Promise<void>;
    history(task: AgentTask): Promise<Line[]>;
    tasks(): Promise<TaskRecord[]>;
    restart(task: AgentTask): Promise<void>;
    respond(response: { id: string; value: unknown }): Promise<void>;
    login(input: { providerId: string; type: "oauth" | "api_key"; secret?: string }): Promise<AgentStatus>;
    cancelLogin(): Promise<void>;
    logout(providerId: string): Promise<AgentStatus>;
    search(query: string): Promise<SearchHit[]>;
    memory(id: number): Promise<Memory>;
    /** Each kept memory's one-line gist, keyed by id. */
    gists(): Promise<Record<string, string>>;
    suggestions(): Promise<CollectionSuggestion[]>;
    dropSuggestion(title: string): Promise<void>;
    renameMemory(id: number, title: string): Promise<Memory>;
    editMemory(id: number, content: string): Promise<Memory>;
    deleteMemory(id: number): Promise<{ deleted: number }>;
    pasteMemory(input: { title: string; content: string }): Promise<SavedMemory[]>;
    candidates(): Promise<PublicationCandidate[]>;
    preview(input: { candidate: PublicationCandidate; store: { priceUsd: number; origin: string; test: boolean } }): Promise<void>;
    decide(input: { original: PublicationCandidate; candidate: PublicationCandidate; approve: boolean }): Promise<void>;
    extras(): Promise<ExtrasCandidate[]>;
    decideExtras(input: { original: PublicationExtras; extras: PublicationExtras; approve: boolean }): Promise<void>;
    /** Resolves to whether the store was updated: false when the owner cancelled its card. */
    approveExtras(decisions: Array<{ original: PublicationExtras; extras: PublicationExtras }>): Promise<boolean>;
    revoke(id: number): Promise<void>;
    push(latest?: boolean): Promise<boolean>;
    setPrice(amount: number): Promise<void>;
    setFreeCopies(count: number): Promise<void>;
    newCollection(title?: string): Promise<NewCollection>;
    addToCollection(id: number, input: { memories?: number[]; items?: Array<{ title: string; content: string }>; files?: string[] }): Promise<{ added: Array<{ publication_id: number; public_id: string; title: string }> }>;
    renameCollection(id: number, title: string): Promise<void>;
    priceCollection(id: number, amount: number): Promise<void>;
    removeFromCollection(id: number, piece: number): Promise<void>;
    deleteCollection(id: number): Promise<void>;
    revealHome(): Promise<string>;
    /** Show the file a memory was read from in Finder; the path comes from the store, never from the page. */
    revealMemory(id: number): Promise<void>;
    usage(name: "noticed" | "app.installed" | "app.opened"): Promise<void>;
    setTelemetry(on: boolean): Promise<void>;
    usageLog(): Promise<string>;
    usage(name: "firstrun.step", step: FirstRunStep): Promise<void>;
    sales(): Promise<Sale[]>;
    views(): Promise<Record<string, number>>;
    reportFeedback(input: { title: string; email: string; description: string }): Promise<FeedbackReceipt>;
    listStore(action: "list" | "delist"): Promise<Listing>;
    listingStatus(): Promise<Listing>;
    cardStatus(): Promise<CardStatus>;
    connectCards(): Promise<void>;
    switchCards(account: string | null): Promise<void>;
    pickFiles(): Promise<string[]>;
    pickFolder(): Promise<string | null>;
    sourceCatalog(): Promise<SourceApp[]>;
    sourceChoices(app: string): Promise<SourceChoice[]>;
    connectSource(input: { connector: string; locator: string; replace?: string }): Promise<SourceEntry>;
    signIn(app: string): Promise<SourceEntry>;
    cancelConnect(): Promise<void>;
    readSource(name: string): Promise<SourceRead[]>;
    removeSource(name: string, keep: boolean): Promise<SourceRemoval>;
    switchSource(name: string, on: boolean): Promise<SourceEntry>;
    agents(): Promise<AgentEntry[]>;
    connectAgent(input: { app: AgentApp; name: string }): Promise<AgentKey>;
    agentKey(source: string): Promise<AgentKey>;
    disconnectAgent(source: string, keep: boolean): Promise<SourceRemoval>;
    checkAgents(): Promise<void>;
    agentAddress(): Promise<{ mcp_url: string }>;
    allowSignIn(input: { id: string; app?: AgentApp; name?: string }): Promise<AllowedAgent>;
    denySignIn(id: string): Promise<{ denied: string }>;
    /** Which of the owner's agent apps are installed on this Mac (APP-216). */
    agentApps(): Promise<AgentApp[]>;
    openAgentApp(id: AgentApp): Promise<void>;
    /** Where the first-run chat stands, or null if it never started (APP-215). */
    firstRun(): Promise<FirstRunState | null>;
    setFirstRun(next: FirstRunState): Promise<void>;
    appearance(): Promise<AppearanceChoice>;
    setAppearance(choice: AppearanceChoice): Promise<void>;
    /** Put the store online for the owner's agents only; signs in to Cloudflare in the browser first if it must. */
    storeOnline(): Promise<void>;
    /** The Cloudflare sign-in waiting on the browser: its page opened again, or the wait stopped. */
    reopenSignIn(): Promise<void>;
    cancelSignIn(): Promise<void>;
    copy(text: string): Promise<void>;
    readyRuns(): Promise<ReadyRun[]>;
    seenMemories(): Promise<void>;
    clearMemories(): Promise<void>;
    dismissMemories(runs: ReadyKey[]): Promise<void>;
    memoriesSeen(newest: number): Promise<SeenMemories>;
    markSeen(arrivals: number[]): Promise<void>;
    checkIn(): Promise<CheckIn | null>;
    routines(): Promise<Routine[]>;
    noticedRoutines(): Promise<void>;
    runRoutine(id: string): Promise<Routine>;
    changeRoutine(id: string, action: "pause" | "resume" | "remove" | "time", when?: RoutineTime): Promise<void>;
    addRoutine(text: string, when: RoutineTime, title?: string): Promise<Routine>;
    editRoutine(id: string, text: string, title?: string): Promise<Routine>;
    dismissCheckIn(): Promise<void>;
    draftBid(id: string): Promise<void>;
    dismissBid(id: string): Promise<void>;
    openPrivacySettings(): Promise<void>;
    pathFor(file: File): string;
    onAgentEvent(listener: (event: AgentEvent) => void): () => void;
    microphone(): Promise<boolean>;
    transcribe(wav: ArrayBuffer): Promise<string>;
    update(): Promise<AppUpdate>;
    checkUpdate(): Promise<void>;
    installUpdate(): Promise<void>;
  };
}


type AgentStatus = {
  credentials: ReadonlyArray<{ providerId: string; type: "oauth" | "api_key" }>;
  ready?: boolean;
};

type OwnerQuestion = {
  question: string;
  header: string;
  options: Array<{ label: string; description: string; recommended?: boolean }>;
  format?: "evm_address";
  multiSelect: boolean;
  /** Everything a yes would save, shown in full beneath the question. The app's own cards only; the agent's ask_user never sets it. */
  detail?: string;
};

type AuthPrompt =
  | { type: "text" | "secret" | "manual_code"; message: string; placeholder?: string }
  | {
      type: "select";
      message: string;
      options: ReadonlyArray<{ id: string; label: string; description?: string }>;
    };

type AgentRequest =
  /** `source: "app"` marks a card the app wrote itself; only those show a question's `detail`. */
  | { type: "question"; id: string; task: AgentTask | null; questions: OwnerQuestion[]; source?: "app" }
  | { type: "memories"; id: string; task: AgentTask | null; entries: ProposedMemory[] }
  | { type: "blueprint"; id: string; task: AgentTask | null; fields: BlueprintFields; evidence: string }
  | { type: "auth-prompt"; id: string; task: AgentTask | null; prompt: AuthPrompt }
  | { type: "cloudflare"; id: string; task: AgentTask | null }
  | { type: "price"; id: string; task: AgentTask | null; amount: number; reason: string }
  | { type: "open"; id: string; task: AgentTask | null; title: string; url: string; note: string }
  /** APP-226: what a store update puts out, for the owner's Confirm or Cancel. */
  | { type: "changes"; id: string; task: AgentTask | null; heading: string; changes: StoreChange[] };

type AgentEvent =
  | AgentRequest
  | { type: "dismiss"; id: string }
  | { type: "live"; task: AgentTask | null; text: string; status?: boolean }
  | { type: "step"; task: AgentTask; id: string; kind?: StepKind; done?: boolean }
  | { type: "blueprint-progress"; task: AgentTask | null; fields: Partial<BlueprintFields> & { evidence?: string } }
  | { type: "working"; active: boolean; task: AgentTask }
  | { type: "changed" }
  | { type: "message"; task: AgentTask | null; text: string }
  | { type: "saved"; task: AgentTask | null; memories: SavedMemory[] }
  | { type: "stopped"; text: string }
  | { type: "signed-out"; text: string }
  | { type: "task"; task: TaskRecord }
  | { type: "auth"; message?: string; event?: import("@earendil-works/pi-ai").AuthEvent }
  | { type: "progress"; text?: string; done?: boolean; error?: string }
  | { type: "sold" }
  | { type: "show"; view: "store" | "inbox" | "automations" | "inventory" | "connectors"; source?: { id: string; label: string }; bid?: string }
  | { type: "thread"; task: AgentTask }
  | { type: "ready" }
  /** What the owner's personal agents saved that Lore just brought in (APP-207). */
  | { type: "agents"; reads: SourceRead[] }
  | { type: "sign-ins"; signIns: SignInRequest[] }
  /** Whether a Cloudflare sign-in is waiting on the owner's browser. */
  | { type: "signin"; pending: boolean }
  | { type: "update"; update: AppUpdate };

type LoreAgentInstance = {
  readonly activeTask: AgentTask | null;
  status(): Promise<AgentStatus>;
  prompt(text: string, task: AgentTask, from?: AgentTask, memory?: number, source?: string, files?: string[]): Promise<void>;
  attach(files: Attachment[]): Promise<string[]>;
  history(task: AgentTask): Line[];
  tasks(): TaskRecord[];
  restart(task: AgentTask): void;
  ask(task: AgentTask, text: string, note: string): void;
  login(providerId: string, type: "oauth" | "api_key", secret?: string): Promise<AgentStatus>;
  cancelLogin(): void;
  logout(providerId: string): Promise<AgentStatus>;
  dispose(): void;
  synthesize(reading: Reading): void;
  checkIn(job: CheckInJob): void;
  draftBid(match: BidMatch, memories: Memory[]): Promise<BidDraft | null>;
  settled(): Promise<void>;
};

/** A file the owner attached to a turn, checked by the app for the agent to keep a copy of. */
type Attachment = { name: string; path: string; size: number };

type OpenStore = { network?: "real" | "test"; wallet?: string; inboxOnly?: boolean };

/** One line on the card a store update waits on: a piece under its group's heading, or a store term, from what it was
 * (when it was something) to what it becomes. */
type StoreChange = { group: string; label: string; from?: string; to?: string };

/** The terms a deploy for sale goes live with, and where the store's last deploy recorded it paid. */
type SaleDeploy = { network: "real" | "test"; payout: string | null; recorded: { address: string; network: "real" | "test" | null } | null };

/** The owner's card for what a store update puts out; true only on Confirm. */
type Confirm = (heading: string, changes: StoreChange[]) => Promise<boolean>;

type LoreAgentOptions = {
  loreHome: string;
  skillsDir: string;
  binDir?: string;
  /** Folders the agent's sandbox may never read, wherever HOME points. */
  hidden?: string[];
  credentials: import("@earendil-works/pi-ai").CredentialStore;
  emit(event: AgentEvent): void;
  askUser(questions: OwnerQuestion[]): Promise<Record<string, string>>;
  proposeMemories(entries: ProposedMemory[]): Promise<MemoryOutcome>;
  proposeBlueprint(fields: BlueprintFields, evidence: string): Promise<BlueprintFields>;
  /** Resolves to the amount the owner confirmed, or null if they declined. */
  proposePrice(amount: number, reason: string): Promise<number | null>;
  cloudflareLogin(): Promise<string>;
  /** Deploy or redeploy the store through the app; resolves to how it went, in a sentence or a few lines. */
  openStore(store: OpenStore): Promise<string>;
  /** Save the onboarding profile through the app; resolves to what the CLI said. */
  saveProfile(profile: Record<string, unknown>): Promise<string>;
  openUrl(page: { title: string; url: string; note: string }): Promise<string>;
  /** How many staged drafts still wait on the owner's cards. */
  drafts?(): Promise<number>;
  /** A reading finished and handed back what it wrote; Lore saves it and tells the owner. `wrote`: every file in the
   * memories folder its runs changed, a run that gave way to the owner included. */
  memoriesReady?(reading: Reading, report: ReadingReport, wrote: string[]): Promise<void>;
  /** The check-in's verdict, or null when its model did not answer. */
  checkedIn?(job: CheckInJob, verdict: CheckInVerdict | null): Promise<void>;
  authPrompt(prompt: import("@earendil-works/pi-ai").AuthPrompt): Promise<string>;
  authEvent(event: import("@earendil-works/pi-ai").AuthEvent): void;
  // Durable owner-run history. Injected rather than imported so the agent stays
  // free of the CLI bridge, and so tests can observe what a turn recorded.
  // Optional: history is a record of the work, never a precondition for it.
  job?: {
    start(kind: string): Promise<number | null>;
    finish(id: number, status: string, summary: string, title: string, costUsd: number | null): Promise<void>;
  };
};

/** Where a store stands on the public marketplace; `url` is the request form still to send. */
interface Listing {
  state: "none" | "pending" | "listed";
  action?: "list" | "delist";
  url?: string;
}

/** Card payments (XC-039): `account` takes them; `pending` is opened but not yet on; `ready` is Stripe's answer, null when unknown. */
interface CardStatus {
  account: string;
  pending: string;
  ready: boolean | null;
  /** Stripe is still verifying what the owner entered; nothing is owed by them. */
  checking?: boolean;
  minimum_usd: number;
}
