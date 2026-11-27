/**
 * 独立主机模式（deptutur.momorain.com）的前端部分。后端原理见 deeptutor/momorain/host.py。
 *
 * 构建时由 NEXT_PUBLIC_MOMORAIN_AUTH_MODE 决定：
 *   shared（默认）  挂在 momorain.com/deeptutor 下，直接用主域的登录接口和 Cookie（原行为）
 *   host            独立主机：登录、身份、退出都走本站后端的 /api/momorain/*，
 *                   写请求要带 X-CSRF-Token（客户子域对本主机是"同站"，只靠 Cookie 拦不住）
 *
 * CSRF token 只放在这个模块的内存变量里：不写 localStorage、不放 URL。
 * 它来自 /api/auth/status（lib/auth.ts 和 lib/momorain-guest.ts 都会读它，统一在
 * notePrincipalFromStatus 里交给 noteCsrfToken），页面刷新后重新取。
 */
import { BASE_PATH } from "./base-path";

export const HOST_MODE = process.env.NEXT_PUBLIC_MOMORAIN_AUTH_MODE === "host";

/** 全站账号中心：昵称、手机号、退出全部设备都在主站上，两种模式一样 */
export const ACCOUNT_URL = "https://momorain.com/account";

/** 当前用户身份接口：shared 模式问主域的 user-login，host 模式问本站后端（同样的返回形状） */
export const SESSION_PATH = HOST_MODE ? "/api/momorain/session" : "/api/auth/session";

let csrf: string | null = null;

export function noteCsrfToken(token: unknown): void {
  if (HOST_MODE) csrf = typeof token === "string" && token ? token : null;
}

/** 给写请求合并进 headers 的 CSRF 头；shared 模式或读请求返回 {} */
export function csrfHeaders(method: string): Record<string, string> {
  if (!HOST_MODE || !csrf) return {};
  return ["GET", "HEAD", "OPTIONS"].includes(method.toUpperCase()) ? {} : { "X-CSRF-Token": csrf };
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
    headers: { "Content-Type": "application/json", ...csrfHeaders("POST") },
    body: "{}",
  });
  if (response.ok) csrf = null;
  return response.ok;
}
