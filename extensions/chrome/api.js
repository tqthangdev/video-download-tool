export const DEFAULT_PORT = 47821;
const LOOPBACK_HOST = "127.0.0.1";
const API_PREFIX = "/api/v1";

export class VdtApiError extends Error {
  constructor(code, message, httpStatus = 0) {
    super(message || code);
    this.name = "VdtApiError";
    this.code = code || "internal_error";
    this.httpStatus = Number(httpStatus) || 0;
  }
}

export function validateBridgePort(value) {
  const port = Number(value);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new VdtApiError("invalid_port", "Bridge port must be between 1 and 65535.");
  }
  return port;
}

export function buildBaseUrl(port = DEFAULT_PORT) {
  validateBridgePort(port);
  return `http://${LOOPBACK_HOST}:${port}${API_PREFIX}`;
}

export function isHttpUrl(value) {
  try {
    const url = new URL(String(value));
    return (
      (url.protocol === "http:" || url.protocol === "https:") &&
      !url.username &&
      !url.password
    );
  } catch {
    return false;
  }
}

export function validateHttpUrl(value, label = "URL") {
  if (!isHttpUrl(value)) {
    throw new VdtApiError("invalid_url", `${label} must be an HTTP/HTTPS URL.`);
  }
  return String(value);
}

export function validateOrigin(value) {
  let url;
  try {
    url = new URL(String(value));
  } catch {
    throw new VdtApiError("invalid_origin", "Website origin is invalid.");
  }
  if (
    (url.protocol !== "http:" && url.protocol !== "https:") ||
    !url.hostname ||
    url.username ||
    url.password ||
    url.pathname !== "/" ||
    url.search ||
    url.hash
  ) {
    throw new VdtApiError("invalid_origin", "Website origin is invalid.");
  }
  return url.origin;
}

function errorFromPayload(payload, status) {
  const error = payload && typeof payload === "object" ? payload.error : null;
  if (error && typeof error === "object") {
    return new VdtApiError(
      typeof error.code === "string" ? error.code : "http_error",
      typeof error.message === "string" ? error.message : "Request failed.",
      status,
    );
  }
  return new VdtApiError("http_error", "Request failed.", status);
}

export class VdtApi {
  constructor({
    token = "",
    port = DEFAULT_PORT,
    extensionOrigin = "",
    fetchImpl =
      typeof globalThis.fetch === "function"
        ? globalThis.fetch.bind(globalThis)
        : undefined,
    timeoutMs = 15000,
  } = {}) {
    this.token = String(token || "");
    this.port = validateBridgePort(port);
    this.extensionOrigin = String(extensionOrigin || "");
    this.fetchImpl = fetchImpl;
    this.timeoutMs = Math.max(1000, Number(timeoutMs) || 15000);
  }

  async _request(path, { method = "GET", body, auth = true, headers = {} } = {}) {
    if (typeof this.fetchImpl !== "function") {
      throw new VdtApiError("app_unavailable", "Video Download Tool is unavailable.");
    }

    console.log("[VDT] request:", method, path);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), this.timeoutMs);
    const requestHeaders = { ...headers };
    if (this.extensionOrigin) {
      requestHeaders["X-VDT-Extension-Origin"] = this.extensionOrigin;
    }
    if (auth && this.token) {
      requestHeaders["X-VDT-Token"] = this.token;
    }
    if (body !== undefined) {
      requestHeaders["Content-Type"] = "application/json";
    }

    let response;
    try {
      response = await this.fetchImpl(`${buildBaseUrl(this.port)}${path}`, {
        method,
        headers: requestHeaders,
        body: body === undefined ? undefined : JSON.stringify(body),
        signal: controller.signal,
        cache: "no-store",
      });
    } catch (error) {
      console.warn(
        "[VDT] Bridge request failed:",
        error && error.name,
        error && error.message,
      );
      if (error && error.name === "AbortError") {
        throw new VdtApiError("timeout", "The request timed out.");
      }
      throw new VdtApiError("app_unavailable", "Video Download Tool is unavailable.");
    } finally {
      clearTimeout(timer);
    }

    let payload;
    try {
      const raw = await response.text();
      payload = raw ? JSON.parse(raw) : null;
    } catch {
      throw new VdtApiError("invalid_response", "The bridge returned an invalid response.", response.status);
    }

    if (!response.ok || !payload || payload.ok !== true) {
      console.warn("[VDT] request rejected:", response.status, payload && payload.error);
      throw errorFromPayload(payload, response.status);
    }
    console.log("[VDT] request ok:", response.status, path);
    return payload.data;
  }

  health() {
    return this._request("/health", { auth: false });
  }

  resolve(url, referer, cookies) {
    const payload = { url: validateHttpUrl(url) };
    if (referer) {
      payload.referer = validateHttpUrl(referer, "Referer");
    }
    if (Array.isArray(cookies) && cookies.length) {
      payload.cookies = cookies;
    }
    return this._request("/resolve", { method: "POST", body: payload });
  }

  getResolve(resolveId) {
    if (typeof resolveId !== "string" || !resolveId) {
      throw new VdtApiError("invalid_request", "resolve_id is required.");
    }
    return this._request(`/resolve/${encodeURIComponent(resolveId)}`);
  }

  cancelResolve(resolveId) {
    if (typeof resolveId !== "string" || !resolveId) {
      throw new VdtApiError("invalid_request", "resolve_id is required.");
    }
    return this._request(`/resolve/${encodeURIComponent(resolveId)}`, {
      method: "DELETE",
    });
  }

  enqueue(sessionId, choiceId, operationId, autoStart = true) {
    if (typeof sessionId !== "string" || !sessionId) {
      throw new VdtApiError("invalid_request", "session_id is required.");
    }
    if (typeof choiceId !== "string" || !choiceId) {
      throw new VdtApiError("invalid_request", "choice_id is required.");
    }
    if (typeof operationId !== "string" || !operationId) {
      throw new VdtApiError("invalid_request", "operation_id is required.");
    }
    return this._request("/enqueue", {
      method: "POST",
      headers: { "Idempotency-Key": operationId },
      body: {
        session_id: sessionId,
        choice_id: choiceId,
        auto_start: Boolean(autoStart),
      },
    });
  }

  revokeCredentials(origin) {
    const normalized = validateOrigin(origin);
    return this._request("/credentials/revoke", {
      method: "POST",
      body: { origin: normalized },
    });
  }

  getSettings() {
    return this._request("/settings");
  }

  updateSettings(downloadPath) {
    if (typeof downloadPath !== "string" || !downloadPath.trim()) {
      throw new VdtApiError("invalid_request", "download_path is required.");
    }
    return this._request("/settings", {
      method: "PUT",
      body: { download_path: downloadPath.trim() },
    });
  }

  open() {
    return this._request("/open", { method: "POST" });
  }
}
