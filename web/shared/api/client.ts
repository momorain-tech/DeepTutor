import { withBasePath } from "@/lib/base-path";
import { ApiError, type AppError, type AppErrorScope } from "./errors";
import { browserReturnPath, loginHref } from "../auth/return-url";
import { scopedUrl } from "@/lib/workspace-scope";
import {
  MOMORAIN_ENABLED,
  apiPathOf,
  currentPrincipal,
  guestRefusal,
  isGuestReadable,
  noteSessionExpired,
  requestLogin,
  resolvePrincipal,
} from "@/lib/momorain-guest";
import { AuthUnavailableError, HOST_MODE, csrfHeaders, resetCsrf } from "@/lib/momorain-host";

export interface RequestOptions extends RequestInit {
  scope?: AppErrorScope;
  skipAuthRedirect?: boolean;
}

let runtimeAuthEnabled = false;

export function apiUrl(path: string): string {
  return withBasePath(scopedUrl(path));
}

export function wsUrl(path: string): string {
  return withBasePath(scopedUrl(path));
}

export function parseAuthEnabled(raw: string | undefined): boolean {
  return /^(1|true|yes|on)$/i.test((raw ?? "").trim());
}

export function setRuntimeAuthEnabled(enabled: boolean): void {
  runtimeAuthEnabled = enabled;
}

export async function apiFetch(
  input: RequestInfo | URL,
  init?: RequestInit & { skipAuthRedirect?: boolean },
): Promise<Response> {
  const { skipAuthRedirect, ...fetchInit } = init ?? {};
  const scopedInput = typeof input === "string" ? withBasePath(scopedUrl(input))
    : input instanceof URL ? new URL(scopedUrl(input.toString()))
    : new Request(scopedUrl(input.url), input);
  if (MOMORAIN_ENABLED && typeof window !== "undefined") {
    return momorainFetch(scopedInput, fetchInit);
  }
  const response = await fetch(scopedInput, { credentials: "include", ...fetchInit });

  if (
    response.status === 401 &&
    runtimeAuthEnabled &&
    !skipAuthRedirect &&
    typeof window !== "undefined"
  ) {
    window.location.href = loginHref(browserReturnPath(window.location));
    return new Promise(() => {});
  }

  return response;
}

/**
 * momorain 模式下的请求出口（规则见 lib/momorain-guest.ts 顶部）。
 * 和上游最大的不同：401 不再把整页跳去登录页——访客要能先看页面，
 * 登录过期也只弹框提示，用户手上没保存的内容不会被一跳了之。
 */
async function momorainFetch(input: RequestInfo | URL, init: RequestInit): Promise<Response> {
  const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
  const method = (init.method ?? (input instanceof Request ? input.method : "GET")).toUpperCase();
  if (!isGuestReadable(apiPathOf(url), method)) {
    const who = await resolvePrincipal();
    if (who === "guest") {
      // 访客：不发请求。读操作安静地当作「没数据」；写操作才弹登录说明。
      if (method !== "GET" && method !== "HEAD") requestLogin({ kind: "action" });
      return guestRefusal();
    }
  }
  let response = await sendWithCsrf(input, init, method);
  // CSRF 过期（例如中央刚从 legacy 切到 server、或会话轮换）：重新取一次再发一次。
  // 只在能确定"服务端没执行"时重发：403 csrf_invalid 是在进路由之前返回的；
  // 请求体还要能再读一次（流式 body 读过就没了，不重发）。
  if (response.status === 403 && method !== "GET" && method !== "HEAD" && replayable(input, init)) {
    const code = await response.clone().json().then((b) => b?.code, () => undefined);
    if (code === "csrf_invalid") {
      resetCsrf();
      if (HOST_MODE) await resolvePrincipal(true); // host 的 token 随登录状态下发
      response = await sendWithCsrf(input, init, method);
    }
  }
  if (response.status === 401 && currentPrincipal() === "user") noteSessionExpired();
  return response;
}

async function sendWithCsrf(input: RequestInfo | URL, init: RequestInit, method: string): Promise<Response> {
  let csrf: Record<string, string>;
  try {
    csrf = await csrfHeaders(method);
  } catch (error) {
    if (!(error instanceof AuthUnavailableError)) throw error;
    // 认证服务不可用：不发这个写请求（绝不在不带 CSRF 的情况下"先试试"）
    return new Response(JSON.stringify({ detail: error.message, code: "auth_unavailable" }), {
      status: 503,
      headers: { "Content-Type": "application/json" },
    });
  }
  let finalInit = init;
  if (Object.keys(csrf).length) {
    const headers = new Headers(init.headers ?? (input instanceof Request ? input.headers : undefined));
    for (const [key, value] of Object.entries(csrf)) headers.set(key, value);
    finalInit = { ...init, headers };
  }
  return fetch(input, { credentials: "include", ...finalInit });
}

function replayable(input: RequestInfo | URL, init: RequestInit): boolean {
  if (init.body === undefined || init.body === null) return !(input instanceof Request && input.body);
  return !(typeof ReadableStream !== "undefined" && init.body instanceof ReadableStream);
}

function correlationId(response: Response): string | undefined {
  return (
    response.headers.get("x-correlation-id") ??
    response.headers.get("x-request-id") ??
    undefined
  );
}

function messageFromBody(body: unknown, fallback: string): string {
  if (!body || typeof body !== "object") return fallback;
  const value = body as Record<string, unknown>;
  if (typeof value.message === "string" && value.message.trim())
    return value.message;
  if (typeof value.detail === "string" && value.detail.trim())
    return value.detail;
  if (value.detail && typeof value.detail === "object") {
    const detail = value.detail as Record<string, unknown>;
    if (typeof detail.message === "string" && detail.message.trim())
      return detail.message;
  }
  return fallback;
}

function normalizedHttpError(
  response: Response,
  body: unknown,
  scope: AppErrorScope,
): AppError {
  const value =
    body && typeof body === "object" ? (body as Record<string, unknown>) : {};
  const detail =
    value.detail && typeof value.detail === "object"
      ? (value.detail as Record<string, unknown>)
      : {};
  let retryable: boolean;
  if (typeof value.retryable === "boolean") {
    retryable = value.retryable;
  } else if (typeof detail.retryable === "boolean") {
    retryable = detail.retryable;
  } else {
    retryable =
      response.status === 408 ||
      response.status === 429 ||
      response.status >= 500;
  }
  return {
    code:
      (typeof value.error_code === "string" && value.error_code) ||
      (typeof detail.error_code === "string" && detail.error_code) ||
      `http_${response.status}`,
    message: messageFromBody(body, response.statusText || "Request failed"),
    retryable,
    scope,
    correlationId:
      (typeof value.correlation_id === "string" && value.correlation_id) ||
      correlationId(response),
    status: response.status,
  };
}

async function responseBody(response: Response): Promise<unknown> {
  const text = await response.text();
  if (!text.trim()) return undefined;
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return text;
  }
}

async function performRequest(
  input: RequestInfo | URL,
  options: RequestOptions = {},
): Promise<{ response: Response; body: unknown }> {
  const { scope = "network", ...init } = options;
  try {
    const response = await apiFetch(input, init);
    const body = await responseBody(response);
    if (!response.ok)
      throw new ApiError(normalizedHttpError(response, body, scope));
    return { response, body };
  } catch (error) {
    if (error instanceof ApiError) throw error;
    const aborted =
      error instanceof DOMException && error.name === "AbortError";
    throw new ApiError(
      {
        code: aborted ? "request_aborted" : "network_error",
        message: aborted
          ? "Request was cancelled"
          : "Unable to reach the server",
        retryable: !aborted,
        scope,
      },
      { cause: error },
    );
  }
}

export async function requestJson<T>(
  input: RequestInfo | URL,
  options: RequestOptions = {},
): Promise<T> {
  const { response, body } = await performRequest(input, options);
  if (body === undefined || typeof body === "string") {
    throw new ApiError({
      code: "invalid_response",
      message: "The server returned an invalid JSON response",
      retryable: true,
      scope: options.scope ?? "network",
      correlationId: correlationId(response),
      status: response.status,
    });
  }
  return body as T;
}

export async function requestVoid(
  input: RequestInfo | URL,
  options: RequestOptions = {},
): Promise<void> {
  await performRequest(input, options);
}

export async function requestBlob(
  input: RequestInfo | URL,
  options: RequestOptions = {},
): Promise<Blob> {
  const { scope = "network", ...init } = options;
  try {
    const response = await apiFetch(input, init);
    if (!response.ok) {
      const body = await responseBody(response);
      throw new ApiError(normalizedHttpError(response, body, scope));
    }
    return await response.blob();
  } catch (error) {
    if (error instanceof ApiError) throw error;
    const aborted =
      error instanceof DOMException && error.name === "AbortError";
    throw new ApiError(
      {
        code: aborted ? "request_aborted" : "network_error",
        message: aborted
          ? "Request was cancelled"
          : "Unable to reach the server",
        retryable: !aborted,
        scope,
      },
      { cause: error },
    );
  }
}

/**
 * Parse a response, throwing FastAPI's ``detail`` as the message on failure.
 *
 * The status line alone ("500 Internal Server Error") tells a reader nothing;
 * the backend's own detail is what names the actual problem. Callers wanting
 * structured refusals (an error code, a log tail) parse the body themselves.
 */
export async function asJsonOrThrow(response: Response): Promise<any> {
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    try {
      const body = await response.json();
      if (body?.detail) detail = String(body.detail);
    } catch {
      /* the body was not JSON; the status line is all we have */
    }
    throw new Error(detail);
  }
  return response.json();
}
