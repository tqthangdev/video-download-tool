import {
  DEFAULT_PORT,
  VdtApi,
  VdtApiError,
  isHttpUrl,
  validateBridgePort,
} from "./api.js";

const MENU_ID = "vdt-download";
const DEFAULT_BRIDGE_PORT = DEFAULT_PORT;
const TOKEN_PATTERN = /^[A-Za-z0-9_-]{16,256}$/;
const RESOLVE_ID_PATTERN = /^[A-Za-z0-9_-]{1,128}$/;
const OPERATION_ID_PATTERN =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

const CONTENT_TYPES = new Set([
  "START_RESOLVE",
  "GET_RESOLVE",
  "CANCEL_RESOLVE",
  "ENQUEUE",
]);

const POPUP_TYPES = new Set([
  "GET_CONNECTION_STATUS",
  "GET_SETTINGS",
  "UPDATE_SETTINGS",
  "SAVE_TOKEN",
  "CLEAR_TOKEN",
  "OPEN_APP",
  "OPEN_OVERLAY",
]);

const ALL_TYPES = new Set([...CONTENT_TYPES, ...POPUP_TYPES]);

console.log("[VDT] background loaded");

const storageAccessReady = (async () => {
  try {
    if (chrome.storage.local.setAccessLevel) {
      await chrome.storage.local.setAccessLevel({
        accessLevel: "TRUSTED_CONTEXTS",
      });
    }
    return true;
  } catch (error) {
    console.warn("[VDT] Could not restrict extension storage access.");
    return false;
  }
})();

function ok(data) {
  return { ok: true, data };
}

function fail(code, message) {
  return { ok: false, error: { code, message } };
}

function publicError(error) {
  if (error instanceof VdtApiError) {
    return fail(error.code, error.message);
  }
  if (error && typeof error.code === "string") {
    return fail(error.code, error.message || "Request failed.");
  }
  return fail("internal_error", "The extension could not complete the request.");
}

function isPopupSender(sender) {
  if (!sender) {
    return false;
  }
  const origin = `chrome-extension://${chrome.runtime.id}`;
  const senderUrl = sender.url || sender.origin || "";
  if (senderUrl !== origin && !senderUrl.startsWith(`${origin}/`)) {
    return false;
  }
  // A popup is normally tabless. When opened as an extension-page tab for
  // DevTools, sender.tab exists but still points at this extension.
  if (sender.tab && sender.tab.url) {
    return (
      sender.tab.url === origin || sender.tab.url.startsWith(`${origin}/`)
    );
  }
  return true;
}

function isContentSender(sender) {
  return Boolean(
    sender &&
      sender.tab &&
      typeof sender.tab.id === "number" &&
      sender.frameId === 0,
  );
}

function isValidToken(value) {
  return typeof value === "string" && TOKEN_PATTERN.test(value);
}

function validatePayloadObject(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    throw new VdtApiError("invalid_request", "Message payload is invalid.");
  }
  return payload;
}

async function getStoredConfig() {
  await storageAccessReady;
  const data = await chrome.storage.local.get(["token", "bridgePort"]);
  let port = DEFAULT_BRIDGE_PORT;
  try {
    port = validateBridgePort(data.bridgePort ?? DEFAULT_BRIDGE_PORT);
  } catch {
    port = DEFAULT_BRIDGE_PORT;
  }
  return {
    token: typeof data.token === "string" ? data.token : "",
    port,
  };
}

function makeApi(token, port) {
  return new VdtApi({
    token,
    port,
    extensionOrigin: `chrome-extension://${chrome.runtime.id}`,
  });
}

function requireToken(config) {
  if (!config.token) {
    throw new VdtApiError("not_paired", "Pair the extension with VDT first.", 401);
  }
}

function isTransient(error) {
  if (!(error instanceof VdtApiError)) {
    return false;
  }
  return (
    error.code === "app_unavailable" ||
    error.code === "timeout" ||
    error.httpStatus >= 500
  );
}

async function withRetry(operation, attempts = 2) {
  let lastError;
  for (let index = 0; index <= attempts; index += 1) {
    try {
      return await operation();
    } catch (error) {
      lastError = error;
      if (!isTransient(error) || index === attempts) {
        throw error;
      }
      await new Promise((resolve) => setTimeout(resolve, 250 * (index + 1)));
    }
  }
  throw lastError;
}

async function getConnectionStatus() {
  const config = await getStoredConfig();
  const api = makeApi(config.token, config.port);
  const result = {
    bridge: "unavailable",
    paired: Boolean(config.token),
    authenticated: false,
    port: config.port,
    error: null,
  };

  try {
    await api.health();
    result.bridge = "listening";
  } catch (error) {
    console.warn(
      "[VDT] Bridge health check failed:",
      error && error.code,
      error && error.message,
    );
    result.error = publicError(error).error;
    return result;
  }

  if (config.token) {
    try {
      await api.getSettings();
      result.authenticated = true;
    } catch (error) {
      result.error = publicError(error).error;
    }
  }
  return result;
}

async function saveToken(payload) {
  console.log("[VDT] SAVE_TOKEN: checking storage access");
  const storageReady = await storageAccessReady;
  console.log("[VDT] SAVE_TOKEN: storage access", storageReady);
  if (!storageReady) {
    throw new VdtApiError(
      "storage_unavailable",
      "Extension storage access could not be restricted.",
    );
  }
  const token = String(payload.token || "").trim();
  let port;
  try {
    port = validateBridgePort(payload.port ?? DEFAULT_BRIDGE_PORT);
  } catch (error) {
    throw new VdtApiError("invalid_port", error.message);
  }
  console.log("[VDT] SAVE_TOKEN: token format", isValidToken(token), "port", port);
  if (!isValidToken(token)) {
    throw new VdtApiError("invalid_token", "The bridge token is invalid.", 401);
  }

  const api = makeApi(token, port);
  console.log("[VDT] SAVE_TOKEN: checking health");
  await api.health();
  console.log("[VDT] SAVE_TOKEN: checking settings");
  await api.getSettings();
  console.log("[VDT] SAVE_TOKEN: saving token");
  await chrome.storage.local.set({ token, bridgePort: port });
  console.log("[VDT] SAVE_TOKEN: saved");
  return {
    bridge: "listening",
    paired: true,
    authenticated: true,
    port,
  };
}

async function handleContentMessage(type, payload, sender) {
  const data = validatePayloadObject(payload);
  const config = await getStoredConfig();
  requireToken(config);
  const api = makeApi(config.token, config.port);

  if (type === "START_RESOLVE") {
    if (!isHttpUrl(data.url)) {
      throw new VdtApiError("invalid_url", "Only HTTP/HTTPS URLs are supported.");
    }
    if (data.referer !== undefined && data.referer !== null && !isHttpUrl(data.referer)) {
      throw new VdtApiError("invalid_url", "Referer must be an HTTP/HTTPS URL.");
    }
    return api.resolve(data.url, data.referer || undefined);
  }

  if (type === "GET_RESOLVE" || type === "CANCEL_RESOLVE") {
    if (typeof data.resolve_id !== "string" || !RESOLVE_ID_PATTERN.test(data.resolve_id)) {
      throw new VdtApiError("invalid_request", "Invalid resolve id.");
    }
    if (type === "GET_RESOLVE") {
      return api.getResolve(data.resolve_id);
    }
    return api.cancelResolve(data.resolve_id);
  }

  if (type === "ENQUEUE") {
    if (typeof data.session_id !== "string" || !data.session_id || data.session_id.length > 256) {
      throw new VdtApiError("invalid_request", "session_id is required.");
    }
    if (typeof data.choice_id !== "string" || !data.choice_id || data.choice_id.length > 256) {
      throw new VdtApiError("invalid_request", "choice_id is required.");
    }
    if (
      typeof data.operation_id !== "string" ||
      !OPERATION_ID_PATTERN.test(data.operation_id)
    ) {
      throw new VdtApiError("invalid_request", "operation_id must be a UUID.");
    }
    if (data.auto_start !== undefined && typeof data.auto_start !== "boolean") {
      throw new VdtApiError("invalid_request", "auto_start must be boolean.");
    }
    return withRetry(() =>
      api.enqueue(
        data.session_id,
        data.choice_id,
        data.operation_id,
        data.auto_start !== false,
      ),
    );
  }

  throw new VdtApiError("invalid_request", "Unsupported content message.");
}

async function injectAndOpen(tabId, url, referer) {
  if (!Number.isInteger(tabId)) {
    throw new VdtApiError("invalid_request", "A target tab is required.");
  }
  if (!isHttpUrl(url)) {
    throw new VdtApiError("invalid_url", "Only HTTP/HTTPS pages can use the overlay.");
  }
  const tab = await chrome.tabs.get(tabId);
  if (!tab || !isHttpUrl(tab.url)) {
    throw new VdtApiError("restricted_page", "This page does not allow extension scripting.");
  }

  await chrome.scripting.executeScript({
    target: { tabId },
    files: ["content.js"],
  });
  await chrome.tabs.sendMessage(tabId, {
    type: "OPEN_OVERLAY",
    payload: { url, referer: isHttpUrl(referer) ? referer : url },
  });
}

async function markTabError(tabId) {
  if (!Number.isInteger(tabId)) {
    return;
  }
  try {
    await chrome.action.setBadgeBackgroundColor({ tabId, color: "#c62828" });
    await chrome.action.setBadgeText({ tabId, text: "!" });
    await chrome.action.setTitle({
      tabId,
      title: "Video Download Tool cannot open the overlay on this page.",
    });
  } catch {
    // The tab may already be gone.
  }
}

async function openApp() {
  const config = await getStoredConfig();
  if (config.token) {
    try {
      const api = makeApi(config.token, config.port);
      await api.health();
      await api.open();
      return { mode: "bridge" };
    } catch {
      // Fall through to the user-initiated protocol launch.
    }
  }
  try {
    await chrome.tabs.create({ url: "videodownloadtool://open" });
    return { mode: "protocol" };
  } catch {
    throw new VdtApiError(
      "protocol_unavailable",
      "Could not open VDT. Open it from the desktop launcher instead.",
    );
  }
}

async function handlePopupMessage(type, payload) {
  const data = validatePayloadObject(payload);

  if (type === "GET_CONNECTION_STATUS") {
    return getConnectionStatus();
  }
  if (type === "SAVE_TOKEN") {
    return saveToken(data);
  }
  if (type === "CLEAR_TOKEN") {
    await chrome.storage.local.remove("token");
    return { paired: false, authenticated: false };
  }
  if (type === "OPEN_APP") {
    return openApp();
  }
  if (type === "OPEN_OVERLAY") {
    const tabId = Number(data.tabId);
    if (!Number.isInteger(tabId)) {
      throw new VdtApiError("invalid_request", "tabId is required.");
    }
    if (!isHttpUrl(data.url)) {
      throw new VdtApiError("invalid_url", "Only HTTP/HTTPS pages are supported.");
    }
    const tab = await chrome.tabs.get(tabId);
    if (!tab || !isHttpUrl(tab.url) || tab.url !== data.url) {
      throw new VdtApiError("invalid_url", "The active tab URL does not match.");
    }
    await injectAndOpen(tabId, data.url, data.url);
    return { opened: true };
  }

  const config = await getStoredConfig();
  requireToken(config);
  const api = makeApi(config.token, config.port);

  if (type === "GET_SETTINGS") {
    return api.getSettings();
  }
  if (type === "UPDATE_SETTINGS") {
    if (typeof data.download_path !== "string" || !data.download_path.trim()) {
      throw new VdtApiError("invalid_request", "download_path is required.");
    }
    return api.updateSettings(data.download_path);
  }

  throw new VdtApiError("invalid_request", "Unsupported popup message.");
}

async function dispatch(message, sender) {
  if (!message || typeof message !== "object" || typeof message.type !== "string") {
    throw new VdtApiError("invalid_request", "Message type is required.");
  }
  if (!sender || sender.id !== chrome.runtime.id || !ALL_TYPES.has(message.type)) {
    throw new VdtApiError("invalid_request", "Message is not allowed.");
  }

  const type = message.type;
  const payload = message.payload ?? {};

  if (CONTENT_TYPES.has(type)) {
    if (!isContentSender(sender)) {
      throw new VdtApiError("invalid_request", "This message requires a page context.");
    }
    return handleContentMessage(type, payload, sender);
  }

  if (!isPopupSender(sender)) {
    throw new VdtApiError("invalid_request", "This message requires the extension popup.");
  }
  return handlePopupMessage(type, payload);
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (
    !message ||
    typeof message !== "object" ||
    typeof message.type !== "string" ||
    !ALL_TYPES.has(message.type)
  ) {
    return false;
  }

  console.log("[VDT] Message:", message.type);
  dispatch(message, sender)
    .then((data) => sendResponse({ ok: true, data }))
    .catch((error) => sendResponse(publicError(error)));
  return true;
});

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create(
      {
        id: MENU_ID,
        title: "Download with Video Download Tool",
        contexts: ["page", "video"],
      },
      () => {
        void chrome.runtime.lastError;
      },
    );
  });
});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {
  if (info.menuItemId !== MENU_ID || !tab || !Number.isInteger(tab.id)) {
    return;
  }
  const pageUrl = isHttpUrl(tab.url) ? tab.url : info.pageUrl;
  let targetUrl = pageUrl;
  if (info.context === "video" && isHttpUrl(info.srcUrl)) {
    targetUrl = info.srcUrl;
  }
  const referer = isHttpUrl(info.frameUrl) ? info.frameUrl : pageUrl;
  try {
    await injectAndOpen(tab.id, targetUrl, referer);
  } catch {
    await markTabError(tab.id);
  }
});
