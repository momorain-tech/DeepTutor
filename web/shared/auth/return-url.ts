import { BASE_PATH, withoutBasePath } from "@/lib/base-path";
import { centralLoginHref } from "@/lib/momorain-host";
const RETURN_URL_BASE = "https://deeptutor.invalid";

export interface BrowserLocationParts {
  pathname: string;
  search?: string;
  hash?: string;
}

/** Return a same-origin application path or the supplied safe fallback. */
export function normalizeInternalReturnPath(
  raw: string | null | undefined,
  fallback = "/",
): string {
  const candidate = String(raw ?? "").trim();
  if (
    !candidate.startsWith("/") ||
    candidate.startsWith("//") ||
    candidate.includes("\\") ||
    /[\u0000-\u001f\u007f]/.test(candidate)
  ) {
    return fallback;
  }

  try {
    const parsed = new URL(candidate, RETURN_URL_BASE);
    if (parsed.origin !== RETURN_URL_BASE) return fallback;
    const decodedPath = decodeURIComponent(parsed.pathname);
    if (
      decodedPath.startsWith("//") ||
      decodedPath.includes("\\") ||
      /[\u0000-\u001f\u007f]/.test(decodedPath)
    ) {
      return fallback;
    }
    return `${parsed.pathname}${parsed.search}${parsed.hash}`;
  } catch {
    return fallback;
  }
}

export function browserReturnPath(location: BrowserLocationParts): string {
  return normalizeInternalReturnPath(
    `${location.pathname}${location.search ?? ""}${location.hash ?? ""}`,
  );
}

export function loginHref(returnPath: string): string {
  const query = new URLSearchParams({
    next: normalizeInternalReturnPath(returnPath),
  });
  if (process.env.NEXT_PUBLIC_MOMORAIN_ENABLED === "true") {
    // 统一登录：shared 模式去主域登录页、host 模式先到本站后端换授权码（lib/momorain-host.ts）。
    // returnPath 可能带着浏览器里的 basePath，先去掉，由 centralLoginHref 统一补
    return centralLoginHref(withoutBasePath(normalizeInternalReturnPath(returnPath, BASE_PATH + "/chat")));
  }
  return `/login?${query.toString()}`;
}

/**
 * Server redirects cannot read a fragment. Browsers retain it on the login
 * URL, so carry that fragment into a validated destination that lacks one.
 */
export function inheritLoginHash(returnPath: string, loginHash: string): string {
  const safe = normalizeInternalReturnPath(returnPath);
  if (!loginHash || safe.includes("#")) return safe;
  const hash = loginHash.startsWith("#") ? loginHash : `#${loginHash}`;
  return normalizeInternalReturnPath(`${safe}${hash}`);
}
