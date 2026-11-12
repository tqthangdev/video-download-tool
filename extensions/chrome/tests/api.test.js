import assert from "node:assert/strict";
import test from "node:test";

import {
  DEFAULT_PORT,
  VdtApi,
  VdtApiError,
  buildBaseUrl,
  isHttpUrl,
  validateBridgePort,
  validateOrigin,
} from "../api.js";

function jsonResponse(status, payload) {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => JSON.stringify(payload),
  };
}

function makeApi(handler, options = {}) {
  const calls = [];
  const api = new VdtApi({
    token: options.token ?? "test-token",
    port: options.port ?? DEFAULT_PORT,
    extensionOrigin: options.extensionOrigin ?? "",
    fetchImpl: async (url, init) => {
      calls.push({ url, init });
      return handler(url, init);
    },
  });
  return { api, calls };
}

test("bridge URLs are loopback-only and ports are validated", () => {
  assert.equal(buildBaseUrl(47821), "http://127.0.0.1:47821/api/v1");
  assert.equal(validateBridgePort("47821"), 47821);
  assert.throws(() => validateBridgePort(0), VdtApiError);
  assert.throws(() => validateBridgePort(70000), VdtApiError);
  assert.equal(isHttpUrl("https://example.test/video"), true);
  assert.equal(isHttpUrl("blob:https://example.test/id"), false);
  assert.equal(isHttpUrl("data:video/mp4;base64,abc"), false);
  assert.equal(isHttpUrl("javascript:alert(1)"), false);
});

test("health uses the loopback health route and no token header", async () => {
  const { api, calls } = makeApi(
    () =>
      jsonResponse(200, {
        ok: true,
        data: { app: "video-download-tool", status: "ready" },
      }),
    { extensionOrigin: "chrome-extension://test" },
  );
  const data = await api.health();
  assert.equal(data.status, "ready");
  assert.equal(calls[0].url, "http://127.0.0.1:47821/api/v1/health");
  assert.equal(calls[0].init.headers["X-VDT-Token"], undefined);
  assert.equal(
    calls[0].init.headers["X-VDT-Extension-Origin"],
    "chrome-extension://test",
  );
});

test("resolve, polling and cancel use the actual API contract", async () => {
  const { api, calls } = makeApi((url, init) => {
    if (init.method === "DELETE") {
      return jsonResponse(200, { ok: true, data: { resolve_id: "r1", status: "cancelled" } });
    }
    if (url.endsWith("/resolve")) {
      return jsonResponse(202, {
        ok: true,
        data: { resolve_id: "r1", status: "pending", poll_after_ms: 1000 },
      });
    }
    return jsonResponse(200, {
      ok: true,
      data: { resolve_id: "r1", status: "processing" },
    });
  });

  const started = await api.resolve("https://example.test/watch?v=1", "https://example.test/");
  assert.equal(started.resolve_id, "r1");
  assert.equal(calls[0].init.method, "POST");
  assert.deepEqual(JSON.parse(calls[0].init.body), {
    url: "https://example.test/watch?v=1",
    referer: "https://example.test/",
  });

  const polled = await api.getResolve("r1");
  assert.equal(polled.status, "processing");
  assert.equal(calls[1].init.method, "GET");

  const cancelled = await api.cancelResolve("r1");
  assert.equal(cancelled.status, "cancelled");
  assert.equal(calls[2].init.method, "DELETE");
});

test("resolve forwards optional normalized cookie payload", async () => {
  const { api, calls } = makeApi(() =>
    jsonResponse(202, {
      ok: true,
      data: { resolve_id: "r1", status: "pending", poll_after_ms: 1000 },
    }),
  );
  await api.resolve("https://example.test/video", "https://example.test/", [
    {
      domain: "example.test",
      hostOnly: true,
      httpOnly: true,
      name: "sid",
      path: "/",
      secure: true,
      value: "not-logged",
      expirationDate: 1999999999,
    },
  ]);
  const body = JSON.parse(calls[0].init.body);
  assert.equal(body.cookies.length, 1);
  assert.equal(body.cookies[0].name, "sid");
});

test("enqueue sends the same Idempotency-Key and no download path", async () => {
  const { api, calls } = makeApi(() =>
    jsonResponse(200, {
      ok: true,
      data: {
        job_id: "job",
        result: "queued",
        started: true,
      },
    }),
  );
  const operationId = "123e4567-e89b-42d3-a456-426614174000";
  const result = await api.enqueue("session", "c_choice", operationId);
  assert.equal(result.result, "queued");
  assert.equal(calls[0].init.method, "POST");
  assert.equal(calls[0].init.headers["Idempotency-Key"], operationId);
  const body = JSON.parse(calls[0].init.body);
  assert.deepEqual(body, {
    session_id: "session",
    choice_id: "c_choice",
    auto_start: true,
  });
  assert.equal("path" in body, false);
});

test("settings and open use token-authenticated calls", async () => {
  const { api, calls } = makeApi((url, init) => {
    if (init.method === "PUT") {
      return jsonResponse(200, {
        ok: true,
        data: { download_path: "/new", version: "1", api_version: 1 },
      });
    }
    if (url.endsWith("/open")) {
      return jsonResponse(200, { ok: true, data: { result: "opened" } });
    }
    return jsonResponse(200, {
      ok: true,
      data: { download_path: "/downloads", version: "1", api_version: 1 },
    });
  });
  const settings = await api.getSettings();
  assert.equal(settings.download_path, "/downloads");
  const updated = await api.updateSettings("/new");
  assert.equal(updated.download_path, "/new");
  await api.open();
  assert.equal(calls[0].init.headers["X-VDT-Token"], "test-token");
  assert.equal(calls[1].init.headers["X-VDT-Token"], "test-token");
});

test("credential revoke sends only the exact origin", async () => {
  assert.equal(validateOrigin("https://example.test"), "https://example.test");
  assert.throws(() => validateOrigin("https://example.test/path"), VdtApiError);
  assert.throws(() => validateOrigin("chrome-extension://abc"), VdtApiError);
  assert.throws(() => validateOrigin("https://user:pass@example.test"), VdtApiError);

  const { api, calls } = makeApi(() =>
    jsonResponse(200, {
      ok: true,
      data: { revoked_resolves: 1, revoked_jobs: 2, running_jobs: 1 },
    }),
  );
  const result = await api.revokeCredentials("https://example.test");
  assert.equal(result.running_jobs, 1);
  assert.equal(calls[0].url, "http://127.0.0.1:47821/api/v1/credentials/revoke");
  assert.deepEqual(JSON.parse(calls[0].init.body), {
    origin: "https://example.test",
  });
});

test("errors map to stable VdtApiError codes", async () => {
  const { api } = makeApi(() =>
    jsonResponse(401, {
      ok: false,
      error: { code: "unauthorized", message: "Invalid bridge token" },
    }),
  );
  await assert.rejects(() => api.getSettings(), (error) => {
    assert.ok(error instanceof VdtApiError);
    assert.equal(error.code, "unauthorized");
    assert.equal(error.httpStatus, 401);
    return true;
  });
});

test("invalid JSON and network failures do not expose raw responses", async () => {
  const invalid = makeApi(() => ({
    ok: true,
    status: 200,
    text: async () => "not-json",
  })).api;
  await assert.rejects(() => invalid.health(), (error) => {
    assert.equal(error.code, "invalid_response");
    return true;
  });

  const offline = makeApi(() => {
    throw new TypeError("network down");
  }).api;
  await assert.rejects(() => offline.getSettings(), (error) => {
    assert.equal(error.code, "app_unavailable");
    assert.equal(String(error.message).includes("test-token"), false);
    return true;
  });
});

test("default fetch keeps the WorkerGlobalScope binding", async () => {
  const originalFetch = globalThis.fetch;
  let receiver = null;
  globalThis.fetch = function () {
    receiver = this;
    return Promise.resolve(
      jsonResponse(200, {
        ok: true,
        data: { app: "video-download-tool", status: "ready" },
      }),
    );
  };
  try {
    const api = new VdtApi({ port: 47821 });
    await api.health();
    assert.equal(receiver, globalThis);
  } finally {
    globalThis.fetch = originalFetch;
  }
});

test("abort and timeout map to timeout without logging the token", async () => {
  const { api } = makeApi(() => {
    const error = new Error("aborted");
    error.name = "AbortError";
    throw error;
  }, { token: "secret-test-token" });
  await assert.rejects(() => api.getSettings(), (error) => {
    assert.equal(error.code, "timeout");
    assert.equal(String(error.message).includes("secret-test-token"), false);
    return true;
  });
});
