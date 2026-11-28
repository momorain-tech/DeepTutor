/**
 * 登录模式的前端部分。后端原理见 deeptutor/momorain/host.py。
 *
 * 构建时由 NEXT_PUBLIC_MOMORAIN_AUTH_MODE 决定两种构建：
 *   shared（默认）  挂在 momorain.com/deeptutor 下，直接用主域的登录接口和 Cookie
 *   host            独立主机：登录、身份、退出都走本站后端的 /api/momorain/*
 *
 * 写请求都要带 X-CSRF-Token（客户子域对主域、对本主机都是"同站"，只靠 Cookie 拦不住）。
 * token 从哪来：
 *   host   → 本站 /api/auth/status 下发（lib/momorain-guest.ts 的 notePrincipalFromStatus 交给 noteCsrfToken）
 *   shared → 问主域 GET /api/auth/csrf。**不用重新构建**就能跟着中央切模式（后端是 shared 还是 central 由运行时环境变量决定）：
 *            404 = 中央还是 legacy 模式（这个接口只在 server 模式注册）→ 不带 token；
 *                  这个结论只信 60 秒，过期再问——页面开着的时候中央切到 server，下一次写请求就能跟上
 *            200 = server 模式，返回 token
 *            401 = 没登录 → 不带（后端会回 401，走原来的"请登录"流程）
 *            其他 / 网络错误 → AuthUnavailableError，**不发写请求**，绝不当成 legacy 降级放行
 *
 * token 只放在这个模块的内存变量里：不写 localStorage、不放 URL。
 * 后端回 403 code=csrf_invalid 时，shared/api/client.ts 调 resetCsrf() 重新取一次再重发一次——
 * 那个 403 是在路由执行之前就返回的，所以重发不会让写操作执行两次。
 */
import { BASE_PATH } from "./base-path";

export const HOST_MODE = process.env.NEXT_PUBLIC_MOMORAIN_AUTH_MODE === "host";

/** 全站账号中心：昵称、手机号、退出全部设备都在主站上，两种模式一样 */
export const ACCOUNT_URL = "https://momorain.com/account";

/** 当前用户身份接口：shared 模式问主域的 user-login，host 模式问本站后端（同样的返回形状） */
export const SESSION_PATH = HOST_MODE ? "/api/momorain/session" : "/api/auth/session";

let csrf: string | null = null;
/** shared 构建问主域的结果：token=null 表示确认是 legacy；at 是问的时间 */
let central: { token: string | null; at: number } | null = null;
const LEGACY_RECHECK_MS = 60_000;
/** 登录接口在站点根，**不能**用 withBasePath 包 */
const CENTRAL_CSRF_URL = "/api/auth/csrf";

export class AuthUnavailableError extends Error {
  constructor() {
    super("登录服务暂时不可用，请稍后再试");
  }
}

export function noteCsrfToken(token: unknown): void {
  if (HOST_MODE) csrf = typeof token === "string" && token ? token : null;
}

/** 忘掉手上的 token（以及"确认是 legacy"的结论），下一次写请求重新取 */
export function resetCsrf(): void {
  csrf = null;
  central = null;
}

async function centralToken(): Promise<string | null> {
  const fresh = central && (central.token !== null || Date.now() - central.at < LEGACY_RECHECK_MS);
  if (fresh) return central!.token;
  let response: Response;
  try {
    response = await fetch(CENTRAL_CSRF_URL, { credentials: "same-origin", cache: "no-store", redirect: "error" });
  } catch {
    throw new AuthUnavailableError();
  }
  if (response.status === 404) {
    central = { token: null, at: Date.now() };
    return null;
  }
  if (response.status === 401) return null;
  const body = await response.json().catch(() => null);
  const token = body?.data?.token;
  if (!response.ok || typeof token !== "string" || !token) throw new AuthUnavailableError();
  central = { token, at: Date.now() };
  return token;
}

/** 给写请求合并进 headers 的 CSRF 头；读请求返回 {}。认证服务出问题时抛 AuthUnavailableError */
export async function csrfHeaders(method: string): Promise<Record<string, string>> {
  if (["GET", "HEAD", "OPTIONS"].includes(method.toUpperCase())) return {};
  const token = HOST_MODE ? csrf : await centralToken();
  return token ? { "X-CSRF-Token": token } : {};
}

/**
 * 去登录的地址。path 是登录完要回到的**应用内**路径（不含 basePath）。
 *   host   → 本站 /api/momorain/login?next=…（后端再跳到主域授权页）
 *   shared → 主域登录页，next 要带上 /deeptutor 前缀
 */
export function centralLoginHref(path: string): string {
  const inner = path.startsWith("/") && !path.startsWith("//") ? path : "/chat";
  if (HOST_MODE) {
    return `${BASE_PATH}/api/momorain/login?${new URLSearchParams({ next: BASE_PATH + inner }).toString()}`;
  }
  return `https://momorain.com/login?${new URLSearchParams({ next: BASE_PATH + inner }).toString()}`;
}

/** host 模式退出本站（只退 DeepTutor，主站账号不受影响）。服务端撤销成功才算退出 */
export async function hostLogout(): Promise<boolean> {
  const response = await fetch(`${BASE_PATH}/api/momorain/logout`, {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json", ...(await csrfHeaders("POST")) },
    body: "{}",
  });
  if (response.ok) csrf = null;
  return response.ok;
}
