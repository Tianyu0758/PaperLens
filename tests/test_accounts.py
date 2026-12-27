"""用临时数据库、虚拟时钟和独立浏览器 Cookie 验证账号归属、时限和并发行为。"""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.main import DEFAULT_ORIGIN
from tests.app_fixture import initialized_app

ORIGIN = DEFAULT_ORIGIN
WRITE = {"Origin": ORIGIN, "X-PaperLens-Request": "1"}
USER = {"username": "Test_User", "password": " example "}
REMEMBER = {**USER, "remember_me": True}


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 1, 1, 0, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


@pytest.fixture
def anyio_backend():
    return "asyncio"


pytestmark = pytest.mark.anyio


@asynccontextmanager
async def browser(app, *, cookies=None, headers=None):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=ORIGIN, cookies=cookies,
        headers=WRITE if headers is None else headers,
    ) as client:
        yield client


@pytest.fixture
async def setup(tmp_path):
    clock = Clock()
    app = initialized_app(tmp_path / "agent.sqlite3", clock=clock)
    async with app.router.lifespan_context(app):
        async with browser(app) as client:
            yield app, client, clock


async def register(client, **overrides):
    r = await client.post("/auth/register", json={**USER, **overrides})
    assert r.status_code == 201, r.text
    return r.json()


async def remembered(client):
    await register(client)
    response = await client.post("/auth/login", json=REMEMBER)
    assert response.status_code == 200
    return dict(client.cookies)


async def test_public_and_private_contract(setup):
    app, c, _ = setup
    assert (await c.get("/health")).json() == {"status": "ok"}
    assert (await c.get("/")).status_code == 200
    assert (await c.get("/auth/me")).status_code == 401
    assert (await c.patch("/auth/me", json={"display_name": "访客"})).status_code == 401
    assert (await c.post("/auth/restore")).status_code == 401
    assert (await c.get("/docs")).status_code == 404
    account = await register(c, username=" admin ")
    assert set(account) == {"user_id", "username", "display_name", "role"}
    assert account["username"] == account["display_name"] == "admin"
    assert account["role"] == "user"
    assert "pl_remember" not in c.cookies
    assert "no-store" in (await c.get("/auth/me")).headers["cache-control"]
    with app.state.auth.database.connection() as db:
        user = db.execute("SELECT * FROM users").fetchone()
        row = db.execute("SELECT * FROM auth_sessions").fetchone()
        assert user["password_hash"].startswith("$argon2id$")
        assert row["token_hash"] != c.cookies["pl_session"]
        assert row["remember_token_hash"] is None
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1


@pytest.mark.parametrize("username", ["ab", "a"*25, "User-One", "王同学", "A B", "１２３"])
async def test_invalid_names(setup, username):
    _, c, _ = setup
    r = await c.post("/auth/register", json={**USER, "username": username})
    assert r.status_code == 422
    assert USER["password"] not in r.text


@pytest.mark.parametrize("length,expected", [(5, 422), (6, 201), (20, 201), (21, 422)])
async def test_password_boundaries(setup, length, expected):
    _, c, _ = setup
    password = "文" * length
    response = await c.post("/auth/register", json={**USER, "password": password})
    assert response.status_code == expected and password not in response.text


async def test_same_origin_and_strict_fields(setup):
    app, c, _ = setup
    for headers in [{}, {"Origin": ORIGIN}, {**WRITE, "Origin": "http://127.0.0.1:18190"}]:
        async with browser(app, headers=headers) as other:
            assert (await other.post("/auth/register", json=USER)).status_code == 403
            assert (await other.post("/auth/logout")).status_code == 403
    for field in ["role", "user_id", "status", "remember_me"]:
        response = await c.post("/auth/register", json={**USER, field: "admin"})
        assert response.status_code == 422 and USER["password"] not in response.text
    old = await register(c)
    assert (await c.get("/auth/me?user_id=other")).status_code == 422
    assert (await c.post("/auth/logout", json={"user_id": "other"})).status_code == 422
    assert (await c.post("/auth/login", json={**USER, "remember_me": "false"})).status_code == 422
    for field in ["username", "user_id", "role", "status"]:
        response = await c.patch("/auth/me", json={"display_name": "changed", field: "admin"})
        assert response.status_code == 422
    assert (await c.get("/auth/me")).json() == old


async def test_profile_isolation_and_account_switch(setup):
    app, c, _ = setup
    one = await register(c)
    first_token = dict(c.cookies)
    assert (await c.patch("/auth/me", json={"display_name": " 天宇 "})).json()["display_name"] == "天宇"
    assert (await c.patch("/auth/me", json={"display_name": "  "})).status_code == 422
    second = await register(c, username="second")
    assert second["user_id"] != one["user_id"]
    async with browser(app, cookies=first_token) as stale:
        assert (await stale.get("/auth/me")).status_code == 401
    async with browser(app) as other:
        r = await other.post("/auth/login", json={**USER, "username": "TEST_user"})
        assert r.json() == {**one, "display_name": "天宇"}
        assert (await c.get("/auth/me")).json() == second


async def test_case_insensitive_concurrent_registration(setup):
    app, c, _ = setup
    async with browser(app) as other:
        results = await asyncio.gather(
            c.post("/auth/register", json=USER),
            other.post("/auth/register", json={**USER, "username": "TEST_USER"}),
        )
    assert sorted(r.status_code for r in results) == [201, 409]
    with app.state.auth.database.connection() as db:
        assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 1


async def test_bad_login_and_rate_limit(setup):
    _, c, _ = setup
    await register(c)
    r = await c.post("/auth/login", json={**USER, "username": "missing"})
    for _ in range(8):
        bad = await c.post("/auth/login", json={**USER, "password": USER["password"].strip()})
        assert r.status_code == bad.status_code == 401
        assert r.json() == bad.json()
    assert (await c.post("/auth/login", json=USER)).status_code == 429


async def test_idle_and_absolute_timeout(setup):
    _, c, clock = setup
    await register(c)
    clock.advance(minutes=90)
    assert (await c.get("/auth/me")).status_code == 200
    clock.advance(minutes=30)
    assert (await c.get("/auth/me")).status_code == 401
    assert (await c.post("/auth/restore")).status_code == 401
    assert (await c.post("/auth/login", json=USER)).status_code == 200
    for i in range(11):
        clock.advance(hours=1)
        assert (await c.patch("/auth/me", json={"display_name": f"昵称{i}"})).status_code == 200
    clock.advance(hours=1)
    assert (await c.get("/auth/me")).status_code == 401


async def test_remember_rotation_absolute_deadline(setup):
    app, c, clock = setup
    old = await remembered(c)
    assert (await c.post("/auth/restore")).status_code == 409
    c.cookies.delete("pl_session")
    assert (await c.get("/auth/me")).status_code == 401
    r = await c.post("/auth/restore")
    assert r.status_code == 200
    assert all(old[key] != c.cookies[key] for key in old)
    async with browser(app, cookies=old) as stale:
        assert (await stale.get("/auth/me")).status_code == 401
        assert (await stale.post("/auth/restore")).status_code == 401
    clock.advance(days=6, hours=23, minutes=50)
    r = await c.post("/auth/restore")
    assert r.status_code == 200
    session, remember = r.headers.get_list("set-cookie")
    assert "Max-Age" not in session and "Path=/" in session
    assert "Max-Age=600" in remember and "Path=/auth" in remember
    assert all("HttpOnly" in h and "SameSite=lax" in h and "Domain=" not in h for h in [session, remember])
    clock.advance(minutes=10)
    assert (await c.get("/auth/me")).status_code == 401
    assert (await c.post("/auth/restore")).status_code == 401


async def test_only_one_restore_and_racing_logout(setup):
    app, c, clock = setup
    old = await remembered(c)
    clock.advance(hours=3)
    async with browser(app, cookies=old) as other, browser(app, cookies=old) as delayed:
        results = await asyncio.gather(c.post("/auth/restore"), other.post("/auth/restore"))
        assert sorted(r.status_code for r in results) == [200, 401]
        winner = (c, other)[results[0].status_code != 200]
        assert (await winner.get("/auth/me")).status_code == 200
        # 退出请求发出时持有旧 Cookie，模拟它在恢复事务之后才得到写锁。
        assert (await delayed.post("/auth/logout")).status_code == 204
        assert (await winner.get("/auth/me")).status_code == 401
        assert (await winner.post("/auth/restore")).status_code == 401


async def test_logout_expired_only_this_device(setup):
    app, c, clock = setup
    old = await remembered(c)
    clock.advance(hours=4)
    c.cookies.delete("pl_session")
    async with browser(app) as other:
        await other.post("/auth/login", json=REMEMBER)
        for _ in range(2):
            assert (await c.post("/auth/logout")).status_code == 204
        assert not c.cookies
        async with browser(app, cookies=old) as stale:
            assert (await stale.post("/auth/restore")).status_code == 401
        assert (await other.get("/auth/me")).status_code == 200


async def test_password_change_revokes_all_devices(setup):
    app, c, _ = setup
    await remembered(c)
    async with browser(app) as other:
        await other.post("/auth/login", json=REMEMBER)
        change = {"old_password": USER["password"], "new_password": "new-secret"}
        for size, status in [(5, 422), (21, 422)]:
            assert (await c.post("/auth/change-password", json={**change, "new_password": "x"*size})).status_code == status
        assert (await c.post("/auth/change-password", json={**change, "old_password": "not-it"})).status_code == 400
        assert (await c.post("/auth/change-password", json=change)).status_code == 204
        assert (await c.get("/auth/me")).status_code == 401
        assert (await other.get("/auth/me")).status_code == 401
        assert (await other.post("/auth/restore")).status_code == 401
        assert (await c.post("/auth/login", json=USER)).status_code == 401
        assert (await c.post("/auth/login", json={**USER, "password": "new-secret"})).status_code == 200


async def test_role_and_status_changes_invalidate_old_sessions(setup):
    app, c, _ = setup
    await remembered(c)
    with app.state.auth.database.connection(write=True) as db:
        db.execute("UPDATE users SET role='admin'")
    assert (await c.get("/auth/me")).status_code == 401
    assert (await c.post("/auth/login", json=REMEMBER)).json()["role"] == "admin"
    with app.state.auth.database.connection(write=True) as db:
        db.execute("UPDATE users SET status='disabled'")
    assert (await c.post("/auth/login", json=USER)).status_code == 401
    with app.state.auth.database.connection(write=True) as db:
        db.execute("UPDATE users SET status='active'")
    assert (await c.get("/auth/me")).status_code == 401
    assert (await c.post("/auth/restore")).status_code == 401


async def test_restart_persists_account_and_session(tmp_path):
    path = tmp_path / "persist.sqlite3"
    first = initialized_app(path)
    async with first.router.lifespan_context(first), browser(first) as c:
        who = await register(c)
        cookies = dict(c.cookies)
    second = initialized_app(path)
    async with second.router.lifespan_context(second), browser(second, cookies=cookies) as c:
        assert (await c.get("/auth/me")).json() == who
        assert (await c.post("/auth/logout")).status_code == 204
        assert (await c.post("/auth/login", json=USER)).json() == who


async def test_password_login_without_remember_clears_both_old_tokens(setup):
    app, c, _ = setup
    old = await remembered(c)
    assert (await c.post("/auth/login", json=USER)).status_code == 200
    assert set(c.cookies) == {"pl_session"}
    async with browser(app, cookies=old) as stale:
        assert (await stale.get("/auth/me")).status_code == 401
        assert (await stale.post("/auth/restore")).status_code == 401


async def test_configured_https_cookie_flags(tmp_path):
    base = "https://paperlens.test"
    app = initialized_app(tmp_path / "secure.sqlite3", origin=base)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        base_url=base, transport=httpx.ASGITransport(app=app), headers={**WRITE, "Origin": base}
    ) as c:
        await remembered(c)
        assert all(cookie.secure for cookie in c.cookies.jar)
