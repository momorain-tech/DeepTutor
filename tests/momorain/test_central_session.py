"""路径版 + 中央 server 模式（MOMORAIN_AUTH_MODE=central）的 ASGI 边界测试。

这是独立主机版上线后的回退目标（PR D 评审阻塞项二）：同样挂在 momorain.com/deeptutor，
但中央已经切到 SESSION_MODE=server——浏览器带来的是 __Host-momorain_session，
旧的 `session` Cookie 不再存在。

假的 user-login /internal/auth/check 替换 host._post，其余全部走真实代码。
"""

from __future__ import annotations

from urllib.parse import urlparse

from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from deeptutor.momorain import access, host
from deeptutor.momorain.middleware import MomorainMiddleware

ORIGIN = "https://momorain.com"
A = "u_" + "a" * 32
B = "u_" + "b" * 32
SESS_A = "A" * 43
SESS_B = "B" * 43
CSRF_A = "csrf-for-a"
DELEGATE = "p" * 40


@pytest.fixture(autouse=True)
def sandbox(monkeypatch, tmp_path):
    env = {
        "MOMORAIN_ENABLED": "true",
        "MOMORAIN_AUTH_MODE": "central",
        "MOMORAIN_PUBLIC_ORIGIN": ORIGIN,
        "SESSION_AUTH_CHECK_URL": "http://user-login:8100/internal/auth/check",
        "AUTH_SERVICE_TOKEN": "deeptutor-service-token",
        "MOMORAIN_DELEGATED_PROVISION_URL": "http://one-api:3000/one-api/api/momorain/provision/delegated",
        "MOMORAIN_DELEGATE_TOKEN": DELEGATE,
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


class FakeCheck:
    """假 user-login /internal/auth/check：按平台契约判 write 模式的 Origin + CSRF。"""

    def __init__(self):
        self.revoked: set[str] = set()
        self.down = False
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, url, bearer, body):
        self.calls.append((urlparse(url).path, bearer, body))
        assert urlparse(url).path == "/internal/auth/check"
        if self.down:
            raise access.HTTPException(503, "登录服务暂时不可用，请稍后重试")
        users = {SESS_A: (A, "alice", CSRF_A), SESS_B: (B, "bob", "csrf-for-b")}
        if body["session"] not in users or body["session"] in self.revoked:
            return 401, {"status": "error", "code": "session_invalid"}
        if body.get("origin") and body["origin"] != ORIGIN:
            return 403, {"status": "error", "code": "origin_rejected"}
        uid, nick, token = users[body["session"]]
        if body["mode"] == "write" and body.get("csrf") != token:
            return 403, {"status": "error", "code": "csrf_invalid"}
        return 200, {"status": "ok", "data": {"user": {"userId": uid, "nickname": nick}, "sessionId": "s", "authEpoch": 1}}


@pytest.fixture
def check(monkeypatch):
    fake = FakeCheck()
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


def client(session: str | None = SESS_A):
    c = TestClient(make_app(), base_url=ORIGIN, follow_redirects=False)
    if session:
        c.cookies.set(host.CENTRAL_COOKIE, session)
    return c


# ── 启动自检 ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "key,value",
    [
        ("MOMORAIN_PUBLIC_ORIGIN", "http://momorain.com"),
        ("MOMORAIN_PUBLIC_ORIGIN", "https://momorain.com/deeptutor"),
        ("SESSION_AUTH_CHECK_URL", ""),
        ("SESSION_AUTH_CHECK_URL", "http://user-login:8100/api/auth/session"),
        ("AUTH_SERVICE_TOKEN", ""),
        ("MOMORAIN_DELEGATE_TOKEN", ""),
        ("MOMORAIN_DELEGATE_TOKEN", "short"),
        ("MOMORAIN_DELEGATED_PROVISION_URL", ""),
    ],
)
def test_bad_config_refuses_to_start(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(RuntimeError):
        MomorainMiddleware(FastAPI())


def test_service_and_delegate_tokens_must_differ(monkeypatch):
    monkeypatch.setenv("AUTH_SERVICE_TOKEN", DELEGATE)
    with pytest.raises(RuntimeError):
        MomorainMiddleware(FastAPI())


# ── 读：中央会话 + read 模式 ─────────────────────────────────────────────


def test_reads_use_central_session_and_isolate_users(check):
    assert client(SESS_A).get("/api/probe").json() == {"uid": A}
    assert client(SESS_B).get("/api/probe").json() == {"uid": B}
    path, bearer, body = check.calls[0]
    assert bearer == "deeptutor-service-token" and body["mode"] == "read" and body["session"] == SESS_A


def test_old_shared_cookie_and_duplicates_not_accepted(check):
    c = client(None)
    c.cookies.set("session", SESS_A)  # 旧父域 Cookie：central 模式不认
    assert c.get("/api/probe").status_code == 401
    r = client(None).get("/api/probe", headers={"Cookie": f"{host.CENTRAL_COOKIE}={SESS_A}; {host.CENTRAL_COOKIE}={SESS_B}"})
    assert r.status_code == 401  # 同名两个就都不信
    assert check.calls == []


def test_revoked_and_outage(check):
    c = client()
    check.revoked.add(SESS_A)  # 中央退出 / 退出全部设备 / 封禁
    assert c.get("/api/probe").status_code == 401
    check.down = True
    assert c.get("/api/probe").status_code == 503  # 不是"未登录"，更不能放行


# ── 写：精确 Origin + 中央 CSRF，交给中央判断 ─────────────────────────────


def test_writes_need_exact_origin_and_central_csrf(check):
    c = client()
    assert c.post("/api/write").status_code == 403  # 缺 Origin（比旧 shared 模式严）
    assert c.post("/api/write", headers={"Origin": "https://evil.momorain.com"}).status_code == 403
    r = c.post("/api/write", headers={"Origin": ORIGIN})
    assert r.status_code == 403 and r.json()["code"] == "csrf_invalid"
    r = c.post("/api/write", headers={"Origin": ORIGIN, "X-CSRF-Token": "csrf-for-b"})
    assert r.status_code == 403 and r.json()["code"] == "csrf_invalid"  # 别人的 CSRF
    r = c.post("/api/write", headers={"Origin": ORIGIN, "X-CSRF-Token": CSRF_A})
    assert r.status_code == 200
    assert check.calls[-1][2] == {"mode": "write", "session": SESS_A, "origin": ORIGIN, "csrf": CSRF_A}


# ── WebSocket：精确 Origin + 每条指令重新核对 ──────────────────────────────


def test_ws_requires_exact_origin(check):
    for headers in ({}, {"Origin": "https://evil.momorain.com"}):
        with pytest.raises(WebSocketDisconnect) as exc:
            with client().websocket_connect("/ws", headers=headers):
                pass
        assert exc.value.code == 4403


def test_ws_new_command_rechecks_identity(check):
    with client().websocket_connect("/ws", headers={"Origin": ORIGIN}) as ws:
        ws.send_text("start_turn")
        assert ws.receive_text() == "echo:start_turn"
        check.revoked.add(SESS_A)
        ws.send_text("start_turn-2")
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
        assert exc.value.code == 4401
    modes = [(b["mode"], b["origin"]) for _, _, b in check.calls]
    assert modes == [("read", ORIGIN)] * 3  # 握手 + 两条指令


# ── 模型：委托 provision + 委托调用凭证 ──────────────────────────────────


def test_provision_and_model_key_are_delegated(check, monkeypatch):
    seen = []

    def fake_delegated(token):
        seen.append(token)
        return 200, {"success": True, "data": {"ready": True, "delegated": True,
                                                "baseUrl": "https://momorain.com/one-api",
                                                "modelInfos": [{"id": "deepseek-chat", "capabilities": ["text"]}]}}, 0.0

    monkeypatch.setattr(host, "delegated_provision", fake_delegated)
    monkeypatch.setattr(access, "_json", lambda *a: (_ for _ in ()).throw(AssertionError("不应走旧 GET provision")))
    body = client().get("/api/momorain/access").json()
    assert body["ready"] is True and "key" not in body
    assert seen == [SESS_A]

    token = access.identity.set(access.Identity(A, "alice", SESS_A))
    try:
        data, _ = access.resolve_model()
    finally:
        access.identity.reset(token)
    assert data["key"] == f"mdg1.{DELEGATE}.{SESS_A}"
