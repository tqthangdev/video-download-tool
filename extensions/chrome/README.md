# Video Download Tool — Chrome Extension MVP

Chrome/Chromium Manifest V3 extension for sending a page or a video element to
the Video Download Tool desktop app. The extension talks to the app only over
the authenticated loopback HTTP Bridge.

## Stable extension ID

```text
bilfjdgaadcokjejhfceglclnjfdieek
```

The ID is derived from the public key in `manifest.json`. Do not change or
regenerate that key for this MVP. The private key is kept outside this
repository and is not required for loading unpacked. Verify the ID at
`chrome://extensions` after loading, or run:

```bash
cd extensions/chrome
node scripts/extension-id.js
```

## Install (unpacked)

1. Open `chrome://extensions`.
2. Enable **Developer mode**.
3. Choose **Load unpacked** and select `extensions/chrome`.
4. Confirm the extension ID is `bilfjdgaadcokjejhfceglclnjfdieek`.

## Pair with the desktop app

1. In VDT open **Extension → Cấu hình**.
2. Enter the extension ID above.
3. Enable **Chrome Extension Bridge**. Keep the bridge port at `47821` unless
   you intentionally change it.
4. Click **Copy** on the token.
5. Open the extension popup, paste the token, choose the same port if changed,
   and click **Connect**.
6. A successful pairing shows **Bridge listening** and **Paired / Authenticated**.
   The token is then masked in the popup and stored only in
   `chrome.storage.local` for trusted extension contexts.

The token is sent by the background service worker in the `X-VDT-Token`
header. It is never sent to a page or content script.

If VDT is not running, use **Open VDT**. If the bridge is reachable, this asks
the app to focus its window; otherwise it attempts the user-level
`videodownloadtool://open` protocol. The protocol is registered by the user in
**Extension → Cấu hình → URL Protocol**; it is not registered automatically.

## Usage

- Right-click a page → **Download with Video Download Tool**.
- Right-click a video element → the same menu; HTTP/HTTPS video sources are
  used when possible.
- Blob/data/filesystem video sources fall back to the page URL.
- Toolbar popup → **Download current page** opens the same overlay.
- Only the top frame is injected, and only after a user action. There is no
  always-on content script, no player button injection, no iframe support and no
  MutationObserver in this MVP.
- The overlay has a close button, Escape to close, Cancel resolve, real format
  choices from VDT and an enqueue result state. Closing the overlay does not
  delete the server-side resolve; only **Cancel** calls `DELETE /resolve/{id}`.

## Permissions

```json
{
  "permissions": ["contextMenus", "storage", "scripting", "activeTab"],
  "host_permissions": ["http://127.0.0.1/*"]
}
```

There is no `<all_urls>` host permission, no `tabs` permission, no cookies,
webRequest, nativeMessaging or all-frames content script. `activeTab` and
`scripting` are used only after a context-menu action or popup user gesture.
The loopback host permission is for the VDT bridge only.

## Port changes

The VDT bridge port is editable in **Extension → Cấu hình**. The extension
defaults to `47821`; if you change it, enter the same port in the popup before
pairing. The API host is fixed to `127.0.0.1`; the popup cannot point the
extension at an arbitrary host.

## Development checks

```bash
cd extensions/chrome
node --check api.js
node --check background.js
node --check content.js
node --check popup/popup.js
node --test tests/*.test.js
```

The extension has no build step and no UI framework.

## Current limitations

- No cookie support, iframe support, webRequest/media monitoring or Native
  Messaging.
- No player-button auto-injection, DRM bypass or Chrome Web Store packaging.
- A page whose URL is `chrome://`, the Chrome Web Store or otherwise blocks
  scripting cannot be processed; the extension reports a friendly error.
- Live streams are detected by the backend but are not downloadable in this MVP.
- If VDT is not running, the popup cannot tell “app stopped” apart from “bridge
  disabled” because there is no local listener to query; it displays that
  combined state.
