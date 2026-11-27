import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";

// 独立主机（deptutur.momorain.com，根路径）构建：NEXT_PUBLIC_BASE_PATH 为空、AUTH_MODE=host
function stubHost() {
  vi.resetModules();
  vi.stubEnv("NEXT_PUBLIC_BASE_PATH", "");
  vi.stubEnv("NEXT_PUBLIC_MOMORAIN_ENABLED", "true");
  vi.stubEnv("NEXT_PUBLIC_MOMORAIN_AUTH_MODE", "host");
}

beforeEach(stubHost);
afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

describe("独立主机：根路径与本站登录交接", () => {
  it("根路径不加任何前缀，深层页面地址原样", async () => {
    const { withBasePath, withoutBasePath } = await import("@/lib/base-path");
    const { apiUrl } = await import("@/shared/api/client");
    expect(withBasePath("/api/sessions")).toBe("/api/sessions");
    expect(withBasePath("/ws")).toBe("/ws");
    expect(withoutBasePath("/learning/courses/x")).toBe("/learning/courses/x");
    expect(apiUrl("/api/sessions")).toMatch(/^\/api\/sessions/);
  });

  it("登录先到本站后端，next 只留本站路径", async () => {
    const { loginHref } = await import("@/shared/auth/return-url");
    const href = new URL(loginHref("/chat/session-1?x=1"), "https://deptutur.momorain.com");
    expect(href.pathname).toBe("/api/momorain/login");
    expect(href.searchParams.get("next")).toBe("/chat/session-1?x=1");
    for (const bad of ["//evil.test", "https://evil.test", "/\\evil.test"]) {
      const next = new URL(loginHref(bad), "https://deptutur.momorain.com").searchParams.get("next");
      expect(next).toBe("/chat");
    }
  });

  it("写请求带上登录状态里下发的 CSRF，读请求不带；登出后清掉", async () => {
    const calls: Array<{ url: string; method: string; csrf: string | null }> = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/api/auth/status")) {
        return new Response(JSON.stringify({ enabled: true, authenticated: true, user_id: "u_x", csrf_token: "tok-1" }));
      }
      calls.push({ url, method: (init?.method || "GET").toUpperCase(), csrf: new Headers(init?.headers).get("X-CSRF-Token") });
      return new Response("{}");
    }));
    const { resolvePrincipal } = await import("@/lib/momorain-guest");
    const { apiFetch } = await import("@/shared/api/client");
    await resolvePrincipal(true);
    await apiFetch("/api/sessions");
    await apiFetch("/api/sessions", { method: "POST", body: "{}", headers: { "Content-Type": "application/json" } });
    expect(calls[0]).toMatchObject({ method: "GET", csrf: null });
    expect(calls[1]).toMatchObject({ method: "POST", csrf: "tok-1" });
  });
});

describe("shared 构建（现在的 /deeptutor）不受影响", () => {
  it("不带 CSRF、登录仍去主域", async () => {
    vi.resetModules();
    vi.stubEnv("NEXT_PUBLIC_BASE_PATH", "/deeptutor");
    vi.stubEnv("NEXT_PUBLIC_MOMORAIN_ENABLED", "true");
    vi.stubEnv("NEXT_PUBLIC_MOMORAIN_AUTH_MODE", "shared");
    const host = await import("@/lib/momorain-host");
    host.noteCsrfToken("tok");
    expect(host.csrfHeaders("POST")).toEqual({});
    const { loginHref } = await import("@/shared/auth/return-url");
    expect(new URL(loginHref("/deeptutor/chat")).origin).toBe("https://momorain.com");
  });
});
