console.log("[VDT] popup loaded");

const $ = (id) => document.getElementById(id);

const els = {
  badge: $("status-badge"),
  connectionStatus: $("connection-status"),
  connectionDetail: $("connection-detail"),
  token: $("token"),
  port: $("port"),
  connect: $("connect"),
  forget: $("forget"),
  path: $("download-path"),
  savePath: $("save-path"),
  openApp: $("open-app"),
  downloadPage: $("download-page"),
  pageMessage: $("page-message"),
  cookieSite: $("cookie-site"),
  cookieMode: $("cookie-mode"),
  cookieStatus: $("cookie-status"),
  revokeCookie: $("revoke-cookie"),
  cookieSites: $("cookie-sites"),
};

let currentCookieSite = "";

function send(type, payload = {}) {
  return new Promise((resolve) => {
    chrome.runtime.sendMessage({ type, payload }, (response) => {
      if (chrome.runtime.lastError) {
        console.warn(
          "[VDT] runtime message failed:",
          chrome.runtime.lastError.message,
        );
        resolve({
          ok: false,
          error: {
            code: "background_unavailable",
            message: "Extension background is unavailable. Reload the extension.",
          },
        });
        return;
      }
      resolve(response || { ok: false, error: { code: "internal_error", message: "No response." } });
    });
  });
}

let busy = false;
let currentConnection = {
  paired: false,
  authenticated: false,
  listening: false,
};

function applyButtonState() {
  els.token.disabled = currentConnection.paired;
  els.connect.disabled = busy || currentConnection.paired;
  els.forget.disabled = busy || !currentConnection.paired;
  els.savePath.disabled =
    busy || !currentConnection.listening || !currentConnection.authenticated;
  els.openApp.disabled = busy;
  els.downloadPage.disabled = busy;
}

function setBusy(value) {
  busy = Boolean(value);
  applyButtonState();
}

function setPageMessage(text, isError = false) {
  els.pageMessage.textContent = text;
  els.pageMessage.style.color = isError ? "var(--danger)" : "var(--muted)";
}

function siteOrigin(value) {
  try {
    const url = new URL(String(value));
    if (url.protocol !== "http:" && url.protocol !== "https:") {
      return "";
    }
    return url.origin;
  } catch {
    return "";
  }
}

async function getActiveSite() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return {
    tab,
    origin: tab ? siteOrigin(tab.url) : "",
  };
}

async function getCookieSites() {
  const data = await chrome.storage.local.get(["cookieSites"]);
  return Array.isArray(data.cookieSites)
    ? data.cookieSites.filter((site) => typeof site === "string" && site)
    : [];
}

async function setCookieSites(sites) {
  await chrome.storage.local.set({
    cookieSites: [...new Set(sites.filter(Boolean))],
  });
}

async function hasCookiePermission(origin) {
  if (!origin) {
    return false;
  }
  return chrome.permissions.contains({
    permissions: ["cookies"],
    origins: [`${origin}/*`],
  });
}

async function renderCookieSiteList() {
  els.cookieSites.replaceChildren();
  let granted = [];
  try {
    const all = await chrome.permissions.getAll();
    granted = (all.origins || [])
      .filter((origin) => /^https?:\/\//.test(origin))
      .map((origin) => origin.replace(/\/\*$/, ""))
      .filter((origin) => !origin.includes("127.0.0.1") && !origin.includes("localhost"));
  } catch {
    granted = [];
  }
  if (!granted.length) {
    const empty = document.createElement("div");
    empty.className = "hint";
    empty.textContent = "No website cookie permissions granted.";
    els.cookieSites.appendChild(empty);
    return;
  }
  for (const origin of granted) {
    const row = document.createElement("div");
    row.className = "cookie-site-row";
    const label = document.createElement("span");
    label.textContent = origin;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary";
    button.textContent = "Revoke";
    button.addEventListener("click", () => {
      void revokeCookieOrigin(origin);
    });
    row.append(label, button);
    els.cookieSites.appendChild(row);
  }
}

async function loadCookieState() {
  const { origin } = await getActiveSite();
  currentCookieSite = origin;
  const sites = await getCookieSites();
  const permission = origin ? await hasCookiePermission(origin) : false;

  if (origin && sites.includes(origin) && !permission) {
    await setCookieSites(sites.filter((site) => site !== origin));
  }
  const enabled = Boolean(origin && permission && sites.includes(origin));

  els.cookieSite.textContent = origin
    ? `Website: ${origin}`
    : "Open an HTTP/HTTPS page to manage site access.";
  els.cookieMode.disabled = !origin;
  els.cookieMode.checked = enabled;
  els.revokeCookie.disabled = !permission;
  const stored = await chrome.storage.local.get(["lastCredentialRevoke"]);
  const lastRevoke = stored.lastCredentialRevoke;
  const sameRevoke =
    lastRevoke && typeof lastRevoke === "object" && lastRevoke.origin === origin;
  els.cookieStatus.textContent = !origin
    ? "Website cookies are not available on this page."
    : !permission && sameRevoke && lastRevoke.ok === false
      ? "Chrome permission revoked. VDT cleanup is pending until the Bridge is reachable."
      : !permission && sameRevoke && lastRevoke.ok === true
        ? Number(lastRevoke.running_jobs || 0) > 0
          ? `Chrome permission revoked. Removed ${Number(lastRevoke.revoked_resolves || 0) + Number(lastRevoke.revoked_jobs || 0)} VDT snapshot(s); ${Number(lastRevoke.running_jobs || 0)} running job(s) keep their snapshot until they finish.`
          : `Chrome permission revoked. Removed ${Number(lastRevoke.revoked_resolves || 0) + Number(lastRevoke.revoked_jobs || 0)} VDT snapshot(s).`
        : !permission
          ? "Cookie permission is not granted."
          : enabled
            ? "Using this website's Chrome login session."
            : "Permission granted; cookie mode is off.";
  await renderCookieSiteList();
}

async function revokeCookieOrigin(origin) {
  const pattern = `${origin}/*`;
  const removed = await chrome.permissions.remove({ origins: [pattern] });
  if (!removed) {
    setPageMessage("Could not revoke the website permission.", true);
    return;
  }
  const sites = await getCookieSites();
  await setCookieSites(sites.filter((site) => site !== origin));
  const cleanup = await send("REVOKE_CREDENTIALS", { origin });
  await loadCookieState();
  if (!cleanup.ok) {
    setPageMessage(
      "Chrome permission revoked. VDT cleanup is pending until the Bridge is reachable.",
      true,
    );
    return;
  }
  const revoked =
    Number(cleanup.data.revoked_resolves || 0) +
    Number(cleanup.data.revoked_jobs || 0);
  const running = Number(cleanup.data.running_jobs || 0);
  setPageMessage(
    running
      ? `Chrome permission revoked. Removed ${revoked} VDT snapshot(s); ${running} running job(s) keep their snapshot until they finish.`
      : `Chrome permission revoked. Removed ${revoked} VDT snapshot(s).`,
  );
}

async function onCookieModeChanged() {
  const origin = currentCookieSite;
  if (!origin) {
    els.cookieMode.checked = false;
    return;
  }
  if (els.cookieMode.checked) {
    let granted = false;
    try {
      // Keep this call before any await: Chrome requires the user gesture.
      granted = await chrome.permissions.request({
        permissions: ["cookies"],
        origins: [`${origin}/*`],
      });
    } catch {
      granted = false;
    }
    if (!granted) {
      els.cookieMode.checked = false;
      setPageMessage("Cookie permission was not granted.", true);
      await loadCookieState();
      return;
    }
    const sites = await getCookieSites();
    await setCookieSites([...sites, origin]);
    setPageMessage("Website cookie permission granted.");
  } else {
    const sites = await getCookieSites();
    await setCookieSites(sites.filter((site) => site !== origin));
    setPageMessage("Cookie mode disabled. Permission remains until revoked.");
  }
  await loadCookieState();
}

function setBadge(text, kind) {
  els.badge.textContent = text;
  els.badge.className = `badge ${kind}`;
}

function renderConnection(data) {
  const error = data && data.error;
  const paired = Boolean(data && data.paired);
  const authenticated = Boolean(data && data.authenticated);
  const listening = data && data.bridge === "listening";

  els.port.value = String((data && data.port) || 47821);
  currentConnection = { paired, authenticated, listening };

  if (listening && authenticated) {
    setBadge("Paired", "ok");
    els.connectionStatus.textContent = "Bridge listening";
    els.connectionDetail.textContent = "Authenticated. Ready to download.";
  } else if (listening && paired) {
    setBadge("Check token", "warn");
    els.connectionStatus.textContent = "Bridge listening";
    els.connectionDetail.textContent =
      error && (error.code === "unauthorized" || error.code === "invalid_token")
        ? "Invalid token. Forget it and paste the current token from VDT."
        : error && error.code === "origin_denied"
          ? "This extension origin is not allowed by VDT."
          : "Bridge is reachable, but authentication failed.";
  } else if (listening) {
    setBadge("Not paired", "warn");
    els.connectionStatus.textContent = "Bridge listening";
    els.connectionDetail.textContent = "Paste a bridge token to pair.";
  } else if (error && error.code === "background_unavailable") {
    setBadge("Reload", "bad");
    els.connectionStatus.textContent = "Extension background unavailable";
    els.connectionDetail.textContent = error.message;
  } else {
    setBadge("Offline", "bad");
    els.connectionStatus.textContent =
      error && error.code === "origin_denied"
        ? "Extension origin denied"
        : "App unavailable or bridge disabled";
    els.connectionDetail.textContent =
      error && error.message
        ? error.message
        : "Open VDT and enable the Extension Bridge.";
  }

  els.token.value = "";
  els.token.placeholder = paired
    ? "•••••••• (saved)"
    : "Paste the token from VDT";
  applyButtonState();
}

async function loadSettings() {
  const response = await send("GET_SETTINGS");
  if (response.ok) {
    els.path.value = response.data.download_path || "";
  }
}

async function refresh() {
  setBusy(true);
  try {
    const response = await send("GET_CONNECTION_STATUS");
    if (!response.ok) {
      renderConnection({ paired: false, authenticated: false, error: response.error });
      return;
    }
    renderConnection(response.data);
    if (response.data.authenticated) {
      await loadSettings();
    } else {
      els.path.value = "";
    }
  } finally {
    setBusy(false);
    await loadCookieState();
  }
}

async function connect() {
  const token = els.token.value.trim();
  console.log("[VDT] connect clicked", {
    tokenPresent: Boolean(token),
    port: Number(els.port.value),
    paired: currentConnection.paired,
    busy,
  });
  if (!token) {
    setPageMessage("Enter the bridge token from VDT.", true);
    return;
  }
  const port = Number(els.port.value);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    setPageMessage("Port must be between 1 and 65535.", true);
    return;
  }
  setBusy(true);
  try {
    const response = await send("SAVE_TOKEN", { token, port });
    if (!response.ok) {
      setPageMessage(response.error.message || "Could not pair with VDT.", true);
      return;
    }
    setPageMessage("Paired successfully.");
    await refresh();
  } finally {
    setBusy(false);
  }
}

async function forget() {
  setBusy(true);
  try {
    const response = await send("CLEAR_TOKEN");
    if (!response.ok) {
      setPageMessage(response.error.message || "Could not forget the token.", true);
      return;
    }
    els.token.value = "";
    els.path.value = "";
    setPageMessage("Token forgotten.");
    await refresh();
  } finally {
    setBusy(false);
  }
}

async function savePath() {
  const path = els.path.value.trim();
  if (!path) {
    setPageMessage("Enter a download folder.", true);
    return;
  }
  setBusy(true);
  try {
    const response = await send("UPDATE_SETTINGS", { download_path: path });
    setPageMessage(
      response.ok ? "Download path saved." : response.error.message || "Could not save the path.",
      !response.ok,
    );
    if (response.ok) {
      els.path.value = response.data.download_path || path;
    }
  } finally {
    setBusy(false);
  }
}

async function openApp() {
  setBusy(true);
  try {
    const response = await send("OPEN_APP");
    if (!response.ok) {
      setPageMessage(response.error.message || "Could not open VDT.", true);
      return;
    }
    setPageMessage(
      response.data.mode === "bridge"
        ? "VDT window opened."
        : "Opening VDT… approve the browser prompt if shown.",
    );
  } finally {
    setBusy(false);
  }
}

async function downloadPage() {
  setPageMessage("");
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab || !Number.isInteger(tab.id) || typeof tab.url !== "string" || !/^https?:\/\//i.test(tab.url)) {
    setPageMessage("This page cannot be used for downloads.", true);
    return;
  }
  setBusy(true);
  try {
    const response = await send("OPEN_OVERLAY", {
      tabId: tab.id,
      url: tab.url,
    });
    if (!response.ok) {
      setPageMessage(response.error.message || "Could not open the download overlay.", true);
      return;
    }
    setPageMessage("Overlay opened on the page.");
    window.setTimeout(() => window.close(), 500);
  } finally {
    setBusy(false);
  }
}

els.connect.addEventListener("click", connect);
els.forget.addEventListener("click", forget);
els.savePath.addEventListener("click", savePath);
els.openApp.addEventListener("click", openApp);
els.downloadPage.addEventListener("click", downloadPage);
els.cookieMode.addEventListener("change", () => {
  void onCookieModeChanged();
});
els.revokeCookie.addEventListener("click", () => {
  if (currentCookieSite) {
    void revokeCookieOrigin(currentCookieSite);
  }
});

chrome.permissions.onAdded.addListener(() => {
  void loadCookieState();
});
chrome.permissions.onRemoved.addListener(() => {
  void loadCookieState();
});

refresh();
