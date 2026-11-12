import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const content = readFileSync(join(root, "content.js"), "utf8");

test("content has a single overlay and no DOM-wide observer", () => {
  assert.match(content, /HOST_ID = "vdt-overlay-host"/);
  assert.match(content, /__vdtOverlayInstalled/);
  assert.doesNotMatch(content, /new MutationObserver/);
  assert.doesNotMatch(content, /all_frames/);
});

test("content closes without cancelling and cancels only explicitly", () => {
  assert.match(content, /function closeOverlay/);
  assert.match(content, /function cancelResolve/);
  assert.match(content, /CANCEL_RESOLVE/);
  assert.match(content, /videodownloadtool:\/\/open/);
  const closeBlock = content.slice(
    content.indexOf("function closeOverlay"),
    content.indexOf("function onKeyDown"),
  );
  assert.doesNotMatch(closeBlock, /CANCEL_RESOLVE/);
});

test("content renders only the public format fields", () => {
  assert.match(content, /format\.choice_id/);
  assert.match(content, /format\.label/);
  assert.match(content, /format\.container/);
  assert.match(content, /format\.size/);
  assert.doesNotMatch(content, /format_id/);
  assert.doesNotMatch(content, /source_url/);
});

test("content never receives or sends a token", () => {
  assert.doesNotMatch(content, /X-VDT-Token/);
  assert.doesNotMatch(content, /chrome\.storage/);
});

test("blob and data URLs are rejected by URL validation", () => {
  assert.match(content, /parsed\.protocol === "http:"/);
  assert.match(content, /parsed\.protocol === "https:"/);
  assert.doesNotMatch(content, /blob:/);
});
