import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const manifest = JSON.parse(readFileSync(join(root, "manifest.json"), "utf8"));
const expectedId = "bilfjdgaadcokjejhfceglclnjfdieek";

function pngSize(path) {
  const data = readFileSync(path);
  assert.equal(data.subarray(1, 4).toString("ascii"), "PNG");
  return [data.readUInt32BE(16), data.readUInt32BE(20)];
}

test("manifest is MV3 and declares the MVP permission set", () => {
  assert.equal(manifest.manifest_version, 3);
  assert.deepEqual(manifest.permissions, [
    "contextMenus",
    "storage",
    "scripting",
    "activeTab",
  ]);
  assert.deepEqual(manifest.host_permissions, ["http://127.0.0.1/*"]);
  assert.equal(manifest.background.service_worker, "background.js");
  assert.equal(manifest.background.type, "module");
  assert.equal(manifest.action.default_popup, "popup/popup.html");
  assert.equal(manifest.content_scripts, undefined);
  assert.equal(manifest.web_accessible_resources, undefined);
  assert.deepEqual(manifest.optional_permissions, ["cookies"]);
  assert.deepEqual(manifest.optional_host_permissions, ["http://*/*", "https://*/*"]);
});

test("manifest keeps cookies/host access optional and forbids broad APIs", () => {
  assert.equal(manifest.permissions.includes("cookies"), false);
  assert.equal(manifest.permissions.includes("tabs"), false);
  assert.equal(manifest.permissions.includes("webRequest"), false);
  assert.equal(manifest.permissions.includes("nativeMessaging"), false);
  assert.equal(manifest.permissions.includes("debugger"), false);
  assert.deepEqual(manifest.optional_permissions, ["cookies"]);
  assert.equal(JSON.stringify(manifest).includes("all_urls"), false);
});

test("manifest key is stable and produces the documented extension ID", () => {
  assert.equal(typeof manifest.key, "string");
  const der = Buffer.from(manifest.key, "base64");
  const hex = createHash("sha256").update(der).digest("hex").slice(0, 32);
  const id = [...hex]
    .map((digit) => String.fromCharCode(97 + Number.parseInt(digit, 16)))
    .join("");
  assert.equal(id, expectedId);
});

test("all icon sizes exist and preserve their declared dimensions", () => {
  for (const size of [16, 32, 48, 128]) {
    const path = join(root, "icons", `${size}.png`);
    assert.equal(existsSync(path), true, `${path} is missing`);
    assert.deepEqual(pngSize(path), [size, size]);
  }
});

test("content script is gesture-injected and has no privileged access", () => {
  const content = readFileSync(join(root, "content.js"), "utf8");
  assert.match(content, /attachShadow/);
  assert.match(content, /replaceChildren/);
  assert.match(content, /crypto\.randomUUID/);
  assert.match(content, /OPEN_OVERLAY/);
  assert.match(content, /CANCEL_RESOLVE/);
  assert.doesNotMatch(content, /innerHTML/);
  assert.doesNotMatch(content, /MutationObserver/);
  assert.doesNotMatch(content, /\bfetch\s*\(/);
  assert.doesNotMatch(content, /chrome\.storage/);
  assert.doesNotMatch(content, /chrome\.cookies/);
  assert.doesNotMatch(content, /document\.cookie/);
  assert.doesNotMatch(content, /X-VDT-Token/);
  assert.doesNotMatch(content, /source_url/);
  assert.doesNotMatch(content, /format_id/);
});

test("popup manages optional cookie permissions without reading cookie values", () => {
  const popup = readFileSync(join(root, "popup", "popup.js"), "utf8");
  assert.match(popup, /chrome\.permissions\.request/);
  assert.match(popup, /chrome\.permissions\.remove/);
  assert.match(popup, /cookieSites/);
  assert.match(popup, /REVOKE_CREDENTIALS/);
  assert.doesNotMatch(popup, /chrome\.cookies/);
});

test("background uses trusted storage and no service-worker polling", () => {
  const background = readFileSync(join(root, "background.js"), "utf8");
  assert.match(background, /TRUSTED_CONTEXTS/);
  assert.match(background, /setAccessLevel/);
  assert.match(background, /contextMenus/);
  assert.match(background, /chrome\.cookies\.getAll/);
  assert.match(background, /chrome\.permissions/);
  assert.match(background, /readCookiesWithGuard/);
  assert.match(background, /videodownloadtool:\/\/open/);
  assert.doesNotMatch(background, /setInterval\s*\(/);
  assert.doesNotMatch(background, /innerHTML/);
});

test("cookie guard is pure and cannot read cookies itself", () => {
  const guard = readFileSync(join(root, "cookie_guard.js"), "utf8");
  assert.match(guard, /createPermissionGenerations/);
  assert.match(guard, /createOriginQueue/);
  assert.doesNotMatch(guard, /chrome\.cookies/);
  assert.doesNotMatch(guard, /document\.cookie/);
  assert.doesNotMatch(guard, /chrome\.storage/);
});

test("private key material is not present in the extension tree", () => {
  for (const name of ["private-key.pem", "private-key.key", "key.pem"]) {
    assert.equal(existsSync(join(root, name)), false);
  }
});
