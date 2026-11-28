"""独立主机模式（MOMORAIN_AUTH_MODE=host）的 ASGI 边界测试。

假的 user-login 内网接口和 one-api 委托接口替换掉 host._post / host.delegated_provision，
其余（Cookie、state 签名、PKCE、CSRF、Origin、WebSocket 重新核对）全部走真实代码。
"""

from __future__ import annotations

import base64
import hashlib
import json
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from deeptutor.momorain import access, host
from deeptutor.momorain.middleware import MomorainMiddleware

ORIGIN = "https://deptutur.momorain.com"
A = "u_" + "a" * 32
CHILD = "C" * 43  # 一个格式合法的子会话 token
DELEGATE = "d" * 40  # 委托凭证（≥32 字符、不含 "."）


@pytest.fixture(autouse=True)
def sandbox(monkeypatch, tmp_path):
    env = {
        "MOMORAIN_ENABLED": "true",
        "MOMORAIN_AUTH_MODE": "host",
        "MOMORAIN_PUBLIC_ORIGIN": ORIGIN,
        "MOMORAIN_CLIENT_ID": "deptutur",
        "MOMORAIN_CLIENT_TOKEN": "client-token",
        "MOMORAIN_AUTHORIZE_URL": "https://momorain.com/api/auth/oauth/authorize",
        "MOMORAIN_OAUTH_URL": "http://user-login:8100",
        "MOMORAIN_DELEGATED_PROVISION_URL": "http://one-api:3000/one-api/api/momorain/provision/delegated",
        "MOMORAIN_DELEGATE_TOKEN": DELEGATE,
        "MOMORAIN_CSRF_KEY": "k" * 40,
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    from deeptutor.multi_user import identity, paths

    monkeypatch.setattr(identity, "USERS_FILE", tmp_path / "system/auth/users.json")
    monkeypatch.setattr(identity, "LEGACY_USERS_FILE", tmp_path / "missing.json")
    monkeypatch.setattr(paths, "USERS_ROOT", tmp_path / "users")
    monkeypatch.setattr(paths, "SYSTEM_ROOT", tmp_path / "system")
    monkeypatch.setattr(paths, "_legacy_migration_done", True)
    monkeypatch.setattr(paths, "_path_services", {})
    access.clear_cache()
    yield
    access.clear_cache()


class FakeLogin:
    """假 user-login 内网：记录每次调用，可切换"已撤销" / "故障"。"""

    def __init__(self):
        self.revoked = False
        self.down = False
        self.calls: list[tuple[str, str, dict]] = []
        self.issued: dict[str, str] = {}  # code -> challenge

    def __call__(self, url, bearer, body):
        self.calls.append((urlparse(url).path, bearer, body))
        if self.down:
            raise access.HTTPException(503, "登录服务暂时不可用，请稍后重试")
        path = urlparse(url).path
        if path == "/internal/oauth/token":
            challenge = self.issued.pop(body["code"], None)
            digest = base64.urlsafe_b64encode(hashlib.sha256(body["codeVerifier"].encode()).digest()).rstrip(b"=").decode()
            if challenge != digest or body["redirectUri"] != ORIGIN + "/api/momorain/callback":
                return 400, {"status": "error", "code": "invalid_grant"}
            return 200, {"status": "ok", "data": {"session": CHILD, "expiresIn": 3600}}
        if path == "/internal/oauth/introspect":
            if self.revoked or body["session"] != CHILD:
                return 401, {"status": "error", "code": "session_invalid"}
            return 200, {"status": "ok", "data": {"clientId": "deptutur", "user": {"userId": A, "nickname": "alice"}}}
        if path == "/internal/oauth/revoke":
            self.revoked = True
            return 200, {"status": "ok", "data": {}}
        raise AssertionError(path)


@pytest.fixture
def login(monkeypatch):
    fake = FakeLogin()
    monkeypatch.setattr(host, "_post", fake)
    return fake


def make_app():
    app = FastAPI()
    app.add_middleware(MomorainMiddleware)

    @app.get("/api/probe")
    async def probe():
        from deeptutor.multi_user.context import get_current_user

        return {"uid": get_current_user().id}

    @app.post("/api/write")
    async def write():
        return {"ok": True}

    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        await socket.accept()
        try:
            while True:
                text = await socket.receive_text()
                await socket.send_text("echo:" + text)
        except WebSocketDisconnect:
            return

    return app


def client():
    # base_url 用本主机，TestClient 里发出的 Cookie 才能按 host-only 规则回传
    return TestClient(make_app(), base_url=ORIGIN, follow_redirects=False)


def logged_in(c: TestClient):
    c.cookies.set(host.SESSION_COOKIE, CHILD)
    return c


def csrf():
    return host.csrf_token(CHILD)


# ── 启动自检 ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "key,value",
    [
        ("MOMORAIN_PUBLIC_ORIGIN", "http://deptutur.momorain.com"),
        ("MOMORAIN_PUBLIC_ORIGIN", "https://momorain.com"),
        ("MOMORAIN_PUBLIC_ORIGIN", "https://deptutur.momorain.com/deeptutor"),
        ("MOMORAIN_CLIENT_TOKEN", ""),
        ("MOMORAIN_DELEGATE_TOKEN", "client-token"),
        ("MOMORAIN_CSRF_KEY", "short"),
        ("MOMORAIN_DELEGATE_TOKEN", "short"),
        ("MOMORAIN_DELEGATE_TOKEN", "x" * 20 + "." + "y" * 20),
        ("MOMORAIN_AUTH_MODE", "hots"),
    ],
)
def test_bad_config_refuses_to_start(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(RuntimeError):
        MomorainMiddleware(FastAPI())


# ── 登录交接 ─────────────────────────────────────────────────────────────


def start_login(c: TestClient, next_path="/chat/s1?x=1"):
    r = c.get("/api/momorain/login", params={"next": next_path})
    assert r.status_code == 302
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"
    set_cookie = r.headers["set-cookie"]
    assert set_cookie.startswith(host.OAUTH_COOKIE + "=")
    assert "Secure" in set_cookie and "HttpOnly" in set_cookie and "Domain" not in set_cookie
    target = urlparse(r.headers["location"])
    q = {k: v[0] for k, v in parse_qs(target.query).items()}
    assert target.netloc == "momorain.com" and target.path == "/api/auth/oauth/authorize"
    assert q["client_id"] == "deptutur" and q["code_challenge_method"] == "S256"
    assert q["redirect_uri"] == ORIGIN + "/api/momorain/callback"
    return q


def test_full_login_handoff(login):
    c = client()
    q = start_login(c)
    login.issued["the-code"] = q["code_challenge"]  # 主域签发了授权码
    r = c.get("/api/momorain/callback", params={"code": "the-code", "state": q["state"]})
    assert r.status_code == 303
    assert r.headers["location"] == "/chat/s1?x=1"  # 授权码不在新地址里
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"
    cookies = r.headers.get_list("set-cookie")
    session = next(x for x in cookies if x.startswith(host.SESSION_COOKIE + "="))
    assert CHILD in session and "Secure" in session and "HttpOnly" in session and "Domain" not in session
    assert any(x.startswith(host.OAUTH_COOKIE + "=;") or (host.OAUTH_COOKIE + "=") in x and "Max-Age=0" in x for x in cookies)
    # 换码用的是本应用的客户端凭证，不是委托凭证
    assert login.calls[-1][:2] == ("/internal/oauth/token", "client-token")


def test_callback_rejects_foreign_state(login):
    """攻击者把自己的授权码塞给你：浏览器里没有匹配的 state Cookie，根本不去换码。"""
    c = client()
    start_login(c)
    r = c.get("/api/momorain/callback", params={"code": "attacker-code", "state": "x" * 32})
    assert r.status_code == 400 and not login.calls
    # 完全没有发起过登录的浏览器
    r = TestClient(make_app(), base_url=ORIGIN).get("/api/momorain/callback", params={"code": "c", "state": "s"})
    assert r.status_code == 400 and not login.calls


def test_callback_tampered_state_cookie(login):
    c = client()
    q = start_login(c)
    raw = c.cookies.get(host.OAUTH_COOKIE)
    payload, mac = raw.split(".")
    data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    data["n"] = "https://evil.example/"
    forged = base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode() + "." + mac
    c.cookies.set(host.OAUTH_COOKIE, forged)
    r = c.get("/api/momorain/callback", params={"code": "c", "state": q["state"]})
    assert r.status_code == 400 and not login.calls


def test_bad_code_and_unavailable(login):
    c = client()
    q = start_login(c)
    r = c.get("/api/momorain/callback", params={"code": "unknown", "state": q["state"]})
    assert r.status_code == 400
    q = start_login(c)
    login.down = True
    r = c.get("/api/momorain/callback", params={"code": "x", "state": q["state"]})
    assert r.status_code == 503 and host.SESSION_COOKIE not in r.headers.get("set-cookie", "")


def test_callback_failures_do_not_log_secrets(login, caplog):
    """评审修复（11-28）：换码失败、依赖故障这些故障路径，应用日志里也不能出现授权码、state 或会话凭证。
    （nginx 那一侧见 deploy/momorain/nginx*.conf 回调专用的 location。）"""
    import logging

    caplog.set_level(logging.DEBUG)
    c = client()
    q = start_login(c)
    c.get("/api/momorain/callback", params={"code": "secret-code-1", "state": q["state"]})  # 码无效
    q2 = start_login(c)
    login.down = True
    c.get("/api/momorain/callback", params={"code": "secret-code-2", "state": q2["state"]})  # 依赖故障
    login.down = False
    q3 = start_login(c)
    login.issued["secret-code-3"] = q3["code_challenge"]
    c.get("/api/momorain/callback", params={"code": "secret-code-3", "state": q3["state"]})  # 成功
    # 测试里的 TestClient 本身是个 httpx 客户端，它会记"浏览器"发出的完整 URL——那是测试这一侧，不是服务端日志
    text = "\n".join(r.getMessage() for r in caplog.records if ORIGIN not in r.getMessage())
    for secret in ("secret-code-1", "secret-code-2", "secret-code-3", q["state"], q2["state"], q3["state"], CHILD):
        assert secret not in text


@pytest.mark.parametrize("bad", ["//evil.com/x", "https://evil.com", "/\\evil.com", "/api/momorain/logout", "chat"])
def test_next_is_sanitized(login, bad):
    c = client()
    q = start_login(c, bad)
    login.issued["k"] = q["code_challenge"]
    r = c.get("/api/momorain/callback", params={"code": "k", "state": q["state"]})
    assert r.headers["location"] == "/chat"


# ── 请求门禁 ─────────────────────────────────────────────────────────────


def test_reads_need_valid_child_session(login):
    c = client()
    assert c.get("/api/probe").status_code == 401
    assert logged_in(c).get("/api/probe").json()["uid"] == A
    login.revoked = True  # 中央退出 / 退出全部设备 / 封禁
    assert c.get("/api/probe").status_code == 401
    login.revoked, login.down = False, True
    assert c.get("/api/probe").status_code == 503  # 故障不当成未登录，也不放行


def test_old_shared_cookie_not_accepted(login):
    c = client()
    c.cookies.set("session", "legacy-jwt")
    c.cookies.set("__Host-momorain_session", CHILD)
    assert c.get("/api/probe").status_code == 401


def test_writes_need_exact_origin_and_csrf(login):
    c = logged_in(client())
    assert c.post("/api/write").status_code == 403  # 没有 Origin
    assert c.post("/api/write", headers={"Origin": "https://evil.momorain.com", "X-CSRF-Token": csrf()}).status_code == 403
    r = c.post("/api/write", headers={"Origin": ORIGIN})
    assert r.status_code == 403 and r.json()["code"] == "csrf_invalid"
    assert c.post("/api/write", headers={"Origin": ORIGIN, "X-CSRF-Token": "wrong"}).status_code == 403
    assert c.post("/api/write", headers={"Origin": ORIGIN, "X-CSRF-Token": csrf()}).status_code == 200


def test_status_and_session_expose_csrf(login):
    c = logged_in(client())
    assert c.get("/api/auth/status").json()["csrf_token"] == csrf()
    body = c.get("/api/momorain/session").json()
    assert body == {"status": "ok", "data": {"userId": A, "nickname": "alice", "csrf": csrf()}}


def test_logout(login):
    c = logged_in(client())
    assert c.post("/api/momorain/logout", headers={"Origin": ORIGIN}).status_code == 403
    assert not login.revoked
    login.down = True
    r = c.post("/api/momorain/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": csrf()})
    assert r.status_code == 503 and "set-cookie" not in r.headers  # 没撤销成功就不假装退出
    login.down = False
    r = c.post("/api/momorain/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": csrf()})
    assert r.status_code == 200 and login.revoked and "Max-Age=0" in r.headers["set-cookie"]
    assert login.calls[-1][:2] == ("/internal/oauth/revoke", "client-token")


# ── WebSocket ────────────────────────────────────────────────────────────


def test_ws_requires_origin(login):
    c = logged_in(client())
    for headers in ({}, {"Origin": "https://evil.momorain.com"}):
        with pytest.raises(WebSocketDisconnect) as exc:
            with c.websocket_connect("/ws", headers=headers):
                pass
        assert exc.value.code == 4403


def test_ws_new_command_rechecks_identity(login):
    c = logged_in(client())
    with c.websocket_connect("/ws", headers={"Origin": ORIGIN}) as ws:
        ws.send_text("start_turn")
        assert ws.receive_text() == "echo:start_turn"
        login.revoked = True  # 用户在主站点了退出
        ws.send_text("start_turn-2")
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
        assert exc.value.code == 4401
    # 第二条指令没有进入原路由
    assert login.calls.count(("/internal/oauth/introspect", "client-token", {"session": CHILD})) == 3


def test_ws_auth_outage_closes_retryable(login):
    c = logged_in(client())
    with c.websocket_connect("/ws", headers={"Origin": ORIGIN}) as ws:
        login.down = True
        ws.send_text("start_turn")
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
        assert exc.value.code == 1013


# ── 模型凭证 ─────────────────────────────────────────────────────────────


def test_provision_uses_delegated_endpoint(login, monkeypatch):
    seen = []

    def fake_delegated(token):
        seen.append(token)
        return 200, {"success": True, "data": {"ready": True, "delegated": True, "baseUrl": "x", "modelInfos": []}}, 0.0

    monkeypatch.setattr(host, "delegated_provision", fake_delegated)
    monkeypatch.setattr(access, "_json", lambda *a: (_ for _ in ()).throw(AssertionError("host 模式不应走浏览器 provision")))
    c = logged_in(client())
    body = c.get("/api/momorain/access").json()
    assert body["ready"] is True and "key" not in body  # key 不离开后端
    assert seen == [CHILD]


def test_provision_revoked_and_rate_limited(login, monkeypatch):
    responses = iter([(401, {}, 0.0)])
    monkeypatch.setattr(host, "delegated_provision", lambda token: next(responses))
    c = logged_in(client())
    assert c.get("/api/momorain/access").status_code == 401

    calls = []

    def limited(token):
        calls.append(token)
        return 429, {}, 0.0

    access.clear_cache()
    monkeypatch.setattr(host, "delegated_provision", limited)
    assert c.get("/api/momorain/access").status_code == 503
    assert c.get("/api/momorain/access").status_code == 503
    assert len(calls) == 1  # 冷却期内不再打上游


# ── 委托调用凭证（评审阻塞项一）───────────────────────────────────────────


def _resolve_as(user_cookie: str, data: dict):
    from deeptutor.services.config.provider_runtime import resolve_llm_runtime_config

    token = access.identity.set(access.Identity(A, "alice", user_cookie))
    op = access.operation_access.set(data)
    try:
        return resolve_llm_runtime_config()
    finally:
        access.operation_access.reset(op)
        access.identity.reset(token)


META = {"ready": True, "delegated": True, "baseUrl": "https://momorain.com/one-api",
        "modelInfos": [{"id": "deepseek-chat", "capabilities": ["text"]}]}


def test_model_call_uses_session_bound_delegated_key():
    cfg = _resolve_as(CHILD, META)
    # 不是一把存库的 Key：里面是这个用户此刻的子会话，网关每次调用都拿它回查
    assert cfg.api_key == f"mdg1.{DELEGATE}.{CHILD}"
    assert cfg.base_url == "https://momorain.com/one-api/v1" and cfg.model == "deepseek-chat"
    # 元数据可以共用缓存，凭证按当前身份现拼：换个会话就是另一串
    assert _resolve_as("D" * 43, META).api_key.endswith("." + "D" * 43)


def test_refuses_general_key_in_delegated_modes():
    # one-api 被配回旧接口、返回了通用 Key：宁可报错也不拿它去调用
    with pytest.raises(access.HTTPException) as exc:
        _resolve_as(CHILD, {**{k: v for k, v in META.items() if k != "delegated"}, "key": "sk-forever"})
    assert exc.value.status_code == 503
