export class CookieGuardError extends Error {
  constructor(code, message) {
    super(message || code);
    this.name = "CookieGuardError";
    this.code = code || "cookie_permission_revoked";
  }
}

export function siteOrigin(value) {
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

export function createPermissionGenerations() {
  const generations = new Map();
  return {
    get(origin) {
      return generations.get(origin) || 0;
    },
    bump(origin) {
      const next = (generations.get(origin) || 0) + 1;
      generations.set(origin, next);
      return next;
    },
  };
}

export function createOriginQueue() {
  const tails = new Map();
  return {
    run(origin, task) {
      const key = origin || "-";
      const previous = tails.get(key) || Promise.resolve();
      const current = previous.catch(() => {}).then(task);
      const settled = current.catch(() => {});
      tails.set(key, settled);
      settled.finally(() => {
        if (tails.get(key) === settled) {
          tails.delete(key);
        }
      });
      return current;
    },
  };
}

export async function readCookiesWithGuard({
  origin,
  pageUrl,
  generation,
  currentGeneration,
  hasPermission,
  isEnabled,
  readCookies,
  stillAllowed,
}) {
  if (!origin || siteOrigin(pageUrl) !== origin) {
    throw new CookieGuardError(
      "cookie_permission_required",
      "Cookie access is only available for HTTP/HTTPS websites.",
    );
  }
  if (currentGeneration(origin) !== generation) {
    throw new CookieGuardError(
      "cookie_permission_revoked",
      "Cookie permission changed before extraction.",
    );
  }
  if (!(await hasPermission(origin)) || !(await isEnabled(origin))) {
    throw new CookieGuardError(
      "cookie_permission_required",
      "Cookie permission for this website is not granted.",
    );
  }

  const cookies = await readCookies(pageUrl);

  if (
    currentGeneration(origin) !== generation ||
    !(await hasPermission(origin)) ||
    !(await isEnabled(origin)) ||
    (stillAllowed && !(await stillAllowed(pageUrl)))
  ) {
    throw new CookieGuardError(
      "cookie_permission_revoked",
      "Cookie permission was revoked during extraction.",
    );
  }
  return cookies;
}
