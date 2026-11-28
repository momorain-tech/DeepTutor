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

function stubShared() {
  vi.resetModules();
  vi.stubEnv("NEXT_PUBLIC_BASE_PATH", "/deeptutor");
  vi.stubEnv("NEXT_PUBLIC_MOMORAIN_ENABLED", "true");
  vi.stubEnv("NEXT_PUBLIC_MOMORAIN_AUTH_MODE", "shared");
}

/** 假的主域：/api/auth/status 说已登录，/api/auth/csrf 按 csrfStatus 回答；记录其余请求 */
function fakeOrigin(opts: { csrf: () => Response; app?: (n: number) => Response }) {
  const sent: Array<{ url: string; method: string; csrf: string | null }> = [];
  const probes: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.endsWith("/api/auth/status")) {
      return new Response(JSON.stringify({ enabled: true, authenticated: true, user_id: "u_x" }));
    }
    if (url === "/api/auth/csrf") {
      probes.push(url);
      return opts.csrf();
    }
    sent.push({ url, method: (init?.method || "GET").toUpperCase(), csrf: new Headers(init?.headers).get("X-CSRF-Token") });
    return opts.app ? opts.app(sent.length) : new Response("{}");
  }));
  return { sent, probes };
}

const post = { method: "POST", body: "{}", headers: { "Content-Type": "application/json" } };

describe("shared 构建（/deeptutor）跟着中央切模式，不用重新构建", () => {
  beforeEach(stubShared);

  it("中央 server 模式：写请求带主域 /api/auth/csrf 的 token，读请求不带", async () => {
    const { sent, probes } = fakeOrigin({ csrf: () => new Response(JSON.stringify({ status: "ok", data: { token: "central-1" } })) });
    const { apiFetch } = await import("@/shared/api/client");
    await apiFetch("/api/sessions");
    await apiFetch("/api/sessions", post);
    await apiFetch("/api/sessions", post);
    expect(sent[0]).toMatchObject({ method: "GET", csrf: null });
    expect(sent[1]).toMatchObject({ method: "POST", csrf: "central-1" });
    expect(sent[2]).toMatchObject({ method: "POST", csrf: "central-1" });
    expect(probes.length).toBe(1); // token 缓存在内存里
  });

  it("中央 legacy（404）：不带 token；60 秒后重新确认，页面开着时中央切到 server 也能跟上", async () => {
    let mode: "legacy" | "server" = "legacy";
    const { sent, probes } = fakeOrigin({
      csrf: () => mode === "legacy" ? new Response("404 page not found", { status: 404 })
        : new Response(JSON.stringify({ status: "ok", data: { token: "central-2" } })),
    });
    const now = vi.spyOn(Date, "now").mockReturnValue(1_000_000);
    const { apiFetch } = await import("@/shared/api/client");
    await apiFetch("/api/sessions", post);
    expect(sent[0].csrf).toBeNull();
    mode = "server";
    await apiFetch("/api/sessions", post);
    expect(sent[1].csrf).toBeNull(); // 60 秒内信 legacy 的结论
    now.mockReturnValue(1_000_000 + 61_000);
    await apiFetch("/api/sessions", post);
    expect(sent[2].csrf).toBe("central-2");
    expect(probes.length).toBe(2);
    now.mockRestore();
  });

  it("403 csrf_invalid：重新取 token 重发一次，只重发一次", async () => {
    let n = 0;
    const { sent } = fakeOrigin({
      csrf: () => new Response(JSON.stringify({ status: "ok", data: { token: `t${++n}` } })),
      app: () => new Response(JSON.stringify({ detail: "x", code: "csrf_invalid" }), { status: 403 }),
    });
    const { apiFetch } = await import("@/shared/api/client");
    const res = await apiFetch("/api/sessions", post);
    expect(res.status).toBe(403);
    expect(sent.map((s) => s.csrf)).toEqual(["t1", "t2"]);
  });

  it("流式请求体读过就没了：不重发", async () => {
    const { sent } = fakeOrigin({
      csrf: () => new Response(JSON.stringify({ status: "ok", data: { token: "t" } })),
      app: () => new Response(JSON.stringify({ detail: "x", code: "csrf_invalid" }), { status: 403 }),
    });
    const { apiFetch } = await import("@/shared/api/client");
    await apiFetch("/api/upload", { method: "POST", body: new ReadableStream(), duplex: "half" } as RequestInit);
    expect(sent.length).toBe(1);
  });

  it("认证服务故障：不发写请求，返回 503 auth_unavailable（不当成 legacy 放行）", async () => {
    const { sent } = fakeOrigin({ csrf: () => new Response("bad gateway", { status: 502 }) });
    const { apiFetch } = await import("@/shared/api/client");
    const res = await apiFetch("/api/sessions", post);
    expect(res.status).toBe(503);
    expect((await res.json()).code).toBe("auth_unavailable");
    expect(sent.length).toBe(0);
  });

  it("登录仍去主域", async () => {
    const { loginHref } = await import("@/shared/auth/return-url");
    expect(new URL(loginHref("/deeptutor/chat")).origin).toBe("https://momorain.com");
  });
});
