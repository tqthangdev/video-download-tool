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
header. It is never sent to a page or content script. Chrome Service Workers
may omit `Origin` for host-permission loopback fetches, so the background also
asserts its exact extension origin in `X-VDT-Extension-Origin`; the bridge
accepts that value only when it is in the exact allowlist. The bridge still
requires the token for every sensitive endpoint; the origin header is not an
authentication substitute. It binds only `127.0.0.1` and rejects any Host header
that is not the exact bound loopback authority, including DNS-rebinding
hostnames and duplicate Host headers.

Resolve and referer URLs are restricted to absolute HTTP/HTTPS URLs. Private,
loopback, link-local, multicast, reserved, IPv4-mapped IPv6 and translation IP
literals are rejected. Hostnames are canonicalized with IDNA/UTS #46 and the
canonical URL is passed to the HTTP client, so the validator and client agree on
the authority. Hostname resolution and redirect pinning remain the next
network-egress milestone.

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

## Browser login cookies

Cookie mode is **off by default**. Public downloads and the original Phase 5
flow never ask for cookie permission.

In the popup, under **Website login session**:

1. Open the target HTTP/HTTPS website and open the popup.
2. Enable **Use this website's Chrome login session**.
3. Chrome asks for optional `cookies` plus host permission for that exact
   origin. Declining leaves normal downloads unchanged.
4. The background reads cookies with `chrome.cookies.getAll({url})` only for
   that website. Cookie values are sent directly to VDT over the authenticated
   loopback Bridge and are never sent to the content script, overlay, DOM,
   `chrome.storage`, URL or logs.
5. VDT writes a random, owner-only Netscape cookie file, uses it for yt-dlp
   metadata extraction and the download, then removes it when the job finishes,
   fails, is cancelled, is cleared, or the resolve/session expires. A queued or
   paused job keeps its file for at most **7 days** from ownership transfer;
   unreferenced files are removed after a **24-hour orphan TTL**. Startup cleanup
   is reference-aware and never deletes a file still referenced by a live Job.
6. **Revoke website permission** removes the Chrome permission, disables future
   extraction, and asks VDT to invalidate unused resolve snapshots and
   queued/paused Jobs for that exact origin. If the Bridge is unavailable the
   origin stays in a local retry queue (origin only, no cookie values) and the
   popup reports cleanup as pending. A **running** download keeps its snapshot
   until it ends; the popup reports that count instead of claiming everything was
   revoked. This is an intentional explicit limitation.

The popup also lists granted website origins and lets the user revoke each one.
Cookie values are never displayed, and no cookie value is stored by the
extension. Partitioned cookies are rejected with a clear error in this MVP
because they cannot be represented accurately in the shared yt-dlp cookie jar.

The bridge token and cookie permissions are independent: pairing token
regeneration/Forget stops future authenticated requests but does not create
cookies; an already-queued VDT job keeps its job-bound credential snapshot until
the download lifecycle ends, unless the user explicitly revokes that website
permission.

## Permissions

```json
{
  "permissions": ["contextMenus", "storage", "scripting", "activeTab"],
  "optional_permissions": ["cookies"],
  "host_permissions": ["http://127.0.0.1/*"],
  "optional_host_permissions": ["http://*/*", "https://*/*"]
}
```

There is no `<all_urls>` required host permission, no `tabs` permission, no
webRequest, nativeMessaging, debugger or all-frames content script. `activeTab`
and `scripting` are used only after a context-menu action or popup user gesture.
The loopback required host permission is for the VDT bridge only; website cookie
access is requested at runtime for one exact origin at a time.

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

## Manual test checklist for cookies

1. Public website: cookie mode off, download normally.
2. Login-only website without permission: cookie mode cannot be enabled; normal
   flow is unchanged.
3. Grant permission for one site; verify the site appears under granted sites.
4. Download with the Chrome login session; verify VDT receives the authenticated
   format/download.
5. Reopen the popup; verify permission and cookie mode state are reflected.
6. Revoke permission in the popup and in `chrome://extensions`; verify future
   cookie extraction is refused, the site disappears from the list, and VDT
   removes unused resolve/queued snapshot counts.
7. Revoke while a job is queued and while a job is paused; verify both become
   `Credential expired`, not anonymous downloads.
8. Revoke while a job is running; verify it finishes with its existing snapshot
   and the popup reports that running job instead of claiming full revocation.
9. Revoke while the Bridge is unavailable; verify cleanup is reported as pending
   and retried after reconnecting/pairing.
10. Try again after revocation: verify a friendly cookie-permission error.
11. Expire/log out the website session; verify the resolve fails clearly and can
   be retried after signing in again and re-granting if needed.
12. Forget the VDT pairing token; verify cookie permission UI remains separate and
   no new cookie is created.
13. Regenerate the bridge token; verify future requests require the new token.
14. Close and restart Chrome; verify stored permission state is still reported
    accurately.
15. Restart VDT with a queued/paused cookie job; verify its credential survives
    within the 7-day TTL and is not treated as a 24-hour orphan.
16. Let the 7-day TTL expire (or use a test clock) on a queued/paused job; verify
    it becomes `Credential expired`, the file is removed, and no anonymous
    download starts.
17. Cancel a resolve and a download; verify the corresponding credential file is
    removed.
18. Delete a job, clear the queue, and delete a session; verify their credential
    files are removed.
19. Verify no cookie value appears in the popup, overlay, DOM, network URL, log,
    or `chrome.storage`.
20. Verify two websites cannot use each other's credential snapshots.

## Current limitations

- Partitioned cookies are rejected; Chrome may not expose a partition-compatible
  cookie jar for this MVP.
- A cookie snapshot already in use by a **running** download is not deleted
  mid-download. Queued and paused jobs are invalidated immediately; a running job
  is cleaned when it ends. If VDT exits while that job is still running, the
  persisted revoke marker makes the next startup invalidate and delete the
  snapshot instead of falling back to an anonymous download.
- Browser/Playwright fallback does not import the Chrome cookie jar; a site that
  requires both login cookies and a JavaScript player may still fail in this MVP.
- No iframe support, webRequest/media monitoring or Native Messaging.
- No player-button auto-injection, DRM bypass or Chrome Web Store packaging.
- A page whose URL is `chrome://`, the Chrome Web Store or otherwise blocks
  scripting cannot be processed; the extension reports a friendly error.
- Live streams are detected by the backend but are not downloadable in this MVP.
- If VDT is not running, the popup cannot tell “app stopped” apart from “bridge
  disabled” because there is no local listener to query; it displays that
  combined state.
