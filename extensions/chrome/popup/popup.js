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
};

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

refresh();
