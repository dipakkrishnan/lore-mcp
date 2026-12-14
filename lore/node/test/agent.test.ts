// XC-067: the owner's agents write into their own node at /agent, sealed to
// the owner's key; buyers on /mcp never see it (contracts/inbox.md). Their sign-in
// (XC-068) is at the end: XC-101 folded it in here to share this file's Worker cold start.
import { env } from "cloudflare:workers";
import { beforeAll, beforeEach, describe, expect, it } from "vitest";
import { Inbox, type Save } from "../src/inbox";
import { b64url } from "../src/seal";
import { Agent, Mac, connect, memory, open, ownerKey, workerFetch } from "./inbox";

let mac: Mac;

// A fresh Worker's first request can run past the per-test timeout; spend
// that wait here rather than in whichever test happens to run first.
beforeAll(async () => {
  mac = await Mac.pushed();
  await (await Agent.connect((await mac.mint()).token)).client.close();
}, 60_000);

async function setup() {
  const { id, token } = await mac.mint();
  return { id, token, agent: await Agent.connect(token) };
}

function post(path: string, token?: string, body: unknown = { jsonrpc: "2.0", id: 1, method: "tools/list" }): Promise<Response> {
  return workerFetch(`https://worker.test${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json, text/event-stream", ...(token ? { Authorization: `Bearer ${token}` } : {}) },
    body: JSON.stringify(body)
  });
}

describe("/agent", () => {
  it("401s a missing, wrong, rotated-out or revoked key, pointing at the resource metadata", async () => {
    const { id, token } = await mac.mint();
    const wrong = `${token.slice(0, -1)}${token.endsWith("A") ? "B" : "A"}`;
    const rotated = await mac.rotate(id);
    const revoked = await mac.mint();
    await mac.revoke(revoked.id);
    for (const key of [undefined, "nope", wrong, token, revoked.token]) {
      const response = await post("/agent", key);
      expect(response.status).toBe(401);
      expect(response.headers.get("www-authenticate")).toMatch(/^Bearer .*resource_metadata="https:\/\/worker\.test\/\.well-known\/oauth-protected-resource\/agent"/);
      await response.text();
    }
    const response = await post("/agent", rotated);
    expect(response.status).toBe(200);
    await response.text();
  });

  it("takes the key in the address, so a connector needs only the URL", async () => {
    const { token } = await mac.mint();
    const client = await connect(`https://worker.test/agent/${token}`);
    const { tools } = await client.listTools();
    expect(tools.map((tool) => tool.name)).toContain("store");
    await client.close();
    const wrong = await post(`/agent/${token.slice(0, -1)}${token.endsWith("A") ? "B" : "A"}`);
    expect(wrong.status).toBe(401);
    await wrong.text();
    const deeper = await post(`/agent/${token}/x`);
    expect(deeper.status).not.toBe(200);
    await deeper.text();
  });

  it("serves the three write tools and says nothing is published without the owner", async () => {
    const { agent } = await setup();
    const { tools } = await agent.client.listTools();
    expect(tools.map((tool) => tool.name).sort()).toEqual(["forget", "store", "stored"]);
    expect(agent.client.getInstructions()).toMatch(/nothing is ever published or sold without the owner's approval/);
  });

  it("is stateless: a bare tools/call works without initialize, and is never cached", async () => {
    const { token } = await setup();
    const response = await post("/agent", token, { jsonrpc: "2.0", id: 1, method: "tools/call", params: { name: "stored", arguments: {} } });
    expect(response.status).toBe(200);
    expect(response.headers.get("cache-control")).toBe("no-store");
    const body = await response.json<{ result: { content: { text: string }[] } }>();
    expect(JSON.parse(body.result.content[0].text)).toMatchObject({ saved: 0, waiting: 0, keys: [] });
  });

  it("keeps the write tools off the buyer /mcp", async () => {
    const buyer = await connect("https://worker.test/mcp");
    const { tools } = await buyer.listTools();
    await buyer.close();
    expect(tools.map((tool) => tool.name)).not.toEqual(expect.arrayContaining(["store"]));
    expect(tools.map((tool) => tool.name).filter((name) => ["store", "stored", "forget"].includes(name))).toEqual([]);
  });
});

describe("store", () => {
  it("seals items the owner's key opens, and only that key", async () => {
    const { id, agent } = await setup();
    const result = await agent.store(memory({ key: " sync-pricing ", occurred_at: "2026-10-01" }), { title: "Coffee", content: "Oat flat white." });
    expect(result.isError).toBe(false);
    const saved = result.body.saved as { id: string; key: string; replaced: boolean }[];
    expect(saved[0]).toMatchObject({ key: "sync-pricing", replaced: false });
    expect(saved[1].key).toBe(saved[1].id);
    expect(saved[1].id).toMatch(/^[0-9a-f]{32}$/);
    expect(result.body.note).toMatch(/private/);
    const items = await mac.opened(id);
    expect(items.map((item) => item.plain)).toEqual([
      { ...memory(), key: "sync-pricing", occurred_at: "2026-10-01" },
      { title: "Coffee", content: "Oat flat white.", topic: null, kind: null, key: saved[1].id, occurred_at: null }
    ]);
    const stranger = await ownerKey();
    const [first] = await mac.collect(id);
    await expect(open(stranger.privateKey, mac.key.publicKey, first.id, first.sealed)).rejects.toThrow();
  });

  it("replaces the waiting item saved under the same key, keeping its id", async () => {
    const { id, agent } = await setup();
    const [a] = (await agent.store(memory({ key: "k", content: "v1" }))).body.saved as { id: string }[];
    const [b] = (await agent.store(memory({ key: "k", content: "v2" }))).body.saved as { id: string; replaced: boolean }[];
    expect(b).toMatchObject({ id: a.id, replaced: true });
    expect(await mac.opened(id)).toMatchObject([{ id: a.id, plain: { content: "v2" } }]);
  });

  it("keeps nothing of a write already under way when the owner makes a new key or disconnects the agent", async () => {
    for (const end of ["rotate", "revoke"] as const) {
      const { id, token, agent } = await setup();
      await agent.store(memory({ key: "before" }));
      // Let in with the old key, as a request already past the key check would be.
      const inFlight = (await Inbox.open(env.LORE_DB, id, token.slice(`lore_agent_${id}_`.length))) as Inbox;
      expect(inFlight).not.toBeNull();
      await (end === "rotate" ? mac.rotate(id) : mac.revoke(id));
      const counted = () => env.LORE_DB.prepare("SELECT saved, (SELECT count(*) FROM inbox WHERE agent = ?1) AS items FROM agents WHERE id = ?1").bind(id).first<{ saved: number; items: number }>();
      const before = await counted();
      expect(await inFlight.store([memory({ key: "late" }) as Save])).toEqual({ error: "this link was replaced or disconnected in Lore; ask the owner for the new one" });
      expect(await inFlight.forget("before")).toMatchObject({ error: expect.stringMatching(/replaced or disconnected/) as string });
      expect(await counted()).toEqual(before);
      expect(before).toEqual({ saved: 1, items: 1 });
    }
  });

  it("drops the payload on confirm, and a later save starts a new item", async () => {
    const { id, agent } = await setup();
    await agent.store(memory({ key: "k" }));
    const [item] = await mac.collect(id);
    await mac.confirm([item]);
    expect(await mac.collect(id)).toEqual([]);
    expect((await agent.tool("stored", { keys: ["k", "never"] })).body).toMatchObject({
      saved: 1,
      waiting: 0,
      keys: [
        { key: "k", state: "received" },
        { key: "never", state: "unknown", saved_at: null }
      ]
    });
    const row = await env.LORE_DB.prepare("SELECT state, sealed, received_at FROM inbox WHERE id = ?").bind(item.id).first();
    expect(row).toMatchObject({ state: "received", sealed: null, received_at: expect.any(String) as string });
    const again = await agent.store(memory({ key: "k" }));
    expect((again.body.saved as { id: string; replaced: boolean }[])[0].replaced).toBe(false);
    expect((await mac.collect(id))[0].id).not.toBe(item.id);
    // The same save again still counts: the app confirms a new key by the count rising (APP-217).
    expect((await agent.tool("stored", {})).body).toMatchObject({ saved: 2 });
  });

  it("keeps a re-save made between collect and confirm for the next collection", async () => {
    const { id, agent } = await setup();
    await agent.store(memory({ key: "k", content: "v1" }));
    const collected = await mac.collect(id);
    await new Promise((resolve) => setTimeout(resolve, 5));
    await agent.store(memory({ key: "k", content: "v2" }));
    await mac.confirm(collected);
    expect(await mac.opened(id)).toMatchObject([{ plain: { content: "v2" } }]);
  });

  it("keeps no plaintext in any table", async () => {
    const { agent } = await setup();
    const secret = { title: "PLAINTEXT-TITLE", content: "PLAINTEXT-CONTENT", topic: "PLAINTEXT-TOPIC", key: "PLAINTEXT-KEY" };
    await agent.store(secret);
    await agent.tool("forget", { key: "PLAINTEXT-FORGET" });
    const { results: tables } = await env.LORE_DB.prepare(
      "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE '_cf_%' AND name NOT LIKE 'sqlite_%'"
    ).all<{ name: string }>();
    expect(tables.map(({ name }) => name)).toEqual(expect.arrayContaining(["agents", "inbox", "inbox_windows"]));
    const dump = JSON.stringify(await Promise.all(tables.map(async ({ name }) => (await env.LORE_DB.prepare(`SELECT * FROM "${name}"`).all()).results)));
    expect(dump).not.toContain("PLAINTEXT");
  });

  it("refuses every write until a push has left the owner's key", async () => {
    const { agent } = await setup();
    await env.LORE_DB.prepare("DELETE FROM node_settings WHERE key = 'inbox_public_key'").run();
    try {
      for (const result of [await agent.store(memory()), await agent.tool("forget", { key: "k" }), await agent.tool("stored", {})]) {
        expect(result).toMatchObject({ isError: true, body: { error: "Lore isn't ready for agents on this store yet" } });
      }
    } finally {
      await mac.push();
    }
  });
});

describe("a push", () => {
  it("replaces publications and node_settings and leaves agents and the inbox intact", async () => {
    const { id, agent } = await setup();
    await agent.store(memory({ key: "kept" }));
    await env.LORE_DB.batch([
      env.LORE_DB.prepare("DROP TABLE IF EXISTS publications"),
      env.LORE_DB.prepare(
        "CREATE TABLE publications (public_id TEXT PRIMARY KEY, title TEXT NOT NULL, content TEXT NOT NULL, kind TEXT NOT NULL, topic TEXT NOT NULL DEFAULT '', teaser TEXT NOT NULL DEFAULT '', sample TEXT NOT NULL DEFAULT '', useful_if TEXT NOT NULL DEFAULT '', not_useful_if TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '')"
      )
    ]);
    await mac.push({ listed_name: "After a push" });
    expect(await mac.opened(id)).toMatchObject([{ plain: { key: "kept" } }]);
    expect((await agent.store(memory({ key: "kept", content: "newer" }))).body.saved).toMatchObject([{ replaced: true }]);
  });
});

describe("forget", () => {
  it("drops a waiting item the Mac never saw", async () => {
    const { id, agent } = await setup();
    await agent.store(memory({ key: "k" }));
    expect((await agent.tool("forget", { key: "k" })).body).toEqual({ forgotten: true });
    expect(await mac.collect(id)).toEqual([]);
    expect((await agent.tool("stored", { keys: ["k"] })).body.keys).toMatchObject([{ key: "k", state: "forgotten" }]);
  });

  it("sends a sealed forget for a memory the Mac already has, which stays forgotten once received", async () => {
    const { id, agent } = await setup();
    await agent.store(memory({ key: "k" }));
    await mac.confirm(await mac.collect(id));
    await agent.tool("forget", { key: "k" });
    const [item] = await mac.opened(id);
    expect(item).toMatchObject({ state: "forgotten", plain: { key: "k", forget: true } });
    await mac.confirm(await mac.collect(id));
    expect((await agent.tool("stored", { keys: ["k"] })).body.keys).toMatchObject([{ key: "k", state: "forgotten" }]);
  });

  it("turns a newer waiting version into a forget when an older one was received", async () => {
    const { id, agent } = await setup();
    await agent.store(memory({ key: "k", content: "v1" }));
    await mac.confirm(await mac.collect(id));
    await agent.store(memory({ key: "k", content: "v2" }));
    await agent.tool("forget", { key: "k" });
    expect(await mac.opened(id)).toMatchObject([{ state: "forgotten", plain: { key: "k", forget: true } }]);
  });

  it("keeps a forget for a key it has never seen, for the Mac to apply", async () => {
    const { id, agent } = await setup();
    await agent.tool("forget", { key: "elsewhere" });
    expect(await mac.opened(id)).toMatchObject([{ state: "forgotten", plain: { key: "elsewhere", forget: true } }]);
  });

  it("keeps each agent's keys apart", async () => {
    const { id, agent } = await setup();
    const other = await mac.mint("Claude", "claude");
    const claude = await Agent.connect(other.token);
    await agent.store(memory({ key: "k", content: "mine" }));
    await claude.store(memory({ key: "k", content: "theirs" }));
    await claude.tool("forget", { key: "k" });
    expect((await mac.opened(id)).map((item) => item.plain.content)).toEqual(["mine"]);
    expect(await mac.collect(other.id)).toEqual([]);
  });

  it("keeps a sealed forget tombstone when the Mac confirms the waiting item concurrently", async () => {
    const { id, token, agent } = await setup();
    await agent.store(memory({ key: "k" }));
    const [collected] = await mac.collect(id);
    // Simulate the Mac confirming between Inbox.write's SELECT and its batch.
    let armed = false;
    const racingDb = new Proxy(env.LORE_DB, {
      get(target, prop) {
        if (prop === "batch") {
          return async (statements: D1PreparedStatement[]) => {
            if (armed) {
              armed = false;
              await mac.confirm([collected]);
            }
            return target.batch(statements);
          };
        }
        const value: unknown = Reflect.get(target, prop, target);
        return typeof value === "function" ? (value as (...args: unknown[]) => unknown).bind(target) : value;
      }
    });
    const inFlight = (await Inbox.open(racingDb, id, token.slice(`lore_agent_${id}_`.length))) as Inbox;
    armed = true;
    expect(await inFlight.forget("k")).toEqual({ forgotten: true });
    expect(armed).toBe(false);
    expect(await mac.opened(id)).toMatchObject([{ id: collected.id, state: "forgotten", plain: { key: "k", forget: true } }]);
    const row = await env.LORE_DB.prepare("SELECT state, received_at FROM inbox WHERE id = ?").bind(collected.id).first();
    expect(row).toEqual({ state: "forgotten", received_at: null });
  });
});

describe("limits", () => {
  it("names the field limit it refuses", async () => {
    const { agent } = await setup();
    const cases: [Record<string, unknown>, RegExp][] = [
      [{ items: [memory({ title: "x".repeat(201) })] }, /title must be 1–200 characters/],
      [{ items: [memory({ content: "x".repeat(20_001) })] }, /content must be 1–20,000 characters/],
      [{ items: [memory({ topic: "x".repeat(81) })] }, /topic must be at most 80 characters/],
      [{ items: [memory({ key: "   " })] }, /key must be 1–120 characters/],
      [{ items: [memory({ kind: "rumor" })] }, /kind/],
      [{ items: [] }, /store takes 1–20 items/],
      [{ items: Array.from({ length: 21 }, () => memory()) }, /store takes 1–20 items/]
    ];
    for (const [args, message] of cases) {
      const result = await agent.tool("store", args);
      expect(result.isError).toBe(true);
      expect(result.body.error).toMatch(message);
    }
  });

  it("counts characters as code points", async () => {
    const { id, agent } = await setup();
    expect((await agent.store(memory({ title: "🚀".repeat(200) }))).isError).toBe(false);
    expect((await mac.opened(id))[0].plain.title).toBe("🚀".repeat(200));
  });

  it("holds an agent to 100 writes an hour, forgets included", async () => {
    const { agent } = await setup();
    for (let i = 0; i < 5; i++) expect((await agent.store(...Array.from({ length: 20 }, () => memory()))).isError).toBe(false);
    expect((await agent.store(memory())).body.error).toMatch(/100 writes an hour/);
    expect((await agent.tool("forget", { key: "k" })).body.error).toMatch(/100 writes an hour/);
  });

  it("holds the limit when writes arrive at once", async () => {
    const { token } = await setup();
    const agents = await Promise.all(Array.from({ length: 6 }, () => Agent.connect(token)));
    const results = await Promise.all(agents.map((agent) => agent.store(...Array.from({ length: 20 }, () => memory()))));
    expect(results.filter((result) => !result.isError)).toHaveLength(5);
    expect(results.find((result) => result.isError)?.body.error).toMatch(/100 writes an hour/);
  });

  it("holds an agent to 1,000 writes a day, and a refused call spends nothing", async () => {
    const { id, agent } = await setup();
    await env.LORE_DB.prepare("INSERT INTO inbox_windows VALUES (?, 'day', ?, 999)").bind(id, new Date().toISOString()).run();
    expect((await agent.store(memory(), memory())).body.error).toMatch(/1,000 writes a day/);
    expect((await agent.store(memory())).isError).toBe(false);
    expect((await agent.store(memory())).body.error).toMatch(/1,000 writes a day/);
  });

  it("holds the node to 2,000 waiting items, while replacements still go through", async () => {
    const { id, agent } = await setup();
    await agent.store(memory({ key: "k" }));
    const { n } = (await env.LORE_DB.prepare("SELECT count(*) AS n FROM inbox WHERE sealed IS NOT NULL").first<{ n: number }>())!;
    await env.LORE_DB.prepare(
      "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < ?) " +
        "INSERT INTO inbox (id, agent, key_hash, state, sealed, saved_at) SELECT printf('filler%026x', i), 'filler', printf('%064x', i), 'waiting', 'x', ? FROM n"
    )
      .bind(2_000 - n, new Date().toISOString())
      .run();
    try {
      expect((await agent.store(memory())).body.error).toMatch(/2,000 waiting items/);
      expect((await agent.store(memory({ key: "k", content: "v2" }))).isError).toBe(false);
    } finally {
      await env.LORE_DB.prepare("DELETE FROM inbox WHERE agent = 'filler'").run();
    }
    expect(await mac.collect(id)).toHaveLength(1);
  });
});

describe("retention", () => {
  it("drops payloads still waiting after 30 days at the next write", async () => {
    const { id, agent } = await setup();
    await agent.store(memory({ title: "old" }));
    await env.LORE_DB.prepare("UPDATE inbox SET saved_at = ? WHERE agent = ?").bind(new Date(Date.now() - 31 * 86_400_000).toISOString(), id).run();
    await agent.store(memory({ title: "new" }));
    expect((await mac.opened(id)).map((item) => item.plain.title)).toEqual(["new"]);
  });

  it("forgets what the Mac received after 90 days, keeping newer records", async () => {
    const { id, agent } = await setup();
    await agent.store(memory({ key: "old" }));
    await agent.store(memory({ key: "recent" }));
    await mac.confirm(await mac.collect(id));
    await env.LORE_DB.prepare("UPDATE inbox SET received_at = ? WHERE rowid = (SELECT min(rowid) FROM inbox WHERE agent = ?)")
      .bind(new Date(Date.now() - 91 * 86_400_000).toISOString(), id)
      .run();
    await agent.store(memory({ key: "next" }));
    const { body } = await agent.tool("stored", { keys: ["old", "recent"] });
    expect((body.keys as { state: string }[]).map((key) => key.state)).toEqual(["unknown", "received"]);
  });
});

// XC-068: the owner's agents sign in to /agent with MCP OAuth. The page names the app and shows a code; the owner
// allows it on their Mac, which writes D1 as `wrangler d1 execute` does, and the page goes on by itself.
describe("signing in to /agent", () => {
  const ORIGIN = "https://worker.test";
  const REDIRECT = "https://claude.ai/api/mcp/auth_callback";
  let mac: Mac;

  beforeAll(async () => {
    mac = await Mac.pushed();
  }, 60_000);

  beforeEach(async () => {
    await env.LORE_DB.prepare("DELETE FROM sign_ins").run().catch(() => undefined);
  });

  const json = async <T>(response: Response) => (await response.json()) as T;

  async function register(name = "Claude"): Promise<string> {
    const response = await workerFetch(`${ORIGIN}/oauth/register`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ client_name: name, redirect_uris: [REDIRECT], token_endpoint_auth_method: "none", grant_types: ["authorization_code", "refresh_token"], response_types: ["code"] })
    });
    expect(response.status).toBe(201);
    return (await json<{ client_id: string }>(response)).client_id;
  }

  /** An app starting a sign-in: what its browser holds, and the code the page shows. */
  class Browser {
    verifier = b64url(crypto.getRandomValues(new Uint8Array(32)));
    cookie = "";
    handle = "";
    code = "";
    html = "";

    constructor(readonly client: string) {}

    async open(): Promise<Response> {
      const challenge = b64url(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(this.verifier))));
      const query = new URLSearchParams({
        response_type: "code",
        client_id: this.client,
        redirect_uri: REDIRECT,
        state: "st4te",
        code_challenge: challenge,
        code_challenge_method: "S256",
        resource: `${ORIGIN}/agent`,
        scope: "save"
      });
      const response = await workerFetch(`${ORIGIN}/authorize?${query}`);
      this.html = await response.text();
      this.cookie = (response.headers.get("set-cookie") ?? "").split(";")[0];
      this.handle = this.html.match(/data-handle="([^"]+)"/)?.[1] ?? "";
      this.code = this.html.match(/<div class="pair"[^>]*>([^<]+)<\/div>/)?.[1] ?? "";
      return response;
    }

    async wait(cookie = this.cookie): Promise<{ state: string; redirect?: string }> {
      const body = new FormData();
      body.set("handle", this.handle);
      return json(await workerFetch(`${ORIGIN}/authorize/wait`, { method: "POST", body, headers: cookie ? { cookie } : {} }));
    }

    async tokens(redirect: string): Promise<{ access_token: string; refresh_token: string; scope: string }> {
      const code = new URL(redirect).searchParams.get("code") ?? "";
      const response = await token({ grant_type: "authorization_code", code, redirect_uri: REDIRECT, client_id: this.client, code_verifier: this.verifier });
      expect(response.status).toBe(200);
      return json(response);
    }
  }

  function token(form: Record<string, string>): Promise<Response> {
    return workerFetch(`${ORIGIN}/oauth/token`, { method: "POST", headers: { "content-type": "application/x-www-form-urlencoded" }, body: new URLSearchParams(form) });
  }

  async function signedIn(name = "Claude") {
    const client = await register(name);
    const browser = new Browser(client);
    await browser.open();
    const agent = await mac.allow(browser.code);
    const done = await browser.wait();
    return { client, browser, agent: agent ?? "", done, tokens: await browser.tokens(done.redirect ?? "") };
  }

  describe("signing in", () => {
    it("points an agent with no key at the sign-in, from /agent to the authorization server", async () => {
      const challenge = await workerFetch(`${ORIGIN}/agent`, { method: "POST", headers: { "content-type": "application/json" }, body: "{}" });
      expect(challenge.status).toBe(401);
      expect(challenge.headers.get("www-authenticate")).toContain(`resource_metadata="${ORIGIN}/.well-known/oauth-protected-resource/agent"`);
      await challenge.text();
      const resource = await json<{ resource: string; authorization_servers: string[] }>(await workerFetch(`${ORIGIN}/.well-known/oauth-protected-resource/agent`));
      expect(resource).toMatchObject({ resource: `${ORIGIN}/agent`, authorization_servers: [ORIGIN] });
      const server = await json<Record<string, unknown>>(await workerFetch(`${ORIGIN}/.well-known/oauth-authorization-server`));
      expect(server).toMatchObject({
        issuer: ORIGIN,
        authorization_endpoint: `${ORIGIN}/authorize`,
        token_endpoint: `${ORIGIN}/oauth/token`,
        registration_endpoint: `${ORIGIN}/oauth/register`,
        code_challenge_methods_supported: ["S256"]
      });
    });

    it("shows the app's name and a code, and waits for the owner's Mac", async () => {
      const browser = new Browser(await register("Claude"));
      const page = await browser.open();
      expect(page.status).toBe(200);
      expect(browser.html).toContain("Claude wants to save to your Lore");
      expect(browser.html).toContain("Approve on your Mac");
      expect(browser.code).toMatch(/^[2-9A-HJKMNP-TV-Z]{4}$/);
      const waiting = await env.LORE_DB.prepare("SELECT code, client, state FROM sign_ins").all();
      expect(waiting.results).toEqual([{ code: browser.code, client: "Claude", state: "pending" }]);
      expect(await browser.wait()).toEqual({ state: "pending" });
    });

    it("escapes the name an app gives itself", async () => {
      const browser = new Browser(await register("<script>x</script>"));
      await browser.open();
      expect(browser.html).not.toContain("<script>x");
      expect(browser.html).toContain("&lt;script&gt;x");
    });

    it("goes on by itself once the Mac allows it, and the agent saves with its token like a pasted key", async () => {
      const { done, tokens, agent } = await signedIn();
      expect(done.state).toBe("allowed");
      const back = new URL(done.redirect ?? "");
      expect(`${back.origin}${back.pathname}`).toBe(REDIRECT);
      expect(back.searchParams.get("state")).toBe("st4te");
      expect(back.searchParams.get("iss")).toBe(ORIGIN);
      expect(tokens.scope).toBe("save");
      const client = await connect(`${ORIGIN}/agent`, tokens.access_token);
      const { tools } = await client.listTools();
      expect(tools.map((tool) => tool.name).sort()).toEqual(["forget", "stored", "store"].sort());
      const saved = await client.callTool({ name: "store", arguments: { items: [memory()] } });
      expect(saved.isError).toBeFalsy();
      await client.close();
      const row = await env.LORE_DB.prepare("SELECT saved FROM agents WHERE id = ?").bind(agent).first<{ saved: number }>();
      expect(row?.saved).toBe(1);
      expect((await mac.collect(agent)).length).toBe(1);
    });

    it("finishes once: the sign-in is gone after it binds", async () => {
      const { browser } = await signedIn();
      expect(await browser.wait()).toEqual({ state: "expired" });
      expect((await env.LORE_DB.prepare("SELECT count(*) AS n FROM sign_ins").first<{ n: number }>())?.n).toBe(0);
    });

    it("finishes only in the browser that started it", async () => {
      const browser = new Browser(await register());
      await browser.open();
      await mac.allow(browser.code);
      expect(await browser.wait("")).toEqual({ state: "expired" });
    });

    it("sends the app back refused when the owner denies it, and binds nothing", async () => {
      const browser = new Browser(await register());
      await browser.open();
      const agents = (await env.LORE_DB.prepare("SELECT count(*) AS n FROM agents").first<{ n: number }>())?.n;
      await mac.deny(browser.code);
      const denied = await browser.wait();
      expect(denied.state).toBe("denied");
      expect(new URL(denied.redirect ?? "").searchParams.get("error")).toBe("access_denied");
      expect(await mac.allow(browser.code)).toBeNull();
      expect((await env.LORE_DB.prepare("SELECT count(*) AS n FROM agents").first<{ n: number }>())?.n).toBe(agents);
    });

    it("expires after ten minutes, and the Mac can't allow it then", async () => {
      const browser = new Browser(await register());
      await browser.open();
      await env.LORE_DB.prepare("UPDATE sign_ins SET expires_at = ?").bind(new Date(Date.now() - 1000).toISOString()).run();
      expect(await mac.allow(browser.code)).toBeNull();
      expect(await browser.wait()).toEqual({ state: "expired" });
    });

    it("holds only a few sign-ins waiting at once", async () => {
      const client = await register();
      for (let i = 0; i < 3; i++) expect((await new Browser(client).open()).status).toBe(200);
      const crowded = new Browser(client);
      expect((await crowded.open()).status).toBe(429);
      expect(crowded.handle).toBe("");
    });

    it("refreshes, and the new token saves too", async () => {
      const { client, tokens } = await signedIn();
      const refreshed = await token({ grant_type: "refresh_token", refresh_token: tokens.refresh_token, client_id: client });
      expect(refreshed.status).toBe(200);
      const fresh = await json<{ access_token: string }>(refreshed);
      const agent = await connect(`${ORIGIN}/agent`, fresh.access_token);
      expect((await agent.listTools()).tools.length).toBe(3);
      await agent.close();
    });

    it("stops the access and refresh tokens of an agent disconnected in Lore", async () => {
      const { client, tokens, agent } = await signedIn();
      await mac.revoke(agent);
      const refused = await workerFetch(`${ORIGIN}/agent`, {
        method: "POST",
        headers: { authorization: `Bearer ${tokens.access_token}`, "content-type": "application/json", accept: "application/json, text/event-stream" },
        body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/list" })
      });
      expect(refused.status).toBe(401);
      await refused.text();
      const refresh = await token({ grant_type: "refresh_token", refresh_token: tokens.refresh_token, client_id: client });
      expect(refresh.status).toBe(400);
      expect((await json<{ error: string }>(refresh)).error).toBe("invalid_grant");
    });

    it("stops a signed-in agent whose key the Mac replaced, refresh included", async () => {
      const { client, tokens, agent } = await signedIn();
      await mac.rotate(agent);
      const refresh = await token({ grant_type: "refresh_token", refresh_token: tokens.refresh_token, client_id: client });
      expect(refresh.status).toBe(400);
      await refresh.text();
    });

    it("keeps pasted keys working beside sign-ins", async () => {
      const { token: key } = await mac.mint();
      const client = await connect(`${ORIGIN}/agent/${key}`);
      expect((await client.listTools()).tools.length).toBe(3);
      await client.close();
    });
  });
});
