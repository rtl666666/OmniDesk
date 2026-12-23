"""Directory backed by the application's shared MySQL engine."""

import hashlib
import json
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

Group = Annotated[str, Field(pattern=r"^[\w-]{1,48}$")]
Role = Literal["buyer", "support", "admin"]
router = APIRouter()
bearer = HTTPBearer(auto_error=False)


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: Group
    password: SecretStr = Field(min_length=10, max_length=256)


class Changes(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Role | None = None
    groups: list[Group] | None = Field(default=None, max_length=64)
    active: bool | None = None

    @field_validator("groups")
    @classmethod
    def validate_groups(cls, groups):
        if groups and {"admin", "buyer", "support", "employee", "public"}.intersection(groups):
            raise ValueError("内置角色不能用作知识范围")
        return groups


class NewUser(Credentials, Changes):
    pass


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def derive(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600000)


@dataclass(frozen=True)
class Identity:
    username: str
    role: Role
    groups: tuple[str, ...]
    revision: int
    directory: object = field(repr=False)
    session: str = field(repr=False)

    @property
    def namespace(self):
        return digest(f"{self.username}:{self.revision}")

    def check(self):
        if self.directory.resolve(self.session) != self:
            raise HTTPException(403, "权限已变更，请重新提交")
        return self


class Directory:
    def __init__(self, engine: Engine):
        self.engine = engine
        with self.connect() as db:
            if not db.exec_driver_sql("SELECT 1 FROM users LIMIT 1").first():
                legacy = Path(os.getenv("OMNIDESK_AUTH_DB") or "data/auth/users.sqlite3")
                if any(p.is_file() and p.stat().st_size for p in (legacy, Path("/legacy/users.sqlite3"))):
                    raise RuntimeError("检测到旧账号库，请先按 README 迁移到空 MySQL 库")
                password = os.getenv("OMNIDESK_ADMIN_PASSWORD", "")
                if not 10 <= len(password) <= 256:
                    raise RuntimeError("首次启动需设置 OMNIDESK_ADMIN_PASSWORD（10 至 256 字符）")
                # Simultaneous first starts must never reset an existing account.
                try:
                    self.insert(db, NewUser(username="admin", password=password, role="admin"))
                except IntegrityError as exc:
                    if exc.orig.args[0] != 1062:
                        raise

    def connect(self):
        return self.engine.begin()

    @staticmethod
    def insert(db, user):
        salt = secrets.token_bytes(16)
        db.exec_driver_sql(
            "INSERT INTO users(username,salt,verifier,role,groups_json,active,revision) VALUES(%s,%s,%s,%s,%s,%s,1)",
            (
                user.username,
                salt,
                derive(user.password.get_secret_value(), salt),
                user.role or "buyer",
                json.dumps(user.groups or []),
                user.active is not False,
            ),
        )

    def login(self, body):
        with self.connect() as db:
            row = (
                db.exec_driver_sql("SELECT * FROM users WHERE username=%s", (body.username,))
                .mappings()
                .first()
            )
        value = derive(body.password.get_secret_value(), row["salt"] if row else bytes(16))
        if not row or not row["active"] or not secrets.compare_digest(value, row["verifier"]):
            raise HTTPException(401, "登录失败")
        with self.connect() as db:
            token = secrets.token_urlsafe(32)
            db.exec_driver_sql("DELETE FROM sessions WHERE expires<=%s", (time.time(),))
            db.exec_driver_sql(
                "SELECT username FROM users WHERE username=%s FOR UPDATE", (body.username,)
            ).first()
            inserted = db.exec_driver_sql(
                """INSERT INTO sessions
                SELECT %s,username,%s FROM users WHERE username=%s AND revision=%s AND active=1""",
                (digest(token), time.time() + 28800, body.username, row["revision"]),
            )
            if not inserted.rowcount:
                raise HTTPException(401, "权限已变化，请重新登录")
            return {"access_token": token, "token_type": "bearer", "expires_in": 28800}

    def resolve(self, session):
        with self.connect() as db:
            return self._resolve(db, session)

    def _resolve(self, db, session):
        row = (
            db.exec_driver_sql(
                """SELECT u.* FROM users u JOIN sessions s USING(username)
                WHERE s.id=%s AND s.expires>%s AND u.active=1""",
                (session, time.time()),
            )
            .mappings()
            .first()
        )
        if not row:
            raise HTTPException(401, "请重新登录")
        return Identity(
            row["username"],
            "buyer" if row["role"] == "employee" else row["role"],
            tuple(json.loads(row["groups_json"])),
            row["revision"],
            self,
            session,
        )

    def save(self, actor, name, body):
        if (
            actor.username == name
            and not isinstance(body, NewUser)
            and (body.groups is not None or body.role is not None)
        ):
            raise HTTPException(403, "不能自行授予角色或知识组")
        delta = body.model_dump(exclude_none=True, exclude={"password", "username"})
        if not isinstance(body, NewUser) and not delta:
            raise HTTPException(422, "请填写变更项")
        with self.connect() as db:
            # Serialize changes affecting the last active administrator.
            db.exec_driver_sql(
                "SELECT username FROM users WHERE active=1 AND role='admin' FOR UPDATE"
            ).all()
            if self._resolve(db, actor.session) != actor:
                raise HTTPException(403, "权限已变更，请重新提交")
            if isinstance(body, NewUser):
                try:
                    self.insert(db, body)
                except IntegrityError as exc:
                    if exc.orig.args[0] != 1062:
                        raise
                    raise HTTPException(409, "用户已存在")
            else:
                row = (
                    db.exec_driver_sql("SELECT * FROM users WHERE username=%s", (name,)).mappings().first()
                )
                if not row:
                    raise HTTPException(404, "用户不存在")
                role = delta.get("role", row["role"])
                active = delta.get("active", row["active"])
                groups = delta.get("groups", json.loads(row["groups_json"]))
                db.exec_driver_sql(
                    """UPDATE users SET role=%s,active=%s,groups_json=%s,revision=revision+1
                    WHERE username=%s""",
                    (role, active, json.dumps(groups), name),
                )
                if (
                    not db.exec_driver_sql("SELECT 1 FROM users WHERE active=1 AND role='admin'")
                    .mappings()
                    .first()
                ):
                    raise HTTPException(409, "至少保留一名可用管理员")
                if not active or role != row["role"]:
                    db.exec_driver_sql("DELETE FROM sessions WHERE username=%s", (name,))
            db.exec_driver_sql(
                "INSERT INTO audit(ts,actor,subject,changes) VALUES(%s,%s,%s,%s)",
                (time.time(), actor.username, name, json.dumps(delta)),
            )
        return {"updated": name}


def current(request: Request, auth: HTTPAuthorizationCredentials = Depends(bearer)):
    if auth is None:
        raise HTTPException(401, "请先登录")
    actor = request.app.state.directory.resolve(digest(auth.credentials))
    from core.runtime import trace_owner
    from security.guards import block, window

    trace_owner.set(actor.username)
    if request.url.path in (
        "/chat",
        "/chat/stream",
        "/search",
        "/mcp",
        "/images",
        "/confirm",
        "/knowledge/upload",
    ):
        heavy = request.url.path in ("/images", "/knowledge/upload")
        if not window.admit((actor.username, "upload" if heavy else "requests"), 15 if heavy else 120):
            block("rate_limit", 429)
    return actor


def admin(user: Identity = Depends(current)):
    if user.role != "admin":
        raise HTTPException(403, "需要管理员权限")
    return user


@router.post("/auth/login")
def login(request: Request, body: Credentials):
    from security.guards import block, window

    host = request.client.host if request.client else "local"
    if not window.admit(("login", host), 60) or not window.admit(("account", host, body.username), 12):
        block("login_limit", 429)
    return request.app.state.directory.login(body)


@router.post("/auth/logout")
def logout(user: Identity = Depends(current)):
    with user.directory.connect() as db:
        db.exec_driver_sql("DELETE FROM sessions WHERE id=%s", (user.session,))
    return {"logged_out": True}


@router.get("/auth/me")
def me(user: Identity = Depends(current)):
    return dict(username=user.username, role=user.role, groups=user.groups, revision=user.revision)


@router.post("/admin/users")
def create_user(body: NewUser, actor: Identity = Depends(admin)):
    if actor.username != os.getenv("OMNIDESK_ACCESS_OWNER", "admin"):
        raise HTTPException(403, "需要授权管理员")
    return actor.directory.save(actor, body.username, body)


@router.patch("/admin/users/{username}")
def update_user(username: str, body: Changes, actor: Identity = Depends(admin)):
    if actor.username != os.getenv("OMNIDESK_ACCESS_OWNER", "admin"):
        raise HTTPException(403, "需要授权管理员")
    return actor.directory.save(actor, username, body)
