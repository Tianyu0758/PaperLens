"""PaperLens 2.0 同源入口。校验浏览器来源、签发 Cookie，并向私有路由提供已验证的身份。"""

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.accounts.auth import AuthError, AuthService, Cookies, Grant, Identity, utcnow
from app.files.artifacts import Artifacts, artifact_router
from app.chat.chat_routes import chat_router
from app.chat.chat_service import ChatService
from app.chat.chat_store import ChatStore
from app.db.database import Database
from app.llm.key_store import KeyStore, default_key_path
from app.llm.model_configs import ModelConfigs
from app.llm.model_routes import model_router
from app.chat.model_switches import SwitchService
from app.files.trash import Trash
from app.files.storage_routes import storage_router
from app.files.offline import role_lock
from app.tasks.streams import enabled as queue_enabled
from app.files.trash_routes import trash_router
from app.rag.paper_routes import RagClient, paper_router
from .rag.service import PaperService
from .rag.settings import RagSettings
from app.accounts.schemas import Account, ChangePassword, Login, Profile, Register
from app.accounts.security import RateLimiter

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "app" / "static"
DEFAULT_ORIGIN = "http://127.0.0.1:18191"


def cookies(request: Request) -> Cookies:
    return Cookies(request.cookies.get("pl_session"), request.cookies.get("pl_remember"))


def get_current_user(request: Request) -> Identity:
    """私有接口共用这个依赖，用户身份始终来自服务器的登录记录。"""
    return request.app.state.auth.current(cookies(request).session)


def require_admin(identity: Identity = Depends(get_current_user)) -> Identity:
    if identity.account.role != "admin":
        raise HTTPException(403, "需要管理员权限")
    return identity


def create_app(db_path: Path | None = None, *, key_path: Path | None = None, origin: str = DEFAULT_ORIGIN,
               clock: Callable[[], datetime] = utcnow, rag_settings: RagSettings | None = None,
               qa_queue: bool = False, rag_queue: bool = False, observations=None) -> FastAPI:
    origin = origin.rstrip("/")
    parsed = urlsplit(origin)
    if (not parsed.hostname or parsed.username is not None or parsed.path or parsed.query
            or parsed.fragment or parsed.scheme not in {"http", "https"}):
        raise ValueError("请配置完整的工作台来源地址，不能包含路径或凭证")
    secure = parsed.scheme == "https"
    if not secure and parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("仅本机调试允许 HTTP")
    database = Database(db_path or ROOT / "data" / "agent.sqlite3")
    auth = AuthService(database, clock)
    if key_path is None:
        key_path = default_key_path() if db_path is None else db_path.parent / "secrets" / "model-v1.key"
    configs = ModelConfigs(database, KeyStore(key_path), clock)
    storage = ROOT / "storage" if db_path is None else db_path.parent / "storage"
    rag_path = database.path.with_name("rag.sqlite3")
    if rag_path.resolve() == database.path.resolve():
        raise ValueError("Agent 与 RAG 需要独立数据库")
    rag = RagClient(PaperService(rag_path, storage, rag_settings or RagSettings()))
    store = ChatStore(database, clock, managed_modes=("qa", "agent") if qa_queue else ())
    files = Artifacts(store, storage)
    rag.service.store.space = files.space
    rag.service.store.managed = rag_queue
    chat = ChatService(store, rag, configs, files, observations=observations)
    switches = SwitchService(chat)
    trash = Trash(chat)
    limits = RateLimiter()

    def recover():
        # 两个库都可用后才恢复业务，结构变更只在独立的迁移命令中执行。
        database.check_version()
        rag.service.store.db.check_version()
        files.space.recover(files.replay)
        chat.store.interrupt_active()
        switches.store.recover()
        trash.cleanup.recover(sweep=False)
        rag.service.start(chat.store.busy)

    @asynccontextmanager
    async def lifespan(api: FastAPI):
        # 缺库时沿用原有只读检查，不创建空库或锁文件。
        if (database.path.parent / "restore.pending").exists():
            raise RuntimeError("恢复未完成，请检查副本，不能启动服务。")
        if not database.path.is_file():
            database.check_version()
        with role_lock(database.path, "api"):
            async with running(api):
                yield

    @asynccontextmanager
    async def running(_: FastAPI):
        try:
            await asyncio.to_thread(recover)
            schedulers = []
            if qa_queue:
                from app.tasks.scheduler import Scheduler, ResearchScheduler
                schedulers.extend((Scheduler(chat), ResearchScheduler(chat)))
            if rag_queue:
                from app.tasks.rag_queue import RagScheduler
                schedulers.extend(RagScheduler(chat, kind) for kind in ("ingest", "embed"))
            stop = asyncio.Event()
            sweeper = asyncio.create_task(trash.cleanup.hourly(stop))
            dispatchers = [asyncio.create_task(chat.dispatch_waiters())]
            dispatchers.extend(asyncio.create_task(scheduler.run()) for scheduler in schedulers)
            try:
                yield
            finally:
                stop.set()
                for task in dispatchers:
                    task.cancel()
                await asyncio.gather(*dispatchers, return_exceptions=True)
                await sweeper
                await chat.close()
        finally:
            try:
                await asyncio.to_thread(rag.service.close)
            finally:
                rag.service.store.db.close()
                database.close()

    api = FastAPI(title="PaperLens", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    api.state.auth = auth
    api.state.configs = configs
    api.state.rag = rag
    api.state.chat = chat
    api.state.switches = switches
    api.state.trash = trash
    api.state.artifacts = files
    private = APIRouter(dependencies=[Depends(get_current_user)])

    @api.exception_handler(AuthError)
    async def auth_error(_: Request, exc: AuthError):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status)

    @api.exception_handler(RequestValidationError)
    async def invalid_input(_: Request, exc: RequestValidationError):
        # FastAPI 的原始错误可能包含密码、未知字段及完整请求体。
        return JSONResponse({"detail": "请检查输入格式和允许的字段"}, status_code=422)

    @api.middleware("http")
    async def browser_request(request: Request, call_next):
        write = request.method not in {"GET", "HEAD", "OPTIONS"}
        if request.headers.get("host", "").lower() != parsed.netloc.lower():
            return JSONResponse({"detail": "工作台地址不匹配"}, status_code=400)
        if write and (request.headers.get("origin") != origin
                      or request.headers.get("x-paperlens-request") != "1"):
            return JSONResponse({"detail": "请求来源校验失败"}, status_code=403)
        if "user_id" in request.query_params:
            return JSONResponse({"detail": "不接受客户端身份参数"}, status_code=422)
        if request.url.path in {"/auth/logout", "/auth/restore"} and await request.body() not in (b"", b"{}"):
            return JSONResponse({"detail": "该操作不接受额外字段"}, status_code=422)
        result = await call_next(request)
        result.headers["Cache-Control"] = "no-store"
        result.headers["X-Content-Type-Options"] = "nosniff"
        result.headers.setdefault("Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'; object-src 'none'; "
            "form-action 'self'; base-uri 'none'; img-src 'self' data:"
        )
        return result

    def throttle(request: Request, action: str, name: str = "") -> None:
        ip = request.client.host if request.client else "unknown"
        maximum = {"register": 10, "login": 30, "password": 15, "restore": 30}[action]
        if not limits.allow((action + ":ip", ip), maximum) or (
            name and not limits.allow((action + ":account", name.lower()), 8)
        ):
            raise HTTPException(429, "操作过于频繁，请稍后再试", headers={"Retry-After": "60"})

    def clear(response: Response, *, both: bool = True) -> None:
        if both:
            response.delete_cookie("pl_session", path="/", secure=secure, httponly=True, samesite="lax")
        response.delete_cookie("pl_remember", path="/auth", secure=secure, httponly=True, samesite="lax")

    def authorize(response: Response, grant: Grant) -> Account:
        response.set_cookie("pl_session", grant.cookies.session, path="/", secure=secure,
                            httponly=True, samesite="lax")
        if grant.cookies.remember:
            response.set_cookie("pl_remember", grant.cookies.remember, path="/auth",
                                max_age=grant.remember_seconds, secure=secure, httponly=True, samesite="lax")
        else:
            clear(response, both=False)
        return grant.account

    @api.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @api.get("/health")
    def health():
        return {"status": "ok"}

    @api.post("/auth/register", status_code=201)
    def register(data: Register, request: Request, response: Response) -> Account:
        throttle(request, "register", data.username)
        return authorize(response, auth.register(data.username, data.password, cookies(request)))

    @api.post("/auth/login")
    def login(data: Login, request: Request, response: Response) -> Account:
        throttle(request, "login", data.username)
        return authorize(response, auth.login(data.username, data.password, cookies(request), data.remember_me))

    @api.post("/auth/restore")
    def restore(request: Request, response: Response) -> Account:
        throttle(request, "restore")
        return authorize(response, auth.restore(cookies(request)))

    @api.post("/auth/logout", status_code=204)
    def logout(request: Request) -> Response:
        auth.logout(cookies(request))
        response = Response(status_code=204)
        clear(response)
        return response

    @private.get("/auth/me")
    def me(identity: Identity = Depends(get_current_user)) -> Account:
        return identity.account

    @private.patch("/auth/me")
    def rename(data: Profile, request: Request) -> Account:
        return auth.rename(cookies(request).session, data.display_name)

    @private.post("/auth/change-password", status_code=204)
    def change_password(data: ChangePassword, request: Request,
                        identity: Identity = Depends(get_current_user)) -> Response:
        throttle(request, "password", identity.account.user_id)
        auth.change_password(cookies(request).session, data.old_password, data.new_password)
        response = Response(status_code=204)
        clear(response)
        return response

    private.include_router(model_router(configs, limits))
    private.include_router(paper_router(rag))
    private.include_router(chat_router(chat, switches))
    private.include_router(storage_router(trash, get_current_user))
    private.include_router(artifact_router(files))
    private.include_router(trash_router(trash))
    api.include_router(private)
    api.mount("/assets", StaticFiles(directory=STATIC), name="assets")
    return api


app = create_app(rag_settings=RagSettings.from_env(), qa_queue=queue_enabled(),
                 rag_queue=queue_enabled("PAPERLENS_RAG_QUEUE"))
