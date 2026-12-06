// XC-088: the hosted store's refusals that hosted.test.ts doesn't reach, and the D1 calls the agent code makes on its
// tables (src/hosted/sql.ts). Its own file, so it stays clear of the changes to hosted.test.ts in flight.
import { runInDurableObject } from "cloudflare:test";
import { env, exports } from "cloudflare:workers";
import { describe, expect, it } from "vitest";
import { type HostedEnv, HostedStore } from "../../src/hosted/index";
import { signed } from "../../src/hosted/owner";
import { SqlDatabase, statements } from "../../src/hosted/sql";
import { b64url } from "../../src/seal";

const hosted = env as unknown as HostedEnv;
const ALPHABET = "abcdefghijklmnopqrstuvwxyz234567";
const newStore = () => [...crypto.getRandomValues(new Uint8Array(12))].map((byte) => ALPHABET[byte % 32]).join("");
const address = () => `198.51.100.${Math.floor(Math.random() * 256)}`;

/** Every request here comes from an address of its own, as in hosted.test.ts, so none of them meets the limit on claims. */
function hostedFetch(input: string | Request, init?: RequestInit): Promise<Response> {
  const request = new Request(input, init);
  if (!request.headers.has("cf-connecting-ip")) request.headers.set("cf-connecting-ip", address());
  return exports.default.fetch(request);
}

/** A store an owner's key claimed, and that key's signed requests (contracts/hosted-inbox.md). */
async function claimed(): Promise<{ origin: string; signedRequest: (path: string, body: string) => Promise<Request> }> {
  const origin = `https://${newStore()}.yourlore.test`;
  const keys = await crypto.subtle.generateKey({ name: "Ed25519" }, true, ["sign", "verify"]);
  const signedRequest = async (path: string, body: string) => {
    const url = new URL(path, origin);
    const time = String(Date.now());
    const nonce = b64url(crypto.getRandomValues(new Uint8Array(16)));
    const bytes = new TextEncoder().encode(body);
    const signature = await crypto.subtle.sign({ name: "Ed25519" }, keys.privateKey, await signed("POST", url, time, nonce, bytes.buffer));
    return new Request(url, { method: "POST", body: bytes, headers: { "content-type": "application/json", "lore-time": time, "lore-nonce": nonce, "lore-signature": b64url(new Uint8Array(signature)) } });
  };
  const key = b64url(new Uint8Array(await crypto.subtle.exportKey("raw", keys.publicKey)));
  const claim = await hostedFetch(await signedRequest("/claim", JSON.stringify({ key })));
  expect(claim.status).toBe(200);
  await claim.text();
  return { origin, signedRequest };
}

describe("the owner's addresses", () => {
  it("take only POST, claimed or not", async () => {
    const { origin } = await claimed();
    for (const url of [`${origin}/claim`, `${origin}/owner/sql`, `https://${newStore()}.yourlore.test/owner/sql`]) {
      const response = await hostedFetch(url);
      expect(response.status).toBe(405);
      expect(response.headers.get("allow")).toBe("POST");
      expect(await response.json()).toEqual({ error: "method not allowed" });
    }
  });

  it("refuse a streamed body over a megabyte that never said its length", async () => {
    const stub = hosted.STORES.get(hosted.STORES.idFromName(newStore()));
    const response = await runInDurableObject(stub, (store: HostedStore) => {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new Uint8Array(1_048_577));
          controller.close();
        }
      });
      const request = new Request("https://edge.yourlore.test/owner/sql", { method: "POST", body: stream });
      expect(request.headers.has("content-length")).toBe(false);
      return store.fetch(request);
    });
    expect(response.status).toBe(413);
    expect(await response.json()).toEqual({ error: "request body too large" });
  });

  it("check the signature before reading the statements", async () => {
    const { origin } = await claimed();
    const unsigned = await hostedFetch(`${origin}/owner/sql`, { method: "POST", body: "not json" });
    expect(unsigned.status).toBe(401);
    await unsigned.text();
  });

  it("want the statements as JSON text, signed or not", async () => {
    const { signedRequest } = await claimed();
    for (const body of ["not json", JSON.stringify({ sql: 5 }), JSON.stringify({}), "null"]) {
      const response = await hostedFetch(await signedRequest("/owner/sql", body));
      expect(response.status, body).toBe(400);
      expect(await response.json()).toEqual({ error: 'send the statements as JSON: {"sql": "..."}' });
    }
  });

  it("refuse a script with a comment left open, saying so", async () => {
    const { signedRequest } = await claimed();
    const response = await hostedFetch(await signedRequest("/owner/sql", JSON.stringify({ sql: "SELECT 1; /* open" })));
    expect(response.status).toBe(400);
    expect(await response.json()).toEqual({ error: "unterminated comment in SQL" });
  });
});

describe("a claimed store", () => {
  it("answers an address no route owns with nothing here yet, not no store here", async () => {
    const { origin } = await claimed();
    const response = await hostedFetch(`${origin}/nope`);
    expect(response.status).toBe(404);
    expect(await response.json()).toEqual({ error: "nothing here yet" });
  });
});

describe("statements", () => {
  it("drops a comment that ends the script with no newline", () => {
    expect(statements("SELECT 1; -- the; end")).toEqual(["SELECT 1"]);
    expect(statements("-- only a comment")).toEqual([]);
  });
});

describe("the store's D1 calls", () => {
  const inStore = <T>(run: (db: SqlDatabase) => T | Promise<T>) =>
    runInDurableObject(hosted.STORES.get(hosted.STORES.idFromName(newStore())), (_: HostedStore, state: DurableObjectState) => run(new SqlDatabase(state.storage)));

  it("refuse to bind undefined, as D1 does", async () => {
    await inStore((db) => {
      expect(() => db.prepare("SELECT ? AS a").bind(undefined)).toThrow(TypeError);
      expect(() => db.prepare("SELECT ?, ? AS a").bind(1, undefined)).toThrow(/D1_TYPE_ERROR/);
    });
  });

  it("bind true and false as 1 and 0", async () => {
    const row = await inStore((db) => db.prepare("SELECT ? AS yes, ? AS no, ? AS text").bind(true, false, "true").first());
    expect(row).toEqual({ yes: 1, no: 0, text: "true" });
  });

  it("give one column, or null when there is no row", async () => {
    const [one, none] = await inStore(async (db) => [await db.prepare("SELECT 1 AS a, 2 AS b").first<number>("b"), await db.prepare("SELECT 1 AS a WHERE 0").first("a")]);
    expect(one).toBe(2);
    expect(none).toBeNull();
  });

  it("give raw rows as values in column order", async () => {
    const rows = await inStore((db) => db.prepare("SELECT 'x' AS b, 1 AS a UNION ALL SELECT 'y', 2").raw());
    expect(rows).toEqual([["x", 1], ["y", 2]]);
  });
});

// Last, and alone in sending no address: every such claim shares one limit, so it must not starve the tests above.
describe("a claim with no address", () => {
  it("is still limited, under one shared key", async () => {
    let limited = false;
    for (let attempt = 0; attempt < 10 && !limited; attempt += 1) {
      const response = await exports.default.fetch(new Request(`https://${newStore()}.yourlore.test/claim`, { method: "POST", body: "{}" }));
      limited = response.status === 429;
      await response.text();
    }
    expect(limited).toBe(true);
  });
});
