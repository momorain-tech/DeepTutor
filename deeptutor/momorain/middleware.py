"""ASGI 门禁同时覆盖 HTTP、上传和 WebSocket，身份在执行任务前安装并最终清理。

访问规则（「先浏览，保存或调用模型时再登录」）：
- 未登录：只能读 guest.py 白名单里的公共只读接口（登录状态、模块/能力说明、界面默认值），
  其余一律 401——包括所有私人数据读取、服务器写入、上传、WebSocket 和模型调用。
- 已登录：按用户安装身份后进入原路由；路由层的 require_auth 和回合入口的 provision
  还各自再查一次身份，这里放错了也不会直接漏到管理员目录或付费调用。

三种部署形态（MOMORAIN_AUTH_MODE，见 host.py）：
- shared（默认，现在的 momorain.com/deeptutor）：读中央 `session` Cookie，行为不变。
- central（momorain.com/deeptutor，中央已切 SESSION_MODE=server）：读 `__Host-momorain_session`，
  每个请求交给 user-login 内网 /internal/auth/check；写请求必须带精确 Origin + 中央 CSRF
  （页面从主域 /api/auth/csrf 取），WebSocket 必须带精确 Origin，并像 host 模式一样逐条指令重新核对。
- host（deptutur.momorain.com）：读本主机的 `__Host-deeptutor_session`，每个请求都去 user-login
  内网核对；写请求必须带精确 Origin + CSRF，WebSocket 必须带精确 Origin，
  已建立的 WebSocket 每收到一条新指令都重新核对一次身份——退出或封禁后，
  连着的页面也发不出新的模型调用。
"""

from __future__ import annotations

import asyncio
from http.cookies import SimpleCookie
import json
import os

from fastapi import HTTPException
from starlette.responses import JSONResponse

from . import host
from .access import authenticate, identity

# host 模式下由本中间件自己作答的登录交接接口（不进原路由）
HOST_ROUTES = {"/api/momorain/login", "/api/momorain/callback", "/api/momorain/logout"}

# 服务端也关门；只藏按钮不能禁用本机代码执行或 OAuth 登录。
DISABLED = (
    "/api/partners",
    "/api/partner-groups",
    "/api/subagents",
    "/api/mcp",
    "/api/space/cli",
    "/api/space/mcp",
    "/api/plugins",
    "/api/system/update",
    "/api/auth/device-login",
    "/api/auth/device",
    "/api/auth/session-handoff",
    "/api/auth/openai-codex",
    "/api/settings/providers",
    "/api/space/cli-apps",
    "/api/auth/github-copilot",
    "/api/auth/codebuddy",
    "/api/auth/users",
    "/api/multi-user/users",
    "/api/auth/register",
    "/api/auth/login",
    "/api/auth/profile",
    "/api/auth/logout",
)


def blocked(path: str, method: str = "GET") -> bool:
    if path.startswith("/api/modules") and method != "GET":
        return True
    return any(path == prefix or path.startswith(prefix + "/") for prefix in DISABLED)


def _headers_out(extra: list[tuple[bytes, bytes]] | None = None) -> list[tuple[bytes, bytes]]:
    # 登录交接的响应里有授权码或新会话：不让任何缓存存下来，跳转后也不通过 Referer 外泄
    return [
        (b"cache-control", b"no-store"),
        (b"referrer-policy", b"no-referrer"),
        *(extra or []),
    ]


async def _raw_response(send, status: int, headers: list[tuple[bytes, bytes]], body: dict | None = None):
    payload = json.dumps(body or {}, ensure_ascii=False).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json; charset=utf-8"), *headers]})
    await send({"type": "http.response.body", "body": payload})


def _query(scope) -> dict[str, str]:
    from urllib.parse import parse_qs

    parsed = parse_qs(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
    # 同名参数出现多次就当作没给，避免"取第一个还是最后一个"的歧义
    return {k: v[0] for k, v in parsed.items() if len(v) == 1}


async def _host_route(scope, send, path: str, headers: dict) -> None:
    """host 模式的三个登录交接接口。都不需要（也不能要求）已登录。"""
    method = scope.get("method", "GET")
    if path == "/api/momorain/login" and method == "GET":
        target, cookie = host.begin_login(_query(scope).get("next"))
        return await _raw_response(send, 302, _headers_out([(b"location", target.encode()), cookie]))

    if path == "/api/momorain/callback" and method == "GET":
        q = _query(scope)
        clear_state = host.clear_cookie_header(host.oauth_cookie_name())
        state = host.read_login_state(
            host.unique_cookie(headers.get(b"cookie", b""), host.oauth_cookie_name()), q.get("state", "")
        )
        if state is None or not q.get("code"):
            # 不是这个浏览器发起的登录（或已过期）：不换码。防的是"攻击者把自己的授权码塞给你"
            return await _raw_response(send, 400, _headers_out([clear_state]),
                                       {"detail": "登录状态已过期，请回到 DeepTutor 重新点登录"})
        try:
            token, max_age = await asyncio.to_thread(host.exchange_code, q["code"], state["v"])
        except HTTPException as exc:
            return await _raw_response(send, exc.status_code, _headers_out([clear_state]), {"detail": exc.detail})
        # 303 换一个干净的地址：授权码立刻从地址栏和浏览历史里消失
        return await _raw_response(send, 303, _headers_out([
            (b"location", str(state["n"]).encode()),
            host.set_cookie_header(host.session_cookie_name(), token, max_age),
            clear_state,
        ]))

    if path == "/api/momorain/logout" and method == "POST":
        if not host.origin_ok(headers.get(b"origin", b"").decode("latin-1")):
            return await _raw_response(send, 403, _headers_out(), {"detail": "不允许跨站请求", "code": "origin_rejected"})
        token = host.unique_cookie(headers.get(b"cookie", b""), host.session_cookie_name())
        if token:
            # 有会话时要 CSRF：否则别的页面能把你踢下线
            if not host.csrf_ok(token, headers.get(host.CSRF_HEADER, b"").decode("latin-1")):
                return await _raw_response(send, 403, _headers_out(), {"detail": "页面已过期，请刷新后重试", "code": "csrf_invalid"})
            try:
                await asyncio.to_thread(host.revoke, token)
            except HTTPException as exc:
                # 服务端没撤销成功就别清 Cookie 假装退出了
                return await _raw_response(send, exc.status_code, _headers_out(), {"detail": exc.detail})
        return await _raw_response(send, 200, _headers_out([host.clear_cookie_header(host.session_cookie_name())]), {"ok": True})

    return await _raw_response(send, 405, _headers_out(), {"detail": "Method Not Allowed"})


def _reauth_on_receive(receive, send, token: str, origin: str = ""):
    """包一层 WebSocket 的 receive：每收到一条浏览器指令，先重新核对身份再交给原路由。

    握手时校验过一次不够：用户在别处退出、被封禁后，已经连着的页面还能继续发「开始回合」。
    每条指令多一次内网查询，换来"退出后连着的页面也发不出新的模型调用"。
    已经在跑的回合不受影响——已经发给上游的调用本来也撤不回来。
    """

    async def wrapped():
        message = await receive()
        if message.get("type") == "websocket.receive":
            try:
                await asyncio.to_thread(authenticate, token, origin=origin)
            except HTTPException as exc:
                code = 4401 if exc.status_code == 401 else 1013
                await send({"type": "websocket.close", "code": code})
                return {"type": "websocket.disconnect", "code": code}
        return message

    return wrapped


class MomorainMiddleware:
    def __init__(self, app):
        self.app = app
        # host 模式配置不完整就让应用起不来（uvicorn 导入失败退出），比上线后全站 503 好查
        host.validate_config()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if path in {"/health", "/health/live", "/health/ready", "/"}:
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers", []))
        host_mode = host.is_host()
        central_mode = host.is_central()
        # 两种"严格"模式（中央会话不再是父域 Cookie）：缺 Origin 也拒绝、每条 WS 指令都重新核对
        strict = host_mode or central_mode
        if host_mode and scope["type"] == "http" and path in HOST_ROUTES:
            return await _host_route(scope, send, path, headers)
        if host_mode:
            token = host.unique_cookie(headers.get(b"cookie", b""), host.session_cookie_name())
        elif central_mode:
            # 同名 Cookie 出现两次就都不信（防客户子域塞一个同名的进来）
            token = host.unique_cookie(headers.get(b"cookie", b""), host.central_cookie_name())
        else:
            cookie = SimpleCookie()
            try:
                cookie.load(headers.get(b"cookie", b"").decode("latin-1"))
                token = cookie["session"].value if "session" in cookie else ""
            except Exception:
                token = ""
        is_write = scope["type"] == "websocket" or scope.get("method") not in {"GET", "HEAD", "OPTIONS"}
        context_token = None
        user_token = None
        try:
            if blocked(path, scope.get("method", "GET")):
                raise HTTPException(404, "Not Found")
            # 同域 Cookie 鉴权的写操作和 WS 需要检查 Origin，避免跨站代发。
            origin = headers.get(b"origin", b"").decode("latin-1")
            if host_mode and is_write and not host.origin_ok(origin):
                # host 模式更严：缺 Origin 也拒绝。客户子域对本主机是"同站"，只能靠精确 Origin 区分
                raise HTTPException(403, "不允许跨站请求")
            if central_mode and is_write and not host.central_origin_ok(origin):
                raise HTTPException(403, "不允许跨站请求")
            if not strict and origin and is_write:
                if origin.rstrip("/") != os.environ.get(
                    "MOMORAIN_PUBLIC_ORIGIN", "https://momorain.com"
                ).rstrip("/"):
                    raise HTTPException(403, "不允许跨站请求")
            http_write = scope["type"] == "http" and is_write
            try:
                # central 模式的 HTTP 写请求：Origin + 中央 CSRF 原样交给 user-login 判断（write 模式）
                user = await asyncio.to_thread(
                    authenticate,
                    token,
                    write=http_write,
                    origin=origin,
                    csrf=headers.get(host.CSRF_HEADER, b"").decode("latin-1"),
                )
            except HTTPException as exc:
                # 未登录（没 Cookie 或 Cookie 已失效）：只有白名单里的公共只读接口有回应，
                # 由 guest.py 单独作答、不进原路由——原路由缺身份时会回退到本地管理员。
                # 这里在 ensure_external_user 之前返回，所以访客不会建任何用户目录。
                # 登录服务不可用（503）不算未登录，照常报错，免得把已登录用户误当访客。
                if exc.status_code == 401 and scope["type"] == "http":
                    from .guest import NOT_FOUND, guest_response

                    body = await guest_response(path, scope.get("method", "GET"))
                    if body is not None:
                        return await JSONResponse(
                            body,
                            status_code=404 if body is NOT_FOUND else 200,
                            headers={"Cache-Control": "no-store"},
                        )(scope, receive, send)
                raise
            from deeptutor.multi_user.identity import ensure_external_user

            if host_mode and scope["type"] == "http" and is_write and not host.csrf_ok(
                token, headers.get(host.CSRF_HEADER, b"").decode("latin-1")
            ):
                return await JSONResponse(
                    {"detail": "页面已过期，请刷新后重试", "code": "csrf_invalid"},
                    status_code=403,
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
            await asyncio.to_thread(ensure_external_user, user.user_id)
            context_token = identity.set(user)
            # 所有用户（包括站点运营者）都有独立目录；不自动提升首个登录者。
            from deeptutor.services.auth import TokenPayload

            payload = TokenPayload(username=user.user_id, user_id=user.user_id, role="user")
            scope.setdefault("state", {})["momorain_payload"] = payload
            from deeptutor.multi_user.context import set_current_user, user_from_token_payload

            user_token = set_current_user(user_from_token_payload(payload))
        except HTTPException as exc:
            if isinstance(exc, host.CsrfRejected) and scope["type"] == "http":
                # 带 code：前端据此重新取一次中央 CSRF 再重发（路由还没执行，重发不会做两次）
                return await JSONResponse(
                    {"detail": exc.detail, "code": "csrf_invalid"},
                    status_code=403,
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
            if scope["type"] == "websocket":
                return await send(
                    {
                        "type": "websocket.close",
                        "code": 4401
                        if exc.status_code == 401
                        else 1013
                        if exc.status_code == 503
                        else 4403,
                    }
                )
            return await JSONResponse(
                {"detail": exc.detail},
                status_code=exc.status_code,
                headers={"Cache-Control": "no-store"},
            )(scope, receive, send)
        try:
            if path == "/api/auth/status":
                status = {
                    "enabled": True,
                    "authenticated": True,
                    "user_id": user.user_id,
                    "username": user.nickname,
                    "role": "user",
                    "preset": "standard",
                }
                if host_mode:
                    # 页面在这里拿写请求要带的 CSRF token；跨源页面读不到这个响应
                    status["csrf_token"] = host.csrf_token(token)
                return await JSONResponse(status, headers={"Cache-Control": "no-store"})(scope, receive, send)
            if host_mode and path == "/api/momorain/session":
                # 与 user-login /api/auth/session 同形状，前端账号条目不用分两套解析
                return await JSONResponse(
                    {"status": "ok", "data": {"userId": user.user_id, "nickname": user.nickname,
                                              "csrf": host.csrf_token(token)}},
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
            if path == "/api/momorain/access":
                from .access import provision

                access = await asyncio.to_thread(provision)
                # 公开给页面的响应只有显示信息，key 永不离开后端。
                return await JSONResponse(
                    {
                        k: access.get(k)
                        for k in (
                            "ready",
                            "reason",
                            "modelInfos",
                            "quota",
                            "consoleUrl",
                            "topupUrl",
                        )
                    },
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
            if strict and scope["type"] == "websocket":
                receive = _reauth_on_receive(receive, send, token, origin)
            await self.app(scope, receive, send)
        except HTTPException as exc:
            # 中间件内部的 provision 异常也需要成为 HTTP 响应，而不是变成 500。
            if scope["type"] == "http":
                await JSONResponse({"detail": exc.detail}, status_code=exc.status_code)(
                    scope, receive, send
                )
            else:
                await send({"type": "websocket.close", "code": 1013})
        finally:
            if user_token is not None:
                from deeptutor.multi_user.context import reset_current_user

                reset_current_user(user_token)
            if context_token is not None:
                identity.reset(context_token)
