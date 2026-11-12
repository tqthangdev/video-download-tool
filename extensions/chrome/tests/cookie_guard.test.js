import assert from "node:assert/strict";
import test from "node:test";

import {
  CookieGuardError,
  createOriginQueue,
  createPermissionGenerations,
  readCookiesWithGuard,
  siteOrigin,
} from "../cookie_guard.js";

const ORIGIN = "https://example.test";
const PAGE = "https://example.test/watch?v=1";

function base(overrides = {}) {
  const generations = createPermissionGenerations();
  return {
    origin: ORIGIN,
    pageUrl: PAGE,
    generation: generations.get(ORIGIN),
    currentGeneration: (origin) => generations.get(origin),
    hasPermission: async () => true,
    isEnabled: async () => true,
    readCookies: async () => [{ name: "sid", value: "test-only" }],
    stillAllowed: async () => true,
    generations,
    ...overrides,
  };
}

test("origin parsing rejects non-http schemes", () => {
  assert.equal(siteOrigin(PAGE), ORIGIN);
  assert.equal(siteOrigin("chrome-extension://abc/page"), "");
  assert.equal(siteOrigin("file:///tmp/a"), "");
});

test("revoke before getAll prevents Chrome Cookies API access", async () => {
  let read = false;
  const context = base({
    hasPermission: async () => false,
    readCookies: async () => {
      read = true;
      return [];
    },
  });
  await assert.rejects(
    () => readCookiesWithGuard(context),
    (error) => error instanceof CookieGuardError && error.code === "cookie_permission_required",
  );
  assert.equal(read, false);
});

test("revoke during getAll discards the returned cookie snapshot", async () => {
  const context = base();
  context.readCookies = async () => {
    context.generations.bump(ORIGIN);
    return [{ name: "sid", value: "test-only" }];
  };
  await assert.rejects(
    () => readCookiesWithGuard(context),
    (error) => error.code === "cookie_permission_revoked",
  );
});

test("permission loss after getAll prevents sending the snapshot", async () => {
  let checks = 0;
  const context = base({
    hasPermission: async () => {
      checks += 1;
      return checks === 1;
    },
  });
  await assert.rejects(
    () => readCookiesWithGuard(context),
    (error) => error.code === "cookie_permission_revoked",
  );
  assert.equal(checks, 2);
});

test("origin queue serializes resolve and revoke for the same site", async () => {
  const queue = createOriginQueue();
  const order = [];
  let releaseResolve;
  const resolvePending = new Promise((resolve) => {
    releaseResolve = resolve;
  });

  const resolveTask = queue.run(ORIGIN, async () => {
    order.push("resolve-start");
    await resolvePending;
    order.push("resolve-end");
  });
  const revokeTask = queue.run(ORIGIN, async () => {
    order.push("revoke");
  });

  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual(order, ["resolve-start"]);
  releaseResolve();
  await Promise.all([resolveTask, revokeTask]);
  assert.deepEqual(order, ["resolve-start", "resolve-end", "revoke"]);
});

test("service worker restart cannot reuse an in-memory permission generation", async () => {
  const oldGenerations = createPermissionGenerations();
  oldGenerations.bump(ORIGIN);
  const restarted = base({
    generation: 0,
    hasPermission: async () => false,
  });
  let read = false;
  restarted.readCookies = async () => {
    read = true;
    return [];
  };
  await assert.rejects(
    () => readCookiesWithGuard(restarted),
    (error) => error.code === "cookie_permission_required",
  );
  assert.equal(read, false);
});
