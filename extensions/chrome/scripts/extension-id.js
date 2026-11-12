import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const manifest = JSON.parse(
  readFileSync(join(here, "..", "manifest.json"), "utf8"),
);

if (typeof manifest.key !== "string" || !manifest.key) {
  throw new Error("manifest.json has no public key");
}

const der = Buffer.from(manifest.key, "base64");
const hex = createHash("sha256").update(der).digest("hex").slice(0, 32);
const extensionId = [...hex]
  .map((digit) => String.fromCharCode(97 + Number.parseInt(digit, 16)))
  .join("");

console.log(extensionId);
