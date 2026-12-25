// Auth gate unit tests (Node's built-in runner; token verification is injected).
import assert from "node:assert/strict";
import { test } from "node:test";
import { checkAccess, checkOrigin, normalizeTeamDomain, toolCallLog } from "../src/auth.ts";

const settings = { teamDomain: "team.cloudflareaccess.com", audience: "aud-123", allowedEmail: "owner@example.com" };

function request(token) {
  const headers = token ? { "cf-access-jwt-assertion": token } : {};
  return new Request("https://worker.example/mcp", { headers });
}

const accept = (payload) => async () => payload;
const reject = async () => {
  throw new Error("bad signature");
};

test("fails closed when Access settings are missing", async () => {
  for (const partial of [
    { ...settings, teamDomain: undefined },
    { ...settings, audience: undefined },
    ...[undefined, "", "  \t"].map(allowedEmail => ({ ...settings, allowedEmail })),
  ]) {
    const result = await checkAccess(request("t"), partial, accept({ email: "a@b.c" }));
    assert.equal(result.ok, false);
    assert.equal(result.response.status, 503);
  }
});

test("rejects a request without the Access header", async () => {
  const result = await checkAccess(request(), settings, accept({ email: "a@b.c" }));
  assert.equal(result.response.status, 401);
});

test("rejects a token that fails verification", async () => {
  const result = await checkAccess(request("t"), settings, reject);
  assert.equal(result.response.status, 403);
});

test("verifies against the team issuer and configured audience", async () => {
  let seen;
  const result = await checkAccess(request("tok"), settings, async (token, options) => {
    seen = { token, ...options };
    return { email: "Owner@Example.com" };
  });
  assert.deepEqual(seen, { token: "tok", issuer: "https://team.cloudflareaccess.com", audience: "aud-123" });
  assert.deepEqual(result, { ok: true, identity: "owner@example.com" });
});

test("requires a verified owner email", async () => {
  assert.equal((await checkAccess(request("t"), settings, accept({ email: "other@example.com" }))).response.status, 403);
  assert.equal((await checkAccess(request("t"), settings, accept({ sub: "abc" }))).response.status, 403);
  assert.equal((await checkAccess(request("t"), settings, accept({ email: "OWNER@example.com" }))).ok, true);
});

test("normalizes team domains and rejects unusable values", () => {
  assert.equal(normalizeTeamDomain("https://team.cloudflareaccess.com/"), "https://team.cloudflareaccess.com");
  assert.equal(normalizeTeamDomain("team.cloudflareaccess.com"), "https://team.cloudflareaccess.com");
  assert.equal(normalizeTeamDomain("http://team.cloudflareaccess.com"), null);
  assert.equal(normalizeTeamDomain("https://team.cloudflareaccess.com/path"), null);
  assert.equal(normalizeTeamDomain(""), null);
});

test("accepts native or same-origin requests and rejects foreign or opaque origins", () => {
  const url = "https://worker.example/mcp";
  for (const origin of [null, "https://worker.example", "https://other.example", "null", ""]) {
    const headers = origin === null ? {} : { Origin: origin };
    const req = new Request(url, { method: "POST", headers });
    assert.equal(checkOrigin(req), origin === null || origin === new URL(url).origin);
  }
});

test("the log names the caller and the tool, never the arguments", async () => {
  const post = (body) => new Request("https://x/mcp", { method: "POST", body });
  const call = { method: "tools/call", params: { name: "plan_flight", arguments: { from: "secret" } } };
  const request = post(JSON.stringify([call, { method: "tools/list" }]));
  assert.deepEqual(await toolCallLog(request, "owner@example.com"), [
    '{"event":"tool_call","tool":"plan_flight","by":"owner@example.com"}',
  ]);
  assert.equal(request.bodyUsed, false);
  for (const body of ["not json", "null", "[null]", '{"method":"tools/call"}'])
    assert.ok((await toolCallLog(post(body), "owner@example.com")).length <= 1);
  assert.deepEqual(await toolCallLog(new Request("https://x/mcp"), "owner@example.com"), []);
});
