import { NextRequest, NextResponse } from "next/server";
import { BASE_PATH } from "./lib/base-path";
import { HOST_MODE, centralLoginHref } from "./lib/momorain-host";
import { parseAuthEnabled } from "./lib/api";
import { resolveBackendApiBase } from "./lib/backend-runtime-config";
import { prepareBackendForwardHeaders } from "./lib/backend-forward";
import {
  CODEX_CALLBACK_API_PATH,
  COOKIE_NAME,
  LOGIN_PATH,
  classifyToken,
  isAuthExempt,
  isBackendPath,
  isCodexCallbackPath,
  isRetiredPagePath,
  isWebSocketPath,
} from "./lib/proxy-policy";

// Backend base URL for `/api/*` and `/ws/*` rewrites. The container entrypoint
// exports `DEEPTUTOR_API_BASE_URL` from `data/user/settings/system.json`
// (preferring `next_public_api_base`, then `next_public_api_base_external`,
// then `http://127.0.0.1:${BACKEND_PORT}`). This last-resort default applies
// only when nothing exported the variable at all.
//
// The loopback is spelled as the IPv4 literal, not `localhost`: on a dual-stack
// host that name resolves to ::1 first, while uvicorn binds 0.0.0.0 (IPv4
// only), so every rewrite would fail to connect.
const API_BASE_URL = resolveBackendApiBase();

const MOMORAIN_ENABLED = process.env.NEXT_PUBLIC_MOMORAIN_ENABLED === "true";

const AUTH_ENABLED = parseAuthEnabled(
  process.env.DEEPTUTOR_AUTH_ENABLED ?? process.env.NEXT_PUBLIC_AUTH_ENABLED,
);

// Redirect to the login page, preserving the intended destination in `next`.
// A present-but-invalid cookie is cleared so the browser stops resending it;
// when no cookie was sent there is nothing to clear.
function redirectToLogin(
  req: NextRequest,
  { clearCookie }: { clearCookie: boolean },
): NextResponse {
  const loginUrl = req.nextUrl.clone();
  loginUrl.pathname = LOGIN_PATH;
  loginUrl.search = "";
  loginUrl.searchParams.set(
    "next",
    `${req.nextUrl.pathname}${req.nextUrl.search}`,
  );
  const response = NextResponse.redirect(loginUrl);
  if (clearCookie) response.cookies.delete(COOKIE_NAME);
  return response;
}

export function proxy(req: NextRequest): NextResponse {
  const { pathname, search } = req.nextUrl;

  if (isCodexCallbackPath(pathname)) {
    return NextResponse.rewrite(
      new URL(CODEX_CALLBACK_API_PATH + search, API_BASE_URL),
    );
  }

  if (isRetiredPagePath(pathname)) {
    return new NextResponse(null, { status: 404 });
  }

  if (MOMORAIN_ENABLED) {
    if (pathname === "/profile" || pathname.startsWith("/profile/")) {
      return NextResponse.redirect("https://momorain.com/account");
    }
    if (/^\/(admin|partners|subagents|plugins|modules)(\/|$)/.test(pathname) ||
        /^\/settings\/(cli|mcp|subagents|partners|providers|models|auth|plugins|modules)(\/|$)/.test(pathname)) {
      return new NextResponse(null, { status: 404 });
    }
    if (pathname === "/login" || pathname === "/register") {
      // 上游的本地登录页在统一账号模式下不用：shared 去主域登录页，host 先到本站后端换授权码。
      // next 只接受本应用路径，其余一律回聊天页（防开放跳转）
      const raw = req.nextUrl.searchParams.get("next") || "";
      const inner = raw.startsWith(BASE_PATH + "/") && !raw.startsWith("//")
        ? raw.slice(BASE_PATH.length)
        : raw.startsWith("/") && !raw.startsWith("//") && !BASE_PATH ? raw : "/chat";
      const href = centralLoginHref(inner);
      if (HOST_MODE) {
        // 独立主机：直接转给本站后端的 /api/momorain/login，由它写 state Cookie 并 302 到主域授权页。
        // 不在这里自己 redirect：Next 中间件要求 Location 是绝对地址，而容器里 Next 看到的是 http，
        // 拼出来会把用户降成 http（相对地址则直接抛 Invalid URL，实测 500）
        return NextResponse.rewrite(new URL(href, API_BASE_URL));
      }
      return NextResponse.redirect(href);
    }
    // 身份由 FastAPI 查询统一账号；页面可以先展示，付费动作必须经过后端门禁。
    if (!isBackendPath(pathname)) return NextResponse.next();
  }

  // 1. Bridge the origin gap: forward backend-relative paths to the API server.
  //    This keeps the URL knowledge in one place (the entrypoint + system.json)
  //    rather than baked into the frontend bundle.
  if (isBackendPath(pathname)) {
    return NextResponse.rewrite(new URL(pathname + search, API_BASE_URL), {
      request: {
        headers: prepareBackendForwardHeaders(req.headers, {
          allowWebSocketUpgrade:
            req.method === "GET" && isWebSocketPath(pathname),
        }),
      },
    });
  }

  // 2. Auth gate — multi-user mode only. Disabled by default, and never blocks
  //    auth pages, Next.js internals, or public static assets (see
  //    isAuthExempt: that exemption is what keeps the logo/banner images
  //    loading once login is enabled — issue #599).
  if (!AUTH_ENABLED || isAuthExempt(pathname)) {
    return NextResponse.next();
  }

  const token = req.cookies.get(COOKIE_NAME)?.value;
  if (classifyToken(token, Date.now()) !== "valid") {
    return redirectToLogin(req, { clearCookie: Boolean(token) });
  }

  return NextResponse.next();
}

export const config = {
  // Run on every request except Next.js internals and the favicon. The /api/*
  // and /ws/* paths are explicitly handled above (rewritten to the backend);
  // Knowledge-base creation and upload requests that carry multipart bodies
  // are handled by dedicated App Router endpoints that stream directly to
  // FastAPI. The browser's list call uses /api/knowledge-bases/list so it can
  // pass through the normal backend rewrite below. Excluding multipart routes
  // here is crucial:
  // merely entering Proxy makes Next clone and cap the multipart body.
  // the browser's /_next/image optimizer requests are excluded here, while the
  // optimizer's loopback fetch for the source image (e.g. /logo.png) is let
  // through the auth gate by isAuthExempt.
  matcher: [
    "/((?!_next/static|_next/image|favicon.ico|api/knowledge-bases(?:$|/[^/]+/upload(?:/|$))).*)",
  ],
};
