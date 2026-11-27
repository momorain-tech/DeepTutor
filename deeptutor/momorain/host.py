"""独立主机模式（MOMORAIN_AUTH_MODE=host）：DeepTutor 跑在自己的主机名上，例如 deptutur.momorain.com。

为什么需要单独一种模式？
平台会话 Cookie ``__Host-momorain_session`` 是 host-only 的，只发给 momorain.com，
浏览器在 deptutur.momorain.com 上**拿不到**它——这是故意的，客户托管的子域同样拿不到。
所以 DeepTutor 要自己有一个会话，并且这个会话必须"挂"在中央会话下面：

1. 浏览器点登录 → ``GET /api/momorain/login``：生成 state 和 PKCE verifier，签名后放进本主机
   一个 10 分钟的 host-only Cookie，然后跳到主域的授权页；
2. 主域确认用户已登录 → 带着一次性授权码跳回 ``GET /api/momorain/callback``；
3. 这里核对 state，拿 授权码 + verifier + 本应用的客户端凭证 去 user-login 内网换一个"子会话"；
4. 子会话 token 写进本主机的 ``__Host-deeptutor_session``（Secure、HttpOnly、无 Domain），
   再 303 跳走，让地址栏里不再留着授权码。

之后每个请求都拿这个 Cookie 去 user-login 内网 introspect（不缓存）：中央退出、退出全部设备、
封禁都会立刻让它失效。模型 key 也不经过浏览器——后端拿子会话去 one-api 的委托接口取，
one-api 自己再向 user-login 核实一遍。

本主机的写请求还要过两道检查（客户子域对浏览器来说和本主机"同站"，SameSite 拦不住它）：
- Origin 必须精确等于 ``MOMORAIN_PUBLIC_ORIGIN``；
- ``X-CSRF-Token`` 必须等于 HMAC(MOMORAIN_CSRF_KEY, 子会话 token)。
  只有本主机页面能从 ``/api/auth/status`` 读到它（跨源响应读不到）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import HTTPException
import httpx

SESSION_COOKIE = "__Host-deeptutor_session"
OAUTH_COOKIE = "__Host-deeptutor_oauth"
DEV_SESSION_COOKIE = "deeptutor_dev_session"
DEV_OAUTH_COOKIE = "deeptutor_dev_oauth"
CSRF_HEADER = b"x-csrf-token"
OAUTH_TTL = 600  # 从点登录到回调最多 10 分钟（中间可能要收短信验证码）
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")


def mode() -> str:
    """shared = 原来挂在 momorain.com/deeptutor 下、共用中央 Cookie；host = 独立主机。"""
    value = os.environ.get("MOMORAIN_AUTH_MODE", "shared")
    if value not in {"shared", "host"}:
        raise RuntimeError(f"MOMORAIN_AUTH_MODE={value!r} 无效，只能是 shared 或 host")
    return value


def is_host() -> bool:
    return mode() == "host"


def _dev() -> bool:
    # 只给本机 http 联调用；正式模式下 __Host- 前缀要求 Secure，http 上浏览器会直接丢弃
    return os.environ.get("MOMORAIN_HOST_DEV") == "true"


def session_cookie_name() -> str:
    return DEV_SESSION_COOKIE if _dev() else SESSION_COOKIE


def oauth_cookie_name() -> str:
    return DEV_OAUTH_COOKIE if _dev() else OAUTH_COOKIE


def public_origin() -> str:
    return os.environ.get("MOMORAIN_PUBLIC_ORIGIN", "").rstrip("/")


def redirect_uri() -> str:
    return public_origin() + "/api/momorain/callback"


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def validate_config() -> None:
    """host 模式的启动自检：缺一项就拒绝启动，不带着半套配置对外服务。"""
    if not is_host():
        return
    origin = public_origin()
    parsed = urlparse(origin)
    if not origin or parsed.path or parsed.query or parsed.fragment or not parsed.hostname:
        raise RuntimeError("host 模式必须把 MOMORAIN_PUBLIC_ORIGIN 设为本主机的 origin，如 https://deptutur.momorain.com")
    if parsed.scheme != "https" and not (_dev() and parsed.scheme == "http"):
        raise RuntimeError("host 模式的 MOMORAIN_PUBLIC_ORIGIN 必须是 https")
    if parsed.hostname in {"momorain.com", "www.momorain.com"}:
        raise RuntimeError("host 模式不能部署在主域上；主域请用 shared 模式")
    for name in (
        "MOMORAIN_CLIENT_ID",
        "MOMORAIN_CLIENT_TOKEN",
        "MOMORAIN_AUTHORIZE_URL",
        "MOMORAIN_OAUTH_URL",
        "MOMORAIN_DELEGATED_PROVISION_URL",
        "MOMORAIN_DELEGATE_TOKEN",
    ):
        if not _env(name):
            raise RuntimeError(f"host 模式必须配置 {name}")
    if _env("MOMORAIN_CLIENT_TOKEN") == _env("MOMORAIN_DELEGATE_TOKEN"):
        raise RuntimeError("MOMORAIN_CLIENT_TOKEN 与 MOMORAIN_DELEGATE_TOKEN 必须是两个不同的凭证")
    if len(_env("MOMORAIN_CSRF_KEY")) < 32:
        raise RuntimeError("host 模式必须配置至少 32 字符的 MOMORAIN_CSRF_KEY（openssl rand -base64 32）")
    authorize = urlparse(_env("MOMORAIN_AUTHORIZE_URL"))
    if authorize.scheme != "https" and not _dev():
        raise RuntimeError("MOMORAIN_AUTHORIZE_URL 必须是 https（浏览器要跳过去）")
    oauth = urlparse(_env("MOMORAIN_OAUTH_URL"))
    if oauth.scheme not in {"http", "https"} or not oauth.hostname or oauth.path not in {"", "/"}:
        raise RuntimeError("MOMORAIN_OAUTH_URL 是 user-login 内网端口的根地址，如 http://user-login:8100")


# ── Cookie ───────────────────────────────────────────────────────────────


def unique_cookie(raw_header: bytes, name: str) -> str:
    """从原始 Cookie 头取**唯一**的那一个；同名出现多次就都不信（防 Cookie 固定）。"""
    values = []
    for part in raw_header.decode("latin-1").split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key == name:
            values.append(value)
    return values[0] if len(values) == 1 else ""


def set_cookie_header(name: str, value: str, max_age: int) -> tuple[bytes, bytes]:
    secure = "" if _dev() else "; Secure"
    return (
        b"set-cookie",
        f"{name}={value}; Path=/; Max-Age={max(0, int(max_age))}; HttpOnly; SameSite=Lax{secure}".encode(),
    )


def clear_cookie_header(name: str) -> tuple[bytes, bytes]:
    return set_cookie_header(name, "", 0)


# ── CSRF ─────────────────────────────────────────────────────────────────


def _mac(*parts: str) -> str:
    digest = hmac.new(_env("MOMORAIN_CSRF_KEY").encode(), "|".join(parts).encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def csrf_token(session_token: str) -> str:
    """与本主机会话绑定：换了会话 token 就换了 CSRF。数据库里不需要存任何东西。"""
    return _mac("deeptutor-csrf-v1", session_token)


def csrf_ok(session_token: str, presented: str) -> bool:
    return bool(session_token and presented) and hmac.compare_digest(csrf_token(session_token), presented)


def origin_ok(origin: str) -> bool:
    """写请求和 WebSocket 必须带 Origin 且精确等于本主机。缺 Origin 也拒绝。"""
    return bool(origin) and origin.rstrip("/") == public_origin()


# ── 登录交接 ─────────────────────────────────────────────────────────────


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _safe_next(next_path: str | None) -> str:
    """登录后回到哪里：只要本站相对路径，拒绝 //host、反斜杠和控制字符。"""
    value = next_path or "/chat"
    if (
        not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
        or len(value) > 512
        or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
        or value.startswith("/api/")
    ):
        return "/chat"
    return value


def begin_login(next_path: str | None) -> tuple[str, tuple[bytes, bytes]]:
    """返回 (主域授权页地址, 写 state Cookie 的响应头)。"""
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)  # 64 字符，在 RFC 7636 的 43–128 之内
    challenge = _b64(hashlib.sha256(verifier.encode()).digest())
    payload = _b64(
        json.dumps(
            {"s": state, "v": verifier, "n": _safe_next(next_path), "e": int(time.time()) + OAUTH_TTL},
            separators=(",", ":"),
        ).encode()
    )
    # 签名：防止有人改 Cookie 里的 next 或 verifier。verifier 本身靠 HttpOnly + host-only 保密
    cookie_value = payload + "." + _mac("deeptutor-oauth-v1", payload)
    query = urlencode(
        {
            "response_type": "code",
            "client_id": _env("MOMORAIN_CLIENT_ID"),
            "redirect_uri": redirect_uri(),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return _env("MOMORAIN_AUTHORIZE_URL") + "?" + query, set_cookie_header(oauth_cookie_name(), cookie_value, OAUTH_TTL)


def read_login_state(cookie_value: str, state: str) -> dict[str, Any] | None:
    """核对回调带回的 state 和本浏览器发起登录时存的那个一致；不一致说明不是这个浏览器发起的。"""
    payload, sep, mac = cookie_value.partition(".")
    if not sep or not hmac.compare_digest(_mac("deeptutor-oauth-v1", payload), mac):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or int(data.get("e") or 0) < time.time():
        return None
    if not state or not hmac.compare_digest(str(data.get("s") or ""), state):
        return None
    return data


# ── 内网调用 ─────────────────────────────────────────────────────────────


def _post(url: str, bearer: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """每次新建客户端：不共用 CookieJar，不跟随跳转，不读系统代理。凭证不进日志和异常文本。"""
    try:
        with httpx.Client(timeout=5, follow_redirects=False, trust_env=False) as client:
            response = client.post(url, json=body, headers={"Authorization": f"Bearer {bearer}"})
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("invalid response")
        return response.status_code, data
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "登录服务暂时不可用，请稍后重试") from exc


def _oauth(path: str) -> str:
    return _env("MOMORAIN_OAUTH_URL").rstrip("/") + path


def exchange_code(code: str, verifier: str) -> tuple[str, int]:
    """授权码 → (子会话 token, Cookie 寿命)。码无效 400，依赖故障 503。"""
    status, body = _post(
        _oauth("/internal/oauth/token"),
        _env("MOMORAIN_CLIENT_TOKEN"),
        {"code": code, "redirectUri": redirect_uri(), "codeVerifier": verifier},
    )
    if status == 400:
        raise HTTPException(400, "登录链接已失效，请重新登录")
    data = body.get("data") or {}
    token = str(data.get("session") or "")
    if status != 200 or body.get("status") != "ok" or not _TOKEN_RE.fullmatch(token):
        raise HTTPException(503, "登录服务暂时不可用，请稍后重试")
    return token, int(data.get("expiresIn") or 0)


def introspect(token: str) -> dict[str, Any]:
    """子会话现在还有效吗。返回 user 字典；无效 401，依赖故障 503。每次都查，不缓存。"""
    if not _TOKEN_RE.fullmatch(token or ""):
        raise HTTPException(401, "请先登录 momorain")
    status, body = _post(_oauth("/internal/oauth/introspect"), _env("MOMORAIN_CLIENT_TOKEN"), {"session": token})
    if status == 401 and body.get("code") == "session_invalid":
        raise HTTPException(401, "请先登录 momorain")
    data = body.get("data") or {}
    user = data.get("user") if isinstance(data, dict) else None
    if status != 200 or body.get("status") != "ok" or not isinstance(user, dict):
        raise HTTPException(503, "登录服务暂时不可用，请稍后重试")
    if data.get("clientId") != _env("MOMORAIN_CLIENT_ID"):
        raise HTTPException(503, "登录服务返回异常")
    return user


def revoke(token: str) -> None:
    if not _TOKEN_RE.fullmatch(token or ""):
        return
    status, _ = _post(_oauth("/internal/oauth/revoke"), _env("MOMORAIN_CLIENT_TOKEN"), {"session": token})
    if status != 200:
        raise HTTPException(503, "登录服务暂时不可用，请稍后重试")


def delegated_provision(token: str) -> tuple[int, dict[str, Any], float]:
    """拿子会话去 one-api 的委托接口取模型凭证。返回 (状态码, 响应体, Retry-After)。"""
    try:
        with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
            response = client.post(
                _env("MOMORAIN_DELEGATED_PROVISION_URL"),
                json={"session": token},
                headers={"Authorization": f"Bearer {_env('MOMORAIN_DELEGATE_TOKEN')}"},
            )
        try:
            retry_after = float(response.headers.get("Retry-After") or 0)
        except ValueError:
            retry_after = 0.0
        if response.status_code == 429:
            return 429, {}, retry_after
        body = response.json()
        if not isinstance(body, dict):
            raise ValueError("invalid response")
        return response.status_code, body, retry_after
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "模型服务暂时不可用，请稍后重试") from exc
