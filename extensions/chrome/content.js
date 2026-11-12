(() => {
  "use strict";

  if (window.top !== window) {
    return;
  }
  if (window.__vdtOverlayInstalled) {
    return;
  }
  window.__vdtOverlayInstalled = true;

  const HOST_ID = "vdt-overlay-host";
  const INITIAL_POLL_MS = 1000;
  const MAX_POLL_BACKOFF_MS = 5000;
  const MAX_POLL_MS = 190000;
  const OVERLAY_CSS = String.raw`:host {
  all: initial;
}

* {
  box-sizing: border-box;
}

.vdt-panel {
  position: fixed;
  top: 18px;
  right: 18px;
  z-index: 2147483647;
  display: flex;
  flex-direction: column;
  width: min(430px, calc(100vw - 32px));
  max-height: min(680px, calc(100vh - 36px));
  overflow: hidden;
  border: 1px solid #5d626b;
  border-radius: 10px;
  background: #1e1e1e;
  box-shadow: 0 18px 50px rgba(0, 0, 0, .55);
  color: #e0e0e0;
  font: 13px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif;
}

.vdt-panel * {
  box-sizing: border-box;
}

.vdt-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 12px 14px;
  border-bottom: 1px solid #41454d;
  background: #25282e;
}

.vdt-title-wrap {
  min-width: 0;
}

.vdt-title {
  margin: 0;
  color: #ff9800;
  font-size: 14px;
  font-weight: 650;
}

.vdt-subtitle {
  margin: 2px 0 0;
  color: #9e9e9e;
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: .07em;
}

.vdt-close {
  flex: 0 0 auto;
  width: 28px;
  height: 28px;
  padding: 0;
  border: 1px solid #4b5059;
  border-radius: 6px;
  background: #2d3037;
  color: #cfcfcf;
  font: 18px/1 system-ui, sans-serif;
  cursor: pointer;
}

.vdt-close:hover {
  border-color: #ef5350;
  color: #fff;
}

.vdt-body {
  min-height: 90px;
  padding: 14px;
  overflow: auto;
}

.vdt-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
  padding: 24px 10px;
  text-align: center;
}

.vdt-spinner {
  width: 28px;
  height: 28px;
  border: 3px solid #3a3e46;
  border-top-color: #4caf50;
  border-radius: 50%;
  animation: vdt-spin .8s linear infinite;
}

@keyframes vdt-spin {
  to { transform: rotate(360deg); }
}

.vdt-heading {
  margin: 0;
  color: #e0e0e0;
  font-size: 14px;
  font-weight: 650;
}

.vdt-text {
  margin: 0;
  color: #9e9e9e;
  font-size: 12px;
}

.vdt-error {
  color: #ef9a9a;
}

.vdt-media {
  display: flex;
  gap: 10px;
  margin-bottom: 12px;
}

.vdt-thumb {
  width: 112px;
  height: 63px;
  flex: 0 0 auto;
  border: 1px solid #41454d;
  border-radius: 6px;
  object-fit: cover;
  background: #2d3037;
}

.vdt-media-text {
  min-width: 0;
}

.vdt-video-title {
  display: -webkit-box;
  overflow: hidden;
  margin: 0;
  color: #f0f0f0;
  font-size: 13px;
  font-weight: 600;
  line-height: 1.35;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 3;
}

.vdt-section-title {
  margin: 14px 0 6px;
  color: #9e9e9e;
  font-size: 10px;
  font-weight: 650;
  letter-spacing: .06em;
  text-transform: uppercase;
}

.vdt-format-list {
  display: grid;
  gap: 6px;
}

.vdt-format {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  padding: 8px 10px;
  border: 1px solid #41454d;
  border-radius: 6px;
  background: #25282e;
  color: #e0e0e0;
  text-align: left;
  font: inherit;
  cursor: pointer;
}

.vdt-format:hover:not(:disabled) {
  border-color: #4caf50;
  background: #2b3430;
}

.vdt-format:disabled {
  cursor: default;
  opacity: .55;
}

.vdt-format-main {
  min-width: 0;
}

.vdt-format-label {
  display: block;
  overflow: hidden;
  color: #e0e0e0;
  font-size: 12px;
  font-weight: 600;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.vdt-format-meta {
  display: block;
  color: #9e9e9e;
  font-size: 10px;
}

.vdt-format-type {
  flex: 0 0 auto;
  padding: 2px 6px;
  border: 1px solid #4b5059;
  border-radius: 999px;
  color: #9e9e9e;
  font-size: 9px;
  text-transform: uppercase;
}

.vdt-actions {
  display: flex;
  gap: 8px;
  margin-top: 12px;
}

.vdt-button {
  padding: 7px 11px;
  border: 1px solid #4b5059;
  border-radius: 5px;
  background: #2d3037;
  color: #e0e0e0;
  font: inherit;
  cursor: pointer;
}

.vdt-button:hover:not(:disabled) {
  border-color: #4caf50;
}

.vdt-button:disabled {
  opacity: .5;
  cursor: default;
}

.vdt-button-primary {
  border-color: rgba(76, 175, 80, .7);
  background: rgba(76, 175, 80, .16);
  color: #b9f6ca;
}

.vdt-button-danger {
  margin-left: auto;
  color: #ef9a9a;
}

.vdt-toast {
  margin-top: 10px;
  padding: 8px 10px;
  border: 1px solid #3d4b40;
  border-radius: 5px;
  background: #243028;
  color: #b9f6ca;
  font-size: 12px;
}

.vdt-toast-error {
  border-color: #5a3838;
  background: #332323;
  color: #ef9a9a;
}

.vdt-link {
  color: #81c784;
  text-decoration: underline;
  cursor: pointer;
}`;

  let overlay = null;
  let current = null;
  let pollTimer = null;
  let pollFailures = 0;
  let operationInFlight = false;

  const TRANSIENT_ERRORS = new Set(["app_unavailable", "timeout", "internal_error"]);

  function isHttpUrl(value) {
    try {
      const parsed = new URL(String(value));
      return (
        (parsed.protocol === "http:" || parsed.protocol === "https:") &&
        !parsed.username &&
        !parsed.password
      );
    } catch {
      return false;
    }
  }

  function send(type, payload = {}) {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage({ type, payload }, (response) => {
          if (chrome.runtime.lastError) {
            resolve({
              ok: false,
              error: {
                code: "background_unavailable",
                message: "Extension background is unavailable. Reload the extension.",
              },
            });
            return;
          }
          resolve(response || {
            ok: false,
            error: { code: "internal_error", message: "No response from the extension." },
          });
        });
      } catch {
        resolve({
          ok: false,
          error: {
            code: "background_unavailable",
            message: "The extension background is unavailable. Reload the extension.",
          },
        });
      }
    });
  }

  function formatSize(size) {
    if (!Number.isFinite(size) || size <= 0) {
      return "";
    }
    const units = ["B", "KB", "MB", "GB", "TB"];
    let value = size;
    let index = 0;
    while (value >= 1024 && index < units.length - 1) {
      value /= 1024;
      index += 1;
    }
    return `${index === 0 ? Math.round(value) : value.toFixed(1)} ${units[index]}`;
  }

  function errorText(error) {
    const code = error && error.code ? error.code : "internal_error";
    const messages = {
      app_unavailable:
        "Video Download Tool is not running, or the Extension Bridge is disabled.",
      background_unavailable:
        "The extension background is unavailable. Reload the extension.",
      not_paired: "Pair this extension with Video Download Tool first.",
      unauthorized: "The bridge token is invalid. Pair the extension again.",
      invalid_token: "The bridge token is invalid. Pair the extension again.",
      origin_denied: "Video Download Tool does not allow this extension origin.",
      invalid_url: "This page or video URL is not supported.",
      resolve_failed: "Video Download Tool could not resolve this page.",
      resolve_expired: "This resolve session has expired. Try again.",
      resolve_not_found: "This resolve session no longer exists.",
      too_many_resolves: "Too many resolve requests are running. Try again shortly.",
      session_changed: "The VDT session changed. Try again.",
      engine_stopping: "Video Download Tool is stopping. Try again shortly.",
      shutting_down: "Video Download Tool is shutting down. Try again shortly.",
      timeout: "The request timed out. Try again.",
      storage_unavailable: "The extension cannot securely access its storage.",
      cookie_permission_required:
        "Grant cookie permission for this website from the extension popup.",
      cookie_partitioned:
        "Partitioned cookies are not supported. Try a non-partitioned Chrome session.",
      cookie_api_error: "Chrome could not read cookies for this website.",
      cookie_too_large: "The website cookie set is too large.",
      cookie_storage_failed: "VDT could not create a secure cookie file.",
      invalid_cookie: "The website cookies were rejected.",
      restricted_page: "This page does not allow extension scripting.",
    };
    return messages[code] || "The request could not be completed. Try again.";
  }

  function clearPoll() {
    if (pollTimer !== null) {
      clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  function setSubtitle(text) {
    if (overlay) {
      overlay.subtitle.textContent = text;
    }
  }

  function createButton(label, className, onClick, disabled = false) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = `vdt-button ${className || ""}`.trim();
    button.textContent = label;
    button.disabled = Boolean(disabled);
    button.addEventListener("click", onClick);
    return button;
  }

  function createActions() {
    const actions = document.createElement("div");
    actions.className = "vdt-actions";
    return actions;
  }

  function ensureOverlay() {
    if (overlay) {
      return overlay;
    }

    const host = document.createElement("div");
    host.id = HOST_ID;
    const shadow = host.attachShadow({ mode: "closed" });
    const style = document.createElement("style");
    style.textContent = OVERLAY_CSS;
    shadow.appendChild(style);

    const panel = document.createElement("section");
    panel.className = "vdt-panel";
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-label", "Video Download Tool");

    const header = document.createElement("header");
    header.className = "vdt-header";
    const titleWrap = document.createElement("div");
    titleWrap.className = "vdt-title-wrap";
    const title = document.createElement("h2");
    title.className = "vdt-title";
    title.textContent = "Video Download Tool";
    const subtitle = document.createElement("p");
    subtitle.className = "vdt-subtitle";
    subtitle.textContent = "Ready";
    titleWrap.append(title, subtitle);

    const close = document.createElement("button");
    close.type = "button";
    close.className = "vdt-close";
    close.setAttribute("aria-label", "Close");
    close.title = "Close";
    close.textContent = "×";
    close.addEventListener("click", closeOverlay);

    const body = document.createElement("div");
    body.className = "vdt-body";

    header.append(titleWrap, close);
    panel.append(header, body);
    shadow.appendChild(panel);
    document.documentElement.appendChild(host);
    document.addEventListener("keydown", onKeyDown, true);

    overlay = { host, shadow, panel, body, subtitle, close };
    return overlay;
  }

  function renderLoading(text, allowCancel) {
    const view = ensureOverlay();
    view.body.replaceChildren();
    const state = document.createElement("div");
    state.className = "vdt-state";
    const spinner = document.createElement("div");
    spinner.className = "vdt-spinner";
    const heading = document.createElement("p");
    heading.className = "vdt-heading";
    heading.textContent = "Working on it";
    const detail = document.createElement("p");
    detail.className = "vdt-text";
    detail.textContent = text;

    const actions = createActions();
    if (allowCancel) {
      actions.appendChild(
        createButton("Cancel", "vdt-button-danger", cancelResolve),
      );
    }
    state.append(spinner, heading, detail);
    view.body.append(state, actions);
    setSubtitle("Resolving");
  }

  function renderMessage(headingText, detailText, allowRetry) {
    const view = ensureOverlay();
    view.body.replaceChildren();
    const state = document.createElement("div");
    state.className = "vdt-state";
    const heading = document.createElement("p");
    heading.className = "vdt-heading";
    heading.textContent = headingText;
    const detail = document.createElement("p");
    detail.className = "vdt-text";
    detail.textContent = detailText;
    state.append(heading, detail);

    const actions = createActions();
    if (allowRetry && current && current.url) {
      actions.appendChild(
        createButton("Retry", "vdt-button-primary", () => {
          if (current) {
            void startResolve(current.url, current.referer);
          }
        }),
      );
    }
    actions.appendChild(createButton("Close", "", closeOverlay));
    state.appendChild(actions);
    view.body.appendChild(state);
    setSubtitle(headingText);
  }

  function renderError(error, allowRetry = true) {
    const view = ensureOverlay();
    view.body.replaceChildren();
    const state = document.createElement("div");
    state.className = "vdt-state";
    const heading = document.createElement("p");
    heading.className = "vdt-heading";
    heading.textContent = "Could not download";
    const detail = document.createElement("p");
    detail.className = "vdt-text vdt-error";
    detail.textContent = errorText(error);
    state.append(heading, detail);

    const actions = createActions();
    if (allowRetry && current && current.url) {
      actions.appendChild(
        createButton("Retry", "vdt-button-primary", () => {
          if (current) {
            void startResolve(current.url, current.referer);
          }
        }),
      );
    }
    actions.appendChild(
      createButton("Open App", "", () => {
        launchProtocol();
      }),
    );
    actions.appendChild(createButton("Close", "", closeOverlay));
    state.appendChild(actions);
    view.body.appendChild(state);
    setSubtitle("Needs attention");
  }

  function launchProtocol() {
    const anchor = document.createElement("a");
    anchor.href = "videodownloadtool://open";
    anchor.style.display = "none";
    (overlay ? overlay.shadow : document.documentElement).appendChild(anchor);
    anchor.click();
    anchor.remove();
  }

  function appendToast(message, isError = false) {
    if (!overlay) {
      return;
    }
    const toast = document.createElement("div");
    toast.className = `vdt-toast ${isError ? "vdt-toast-error" : ""}`.trim();
    toast.textContent = message;
    overlay.body.appendChild(toast);
  }

  function schedulePoll(delay) {
    clearPoll();
    if (!current || !current.resolveId) {
      return;
    }
    const elapsed = Date.now() - current.startedAt;
    if (elapsed >= MAX_POLL_MS) {
      renderError({ code: "timeout" }, true);
      return;
    }
    const wait = Math.max(INITIAL_POLL_MS, Math.min(Number(delay) || INITIAL_POLL_MS, MAX_POLL_BACKOFF_MS));
    pollTimer = setTimeout(() => {
      pollTimer = null;
      void pollResolve();
    }, wait);
  }

  async function pollResolve() {
    if (!current || !current.resolveId) {
      return;
    }
    const resolveId = current.resolveId;
    const response = await send("GET_RESOLVE", { resolve_id: resolveId });
    if (!current || current.resolveId !== resolveId) {
      return;
    }
    if (!response.ok) {
      const code = response.error && response.error.code;
      if (TRANSIENT_ERRORS.has(code)) {
        pollFailures += 1;
        schedulePoll(Math.min(INITIAL_POLL_MS * 2 ** pollFailures, MAX_POLL_BACKOFF_MS));
        return;
      }
      clearPoll();
      renderError(response.error, true);
      return;
    }
    pollFailures = 0;
    handleResolveData(response.data);
  }

  function handleResolveData(data) {
    if (!data || typeof data.status !== "string") {
      clearPoll();
      renderError({ code: "internal_error" }, true);
      return;
    }

    if (data.resolve_id) {
      current.resolveId = data.resolve_id;
    }
    if (typeof data.cookie_mode === "boolean") {
      current.cookieMode = data.cookie_mode;
      current.cookieCount = Number.isInteger(data.cookie_count)
        ? data.cookie_count
        : 0;
    }

    if (data.status === "pending" || data.status === "processing") {
      renderLoading(
        data.status === "processing"
          ? "Extracting video information…"
          : "Waiting for Video Download Tool…",
        true,
      );
      schedulePoll(Number(data.poll_after_ms) || INITIAL_POLL_MS);
      return;
    }

    clearPoll();

    if (data.status === "completed") {
      const formats = Array.isArray(data.formats) ? data.formats : [];
      current.sessionId = typeof data.session_id === "string" ? data.session_id : "";
      current.formats = formats;
      current.data = data;
      if (!current.sessionId || formats.length === 0) {
        renderError({ code: "resolve_failed" }, true);
        return;
      }
      renderFormats(data);
      return;
    }

    if (data.status === "failed") {
      renderError(data.error || { code: "resolve_failed" }, true);
      return;
    }
    if (data.status === "expired") {
      renderError({ code: "resolve_expired" }, true);
      return;
    }
    if (data.status === "cancelled") {
      renderMessage("Cancelled", "The resolve was cancelled.", true);
      return;
    }
    renderError({ code: "internal_error" }, true);
  }

  function addMedia(data) {
    const media = document.createElement("div");
    media.className = "vdt-media";

    if (isHttpUrl(data.thumbnail)) {
      const thumb = document.createElement("img");
      thumb.className = "vdt-thumb";
      thumb.alt = "";
      thumb.loading = "lazy";
      thumb.referrerPolicy = "no-referrer";
      thumb.src = data.thumbnail;
      thumb.addEventListener("error", () => thumb.remove());
      media.appendChild(thumb);
    }

    const text = document.createElement("div");
    text.className = "vdt-media-text";
    const title = document.createElement("p");
    title.className = "vdt-video-title";
    title.textContent = typeof data.title === "string" ? data.title : "Untitled video";
    text.appendChild(title);
    if (data.is_live) {
      const live = document.createElement("p");
      live.className = "vdt-text";
      live.textContent = "Live stream detection: not supported yet.";
      text.appendChild(live);
    }
    media.appendChild(text);
    return media;
  }

  function addFormatGroup(title, formats, allButtons) {
    if (formats.length === 0) {
      return;
    }
    const heading = document.createElement("h3");
    heading.className = "vdt-section-title";
    heading.textContent = title;
    overlay.body.appendChild(heading);

    const list = document.createElement("div");
    list.className = "vdt-format-list";
    for (const format of formats) {
      if (!format || typeof format.choice_id !== "string" || !format.choice_id) {
        continue;
      }
      const button = document.createElement("button");
      button.type = "button";
      button.className = "vdt-format";
      const main = document.createElement("span");
      main.className = "vdt-format-main";
      const label = document.createElement("span");
      label.className = "vdt-format-label";
      label.textContent = typeof format.label === "string" ? format.label : "Unknown quality";
      const meta = document.createElement("span");
      meta.className = "vdt-format-meta";
      const size = formatSize(format.size);
      meta.textContent = [
        typeof format.container === "string" ? format.container.toUpperCase() : "",
        size,
      ]
        .filter(Boolean)
        .join(" · ");
      main.append(label, meta);

      const type = document.createElement("span");
      type.className = "vdt-format-type";
      type.textContent =
        format.type === "audio" ? "Audio" : format.type === "video" ? "Video" : "File";
      button.append(main, type);
      allButtons.push(button);
      button.addEventListener("click", () => {
        void enqueueChoice(format, allButtons);
      });
      list.appendChild(button);
    }
    overlay.body.appendChild(list);
  }

  function renderFormats(data) {
    const view = ensureOverlay();
    view.body.replaceChildren();
    view.body.appendChild(addMedia(data));

    const allButtons = [];
    const formats = current.formats;
    const videos = formats.filter((item) => item && item.type === "video");
    const audios = formats.filter((item) => item && item.type === "audio");
    const others = formats.filter(
      (item) => item && item.type !== "video" && item.type !== "audio",
    );

    addFormatGroup("Video", videos, allButtons);
    addFormatGroup("Audio", audios, allButtons);
    addFormatGroup("Other", others, allButtons);

    if (allButtons.length === 0) {
      renderError({ code: "resolve_failed" }, true);
      return;
    }

    if (current.cookieMode) {
      const cookieHint = document.createElement("p");
      cookieHint.className = "vdt-text";
      cookieHint.textContent =
        current.cookieCount > 0
          ? "Using this website's Chrome login session."
          : "Cookie mode is enabled, but Chrome returned no matching cookies.";
      view.body.appendChild(cookieHint);
    }

    const hint = document.createElement("p");
    hint.className = "vdt-text";
    hint.textContent = "Choose a format. The download is added to the VDT queue.";
    view.body.appendChild(hint);
    setSubtitle("Ready");
  }

  function resultMessage(data) {
    if (data && data.result === "already_downloaded") {
      return "Already downloaded.";
    }
    if (data && data.result === "already_running") {
      return "Already downloading.";
    }
    if (data && data.result === "already_queued") {
      return "Already queued.";
    }
    if (data && data.started) {
      return "Download started.";
    }
    if (data && data.result === "resume") {
      return "Added to queue.";
    }
    return "Added to queue.";
  }

  async function enqueueChoice(format, buttons) {
    if (operationInFlight || !current || !current.sessionId) {
      return;
    }
    operationInFlight = true;
    for (const button of buttons) {
      button.disabled = true;
    }
    setSubtitle("Enqueuing");

    const operationId = crypto.randomUUID();
    const response = await send("ENQUEUE", {
      session_id: current.sessionId,
      choice_id: format.choice_id,
      operation_id: operationId,
      auto_start: true,
    });

    if (!response.ok) {
      operationInFlight = false;
      for (const button of buttons) {
        button.disabled = false;
      }
      setSubtitle("Ready");
      appendToast(errorText(response.error), true);
      return;
    }

    operationInFlight = false;
    const view = ensureOverlay();
    view.body.replaceChildren();
    const state = document.createElement("div");
    state.className = "vdt-state";
    const heading = document.createElement("p");
    heading.className = "vdt-heading";
    heading.textContent = "Queued";
    const detail = document.createElement("p");
    detail.className = "vdt-text";
    detail.textContent = resultMessage(response.data);
    const actions = createActions();
    actions.appendChild(
      createButton("Download another format", "vdt-button-primary", () => {
        if (current && current.data) {
          renderFormats(current.data);
        }
      }),
    );
    actions.appendChild(createButton("Close", "", closeOverlay));
    state.append(heading, detail, actions);
    view.body.appendChild(state);
    setSubtitle("Queued");
  }

  async function cancelResolve() {
    clearPoll();
    if (current && current.resolveId) {
      await send("CANCEL_RESOLVE", { resolve_id: current.resolveId });
    }
    renderMessage("Cancelled", "The resolve was cancelled.", true);
  }

  async function startResolve(url, referer) {
    clearPoll();
    if (!isHttpUrl(url)) {
      renderError({ code: "invalid_url" }, false);
      return;
    }
    current.url = url;
    current.referer = isHttpUrl(referer) ? referer : url;
    current.startedAt = Date.now();
    current.resolveId = null;
    current.sessionId = "";
    current.formats = [];
    current.data = null;
    renderLoading("Sending the request to Video Download Tool…", true);
    const response = await send("START_RESOLVE", {
      url: current.url,
      referer: current.referer,
    });
    if (!current || current.url !== url) {
      return;
    }
    if (!response.ok) {
      renderError(response.error, true);
      return;
    }
    handleResolveData(response.data);
  }

  function openOverlay(url, referer) {
    if (!isHttpUrl(url)) {
      return false;
    }
    ensureOverlay();
    overlay.host.style.display = "block";
    overlay.body.replaceChildren();
    operationInFlight = false;
    current = {
      url,
      referer: isHttpUrl(referer) ? referer : url,
      resolveId: null,
      sessionId: "",
      formats: [],
      data: null,
      cookieMode: false,
      cookieCount: 0,
      startedAt: Date.now(),
    };
    setSubtitle("Opening");
    void startResolve(url, referer);
    return true;
  }

  function closeOverlay() {
    clearPoll();
    operationInFlight = false;
    current = null;
    if (overlay) {
      overlay.host.remove();
      overlay = null;
    }
    document.removeEventListener("keydown", onKeyDown, true);
  }

  function onKeyDown(event) {
    if (event.key === "Escape" && overlay) {
      event.stopPropagation();
      closeOverlay();
    }
  }

  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (!message || message.type !== "OPEN_OVERLAY") {
      return false;
    }
    if (
      !sender ||
      sender.id !== chrome.runtime.id ||
      !message.payload ||
      typeof message.payload.url !== "string" ||
      !isHttpUrl(message.payload.url)
    ) {
      sendResponse({
        ok: false,
        error: { code: "invalid_url", message: "Invalid overlay URL." },
      });
      return false;
    }
    const opened = openOverlay(
      message.payload.url,
      typeof message.payload.referer === "string"
        ? message.payload.referer
        : message.payload.url,
    );
    sendResponse(
      opened
        ? { ok: true, data: { opened: true } }
        : { ok: false, error: { code: "invalid_url", message: "Invalid overlay URL." } },
    );
    return false;
  });
})();
