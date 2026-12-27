"""负责账号和设备登录的生命周期。业务请求只认普通凭证，自动登录凭证仅可轮换或撤销。"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.db.database import Database
from app.db.models.agent import AuthSession, User
from app.accounts.schemas import Account
from app.accounts.security import digest, hash_password, matches, new_token

IDLE = timedelta(hours=2)
LIFETIME = timedelta(hours=12)
REMEMBER = timedelta(days=7)


def stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def utcnow() -> datetime:
    return datetime.now(UTC)


class AuthError(Exception):
    def __init__(self, status: int = 401, detail: str = "登录已失效，请重新登录"):
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass(frozen=True, repr=False)
class Cookies:
    session: str | None = None
    remember: str | None = None


@dataclass(frozen=True, repr=False)
class Grant:
    account: Account
    cookies: Cookies
    remember_seconds: int = 0


@dataclass(frozen=True)
class Identity:
    account: Account
    auth_session_id: str


# 只投影公开字段，避免密码摘要或 ORM 对象离开事务。
_PUBLIC = (User.user_id, User.username, User.display_name, User.role)
_ACTIVE = (
    select(*_PUBLIC, AuthSession.auth_session_id)
    .join(AuthSession, AuthSession.user_id == User.user_id)
    .where(User.status == "active", AuthSession.revoked_at.is_(None))
)


def _revoke(db: Session, cookies: Cookies, now: datetime) -> None:
    # 空凭证不能生成 IS NULL 条件，否则会误撤销其他设备的会话。
    token, remember = digest(cookies.session), digest(cookies.remember)
    conditions = []
    if token:
        conditions.append(AuthSession.token_hash == token)
    if remember:
        # 并发恢复先提交时，退出仍可凭上一个摘要撤销同一行。旧摘要绝不参与认证。
        conditions.extend([AuthSession.remember_token_hash == remember,
                           AuthSession.previous_remember_hash == remember])
    if conditions:
        db.execute(update(AuthSession).where(
            AuthSession.revoked_at.is_(None), or_(*conditions)
        ).values(revoked_at=stamp(now)))


def _current(db: Session, session: str | None, now: datetime) -> Identity:
    token = digest(session)
    if not token:
        raise AuthError()
    row = db.execute(_ACTIVE.where(
        AuthSession.token_hash == token,
        AuthSession.expires_at > stamp(now),
        AuthSession.last_seen_at > stamp(now - IDLE),
    )).mappings().one_or_none()
    if row is None:
        raise AuthError()
    return Identity(Account.model_validate(row), row["auth_session_id"])


def _touch(db: Session, identity: Identity, now: datetime) -> None:
    db.execute(update(AuthSession).where(
        AuthSession.auth_session_id == identity.auth_session_id
    ).values(last_seen_at=stamp(now)))


def _issue(db: Session, user_id: str, old: Cookies, remember: bool, now: datetime) -> Grant:
    _revoke(db, old, now)
    tokens = Cookies(new_token(), new_token() if remember else None)
    db.add(AuthSession(
        auth_session_id=str(uuid4()), user_id=user_id, token_hash=digest(tokens.session),
        remember_token_hash=digest(tokens.remember), created_at=stamp(now), last_seen_at=stamp(now),
        expires_at=stamp(now + LIFETIME), remember_expires_at=stamp(now + REMEMBER) if remember else None,
    ))
    row = db.execute(select(*_PUBLIC).where(User.user_id == user_id)).mappings().one()
    return Grant(Account.model_validate(row), tokens, int(REMEMBER.total_seconds()) if remember else 0)


class AuthService:
    def __init__(self, database: Database, clock: Callable[[], datetime] = utcnow):
        self.database = database
        self.clock = clock

    def register(self, username: str, password: str, old: Cookies) -> Grant:
        encoded = hash_password(password)
        user_id = str(uuid4())
        with self.database.session(write=True) as db:
            now = self.clock()
            inserted = db.execute(insert(User).values(
                user_id=user_id, username=username, display_name=username, password_hash=encoded,
                created_at=stamp(now), updated_at=stamp(now),
            ).on_conflict_do_nothing(index_elements=[User.username_key]))
            if not inserted.rowcount:
                raise AuthError(409, "用户名已被使用")
            return _issue(db, user_id, old, False, now)

    def login(self, username: str, password: str, old: Cookies, remember: bool) -> Grant:
        with self.database.session() as db:
            row = db.execute(select(User.user_id, User.password_hash, User.status).where(
                User.username_key == username.lower()
            )).one_or_none()
        verified = matches(row.password_hash if row else None, password)
        if row is None or not verified or row.status != "active":
            raise AuthError(401, "用户名或密码错误")
        # 哈希校验在事务外执行，真正签发前复核，避免并发改密后旧密码仍能登录。
        with self.database.session(write=True) as db:
            valid = db.scalar(select(User.user_id).where(
                User.user_id == row.user_id, User.password_hash == row.password_hash, User.status == "active"
            ))
            if not valid:
                raise AuthError(401, "用户名或密码错误")
            return _issue(db, row.user_id, old, remember, self.clock())

    def current(self, session: str | None, *, touch: bool = False) -> Identity:
        """后台检查和页面状态查询不刷新闲置计时。"""
        with self.database.session(write=touch) as db:
            now = self.clock()
            identity = _current(db, session, now)
            if touch:
                _touch(db, identity, now)
            return identity

    def restore(self, old: Cookies) -> Grant:
        remember = digest(old.remember)
        if not remember:
            raise AuthError()
        with self.database.session(write=True) as db:
            now = self.clock()
            row = db.execute(_ACTIVE.add_columns(AuthSession.remember_expires_at).where(
                AuthSession.remember_token_hash == remember, AuthSession.remember_expires_at > stamp(now),
            )).mappings().one_or_none()
            if row is None:
                raise AuthError()
            # 即使浏览器带了两套不匹配的 Cookie，也不覆盖当前仍有效的身份。
            try:
                _current(db, old.session, now)
            except AuthError:
                pass
            else:
                raise AuthError(409, "普通登录仍有效，请刷新账号信息")
            deadline = datetime.fromisoformat(row["remember_expires_at"])
            tokens = Cookies(new_token(), new_token())
            changed = db.execute(update(AuthSession).where(
                AuthSession.auth_session_id == row["auth_session_id"],
                AuthSession.remember_token_hash == remember, AuthSession.revoked_at.is_(None),
            ).values(
                token_hash=digest(tokens.session), previous_remember_hash=AuthSession.remember_token_hash,
                remember_token_hash=digest(tokens.remember), last_seen_at=stamp(now),
                expires_at=stamp(min(deadline, now + LIFETIME)),
            ))
            if changed.rowcount != 1:
                raise AuthError()
            return Grant(Account.model_validate(row), tokens, int((deadline - now).total_seconds()))

    def logout(self, old: Cookies) -> None:
        with self.database.session(write=True) as db:
            _revoke(db, old, self.clock())

    def rename(self, session: str | None, name: str) -> Account:
        with self.database.session(write=True) as db:
            now = self.clock()
            identity = _current(db, session, now)
            db.execute(update(User).where(User.user_id == identity.account.user_id).values(
                display_name=name, updated_at=stamp(now)
            ))
            _touch(db, identity, now)
            return identity.account.model_copy(update={"display_name": name})

    def change_password(self, session: str | None, old_password: str, new_password: str) -> None:
        with self.database.session() as db:
            user_id = _current(db, session, self.clock()).account.user_id
            old_hash = db.scalar(select(User.password_hash).where(User.user_id == user_id))
        if not matches(old_hash, old_password):
            raise AuthError(400, "原密码错误")
        new_hash = hash_password(new_password)
        with self.database.session(write=True) as db:
            now = self.clock()
            identity = _current(db, session, now)
            # users 的触发器在同一事务里撤销所有设备的普通登录和自动登录。
            changed = db.execute(update(User).where(
                User.user_id == identity.account.user_id, User.password_hash == old_hash
            ).values(password_hash=new_hash, updated_at=stamp(now)))
            if changed.rowcount != 1:
                raise AuthError()
