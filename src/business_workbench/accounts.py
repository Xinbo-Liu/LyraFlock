"""保存独立账号、浏览器会话、个人选择和操作主体关联。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, TypeVar

from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task
from agent_contracts.foundation.references import is_wire_safe_reference
from agent_contracts.knowledge.primitives import require_uuidv7_v1
from app.infrastructure.postgres import PostgresDatabase, PostgresRow, PostgresTransaction
from app.infrastructure.postgres.schema import ddl_fingerprint
from business_workbench.account_audit import AUDIT_DDL, RETENTION_US, AccountAuditEntry, append_account_audit
from business_workbench.account_contracts import AccountRole, workbench_username_valid_v1
from business_workbench.storage_time import microseconds_timestamp, timestamp_microseconds

_T = TypeVar("_T")


def _utc_timestamp() -> float:
    """先采样合同使用的微秒 UTC，再转数据库秒数，避免 Windows 浮点舍入生成未来快照。"""

    return datetime.now(UTC).timestamp()


SESSION_IDLE_SECONDS = 30 * 60
SESSION_MAX_SECONDS = 8 * 60 * 60
SESSION_COOKIE = "__Host-lyraflock-workbench"
CSRF_HEADER = "X-Workbench-CSRF"
_ACCOUNT_STORAGE_VERSION = 3
MCP_PREFERENCE_DDL = """CREATE TABLE mcp_preference (
    account_ref TEXT COLLATE "C" NOT NULL REFERENCES account(account_ref),
    organization_context_ref TEXT COLLATE "C" NOT NULL, plugin_id TEXT COLLATE "C" NOT NULL,
    PRIMARY KEY(account_ref,organization_context_ref,plugin_id)
)"""
POSTGRES_DDL: tuple[str, ...] = (
    """CREATE TABLE account (
        account_ref TEXT COLLATE "C" PRIMARY KEY, username TEXT COLLATE "C" NOT NULL UNIQUE,
        organization_context_ref TEXT COLLATE "C" NOT NULL, department_ref TEXT COLLATE "C" NOT NULL,
        role TEXT COLLATE "C" NOT NULL CHECK(role IN ('platform_admin','organization_admin','member')),
        enabled SMALLINT NOT NULL CHECK(enabled IN (0,1)),
        authorization_space_ref TEXT COLLATE "C" NOT NULL, password_hash TEXT COLLATE "C" NOT NULL,
        credential_revision BIGINT NOT NULL CHECK(credential_revision>0),
        authorization_revision BIGINT NOT NULL CHECK(authorization_revision>0),
        login_window_at BIGINT NOT NULL,
        login_attempts INTEGER NOT NULL CHECK(login_attempts>=0)
    )""",
    """CREATE TABLE session (
        session_ref TEXT COLLATE "C" PRIMARY KEY, token_digest TEXT COLLATE "C" NOT NULL UNIQUE,
        account_ref TEXT COLLATE "C" NOT NULL REFERENCES account(account_ref), csrf_token TEXT COLLATE "C" NOT NULL,
        credential_revision BIGINT NOT NULL, authorization_revision BIGINT NOT NULL,
        created_at BIGINT NOT NULL, used_at BIGINT NOT NULL,
        expires_at BIGINT NOT NULL
    )""",
    "CREATE INDEX session_expiry ON session(expires_at)",
    "CREATE INDEX session_account ON session(account_ref,created_at)",
    """CREATE TABLE session_revocation (
        session_ref TEXT COLLATE "C" PRIMARY KEY, revoked_at BIGINT NOT NULL
    )""",
    """CREATE TABLE login_budget (
        singleton SMALLINT PRIMARY KEY CHECK(singleton=1),
        window_at BIGINT NOT NULL, attempts INTEGER NOT NULL CHECK(attempts>=0)
    )""",
    "INSERT INTO login_budget(singleton,window_at,attempts) VALUES (1,0,0)",
    """CREATE TABLE operation_origin (
        operation_ref TEXT COLLATE "C" NOT NULL, request_digest BYTEA NOT NULL CHECK(octet_length(request_digest)=32),
        account_ref TEXT COLLATE "C" NOT NULL REFERENCES account(account_ref),
        organization_context_ref TEXT COLLATE "C" NOT NULL,
        authorization_space_ref TEXT COLLATE "C" NOT NULL, department_ref TEXT COLLATE "C" NOT NULL,
        role TEXT COLLATE "C" NOT NULL, scope_refs TEXT COLLATE "C" NOT NULL, bound_at BIGINT NOT NULL,
        PRIMARY KEY(operation_ref,request_digest)
    )""",
)
POSTGRES_DDL += AUDIT_DDL
POSTGRES_DDL += (MCP_PREFERENCE_DDL,)
SCHEMA_FINGERPRINT = ddl_fingerprint(POSTGRES_DDL)


class AccountError(ValueError):
    """向工作台传输层返回不含凭据的固定账户失败原因。"""

    def __init__(self, reason: str, status: int = 401) -> None:
        """保存安全原因和 HTTP 状态，不携带用户名或密码。"""
        super().__init__(reason)
        self.reason = reason
        self.status = status


@dataclass(frozen=True, slots=True, repr=False)
class AccountIdentity:
    """管理页面可见的身份事实，不携带密码、会话或正文授权结论。"""

    account_ref: str
    username: str
    organization_context_ref: str
    department_ref: str
    role: AccountRole
    enabled: bool
    authorization_space_ref: str
    credential_revision: int
    authorization_revision: int


@dataclass(frozen=True, slots=True, repr=False)
class AccountSession:
    """记录已核对的会话事实；会话引用不是浏览器 Cookie 凭据。"""

    session_ref: str
    account_ref: str
    username: str
    authorization_space_ref: str
    credential_revision: int
    authorization_revision: int
    organization_context_ref: str
    department_ref: str
    role: AccountRole
    csrf_token: str
    expires_at: float
    idle_expires_at: float


@dataclass(frozen=True, slots=True)
class OperationActor:
    """按控制库实际受理摘要冻结的原主体、组织和权限上限。"""

    account_ref: str
    organization_context_ref: str
    authorization_space_ref: str
    department_ref: str
    role: AccountRole
    scope_refs: frozenset[str]


@dataclass(frozen=True, slots=True, repr=False)
class LoginCandidate:
    """密码验证与签发之间用双修订防止凭据或权限变更穿越。"""

    account_ref: str
    password_hash: str
    credential_revision: int
    authorization_revision: int


def hash_password(password: str) -> str:
    """使用已锁定 cryptography 的 Argon2id 与随机盐生成标准 PHC 字符串。"""
    _validate_password(password)
    return _derive_password_hash(password)


def _derive_password_hash(password: str) -> str:
    """统一散列参数；未知账号也执行一次有界计算，不额外生成或保存假账号凭据。"""
    return Argon2id(
        salt=secrets.token_bytes(16),
        length=32,
        iterations=2,
        lanes=1,
        memory_cost=19 * 1024,
    ).derive_phc_encoded(password.encode("utf-8"))


def verify_password(password: str, encoded: str) -> bool:
    """校验标准 Argon2id 密码散列，拒绝过长输入与损坏格式。"""
    if not 1 <= len(password) <= 256:
        return False
    try:
        Argon2id.verify_phc_encoded(password.encode("utf-8"), encoded)
    except (InvalidKey, ValueError):
        return False
    return True


def _validate_password(password: str) -> None:
    """统一交互初始化、重置与网页修改的密码长度要求。"""
    if not 15 <= len(password) <= 256:
        raise AccountError("password_length_invalid", 422)


def validate_username(username: str) -> None:
    """初始化和停服前预检使用同一账户名规则，不自动修剪或改写输入。"""
    if not workbench_username_valid_v1(username):
        raise AccountError("username_invalid", 422)


def _validate_identity(organization_context_ref: str, department_ref: str, role: AccountRole) -> None:
    """校验组织、部门引用和固定管理角色；不改变传入的身份属性。"""
    if (
        not is_wire_safe_reference(organization_context_ref)
        or not is_wire_safe_reference(department_ref)
        or not isinstance(role, AccountRole)
    ):
        raise AccountError("account_identity_invalid", 422)


def _identity(row: PostgresRow | None) -> AccountIdentity:
    """从已定位的账号行读取稳定主键、当前身份属性及两类修订。"""
    if row is None:
        raise RuntimeError("工作台账户记录缺失")
    return AccountIdentity(
        row["account_ref"],
        row["username"],
        row["organization_context_ref"],
        row["department_ref"],
        AccountRole(row["role"]),
        bool(row["enabled"]),
        row["authorization_space_ref"],
        row["credential_revision"],
        row["authorization_revision"],
    )


class AccountOperationReader:
    """后台操作只读已安装账户与受理关联；不会创建账户库或变更登录会话。"""

    def __init__(self, database: PostgresDatabase, *, clock: Callable[[], float] = _utc_timestamp) -> None:
        """绑定由宿主授权的数据库端口；只读 helper 必须使用独立只读角色。"""
        self.database, self.clock = database, clock

    async def astart(self) -> None:
        """核对账户域的迁移登记、存储代次与实际结构，不安装表、提升权限或接管共享连接池。"""
        await self.database.validate_schema(
            domain="wb_identity",
            version=_ACCOUNT_STORAGE_VERSION,
            fingerprint=SCHEMA_FINGERPRINT,
        )

    async def require_operation_actor(self, actor: OperationActor) -> AccountIdentity:
        """停用或组织分区变化拒绝旧操作；改密不改变已受理操作的责任主体。"""
        async with self.operation_actor_checkpoint(actor) as identity:
            return identity

    @asynccontextmanager
    async def operation_actor_checkpoint(self, actor: OperationActor) -> AsyncIterator[AccountIdentity]:
        """在短暂结果采用事务期间保持当前授权，撤权写入不能穿过检查与采用之间的空隙。"""
        async with self.current_account_checkpoint(
            account_ref=actor.account_ref,
            organization_context_ref=actor.organization_context_ref,
            authorization_space_ref=actor.authorization_space_ref,
        ) as identity:
            yield identity

    @asynccontextmanager
    async def current_account_checkpoint(
        self, *, account_ref: str, organization_context_ref: str, authorization_space_ref: str,
    ) -> AsyncIterator[AccountIdentity]:
        """已受理操作和任务共用当前账户检查；主体标识只能来自各自已核定的持久委托。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            row = await db.fetch_one("SELECT * FROM account WHERE account_ref=%s", (account_ref,))
            if (
                row is None
                or not row["enabled"]
                or row["organization_context_ref"] != organization_context_ref
                or row["authorization_space_ref"] != authorization_space_ref
            ):
                raise AccountError("operation_actor_unavailable", 403)
            yield _identity(row)

    async def require_initialized_admin(self) -> None:
        """宿主启动前确认至少一个有效平台管理员，不创建空账户库。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            if (await db.fetch_one("SELECT 1 FROM account WHERE role='platform_admin' AND enabled=1 LIMIT 1")) is None:
                raise AccountError("account_not_initialized", 409)

    async def read_operation_actor(self, *, operation_ref: str, request_digest: bytes) -> OperationActor:
        """用知识控制库的实际请求摘要核对来源，不能从当前登录成员或本地引用猜测操作者。"""
        require_uuidv7_v1(operation_ref, field_name="operation_ref")
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            row = await db.fetch_one(
                "SELECT * FROM operation_origin WHERE operation_ref=%s AND request_digest=%s",
                (operation_ref, request_digest),
            )
            if row is None:
                raise AccountError("operation_origin_unavailable", 403)
            return OperationActor(
                row["account_ref"],
                row["organization_context_ref"],
                row["authorization_space_ref"],
                row["department_ref"],
                AccountRole(row["role"]),
                frozenset(json.loads(row["scope_refs"])),
            )


class AccountStore(AccountOperationReader):
    """短事务保存账号、会话、个人选择和受理身份；账号预算与实例防滥用预算分别限制。"""

    async def initialize(
        self, username: str, password: str, *, organization_context_ref: str, department_ref: str
    ) -> AccountIdentity:
        """宿主只初始化首个平台管理员；后续管理复用相同账户创建逻辑。"""
        validate_username(username)
        _validate_identity(organization_context_ref, department_ref, AccountRole.PLATFORM_ADMIN)
        encoded = await await_owned_task(create_boundary_task(asyncio.to_thread(hash_password, password)))
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=False)
            if await db.fetch_one("SELECT 1 FROM account"):
                raise AccountError("account_already_initialized", 409)
            return await self._insert_account(
                db,
                username=username,
                encoded=encoded,
                organization_context_ref=organization_context_ref,
                department_ref=department_ref,
                role=AccountRole.PLATFORM_ADMIN,
                actor_ref=None,
                trace_id=None,
            )

    async def _insert_account(
        self,
        db: PostgresTransaction,
        *,
        actor_ref: str | None,
        trace_id: str | None,
        username: str,
        encoded: str,
        organization_context_ref: str,
        department_ref: str,
        role: AccountRole,
    ) -> AccountIdentity:
        """创建稳定主键及独立授权分区；初始化与管理入口共用此写入。"""
        row = await db.fetch_one(
            "INSERT INTO account VALUES(%s,%s,%s,%s,%s,1,%s,%s,1,1,0,0) ON CONFLICT(username) DO NOTHING RETURNING *",
            (
                secrets.token_hex(32),
                username,
                organization_context_ref,
                department_ref,
                role.value,
                secrets.token_hex(32),
                encoded,
            ),
        )
        if row is None:
            raise AccountError("username_already_exists", 409)
        account = _identity(row)
        await append_account_audit(db, now_us=timestamp_microseconds(self.clock()), trace_id=trace_id,
                                   actor_ref=actor_ref, account_ref=account.account_ref, action="account_created",
                                   revision=account.authorization_revision)
        return account

    async def is_initialized(self) -> bool:
        """引导时区分空库与已有管理员，避免生成会覆盖既有账户的凭据。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            return (await db.fetch_one("SELECT 1 FROM account LIMIT 1")) is not None

    async def matches_initial_credentials(
        self,
        username: str,
        password: str,
        *,
        organization_context_ref: str,
        department_ref: str,
    ) -> bool:
        """待交付重试同时核对初始组织、部门、角色和凭据，不覆盖已有账号。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            row = await db.fetch_one(
                "SELECT username,password_hash FROM account WHERE username=%s "
                "AND role='platform_admin' AND enabled=1 "
                "AND organization_context_ref=%s AND department_ref=%s",
                (username, organization_context_ref, department_ref),
            )
        return (
            row is not None
            and isinstance(row["username"], str)
            and isinstance(row["password_hash"], str)
            and secrets.compare_digest(row["username"].encode("utf-8"), username.encode("utf-8"))
            and await await_owned_task(create_boundary_task(
                asyncio.to_thread(verify_password, password, row["password_hash"]),
            ))
        )

    async def account_by_username(self, username: str) -> AccountIdentity:
        """按明确用户名定位宿主恢复的目标账号；账号不存在时拒绝。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            row = await db.fetch_one("SELECT * FROM account WHERE username=%s", (username,))
            if row is None:
                raise AccountError("account_unavailable", 404)
            return _identity(row)

    async def _require_administrator(self, db: PostgresTransaction, actor: AccountSession) -> None:
        """管理写入在原事务再次认证平台管理员，角色变化不能穿越前置检查。"""
        if (await self._require_session_context_in_transaction(db, actor)).role is not AccountRole.PLATFORM_ADMIN:
            raise AccountError("account_management_forbidden", 403)

    @asynccontextmanager
    async def administrator_context(self, actor: AccountSession) -> AsyncIterator[None]:
        """跨应用配置写入期间保留账户授权锁，避免角色撤销穿越已核验的写入边界。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            await self._require_administrator(db, actor)
            yield

    async def list_accounts(
        self, actor: AccountSession, *, after_ref: str | None = None
    ) -> tuple[AccountIdentity, ...]:
        """管理员按稳定账号键读取最多五十一项，额外一项仅用于产生下一页。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            await self._require_administrator(db, actor)
            rows = await db.fetch_all(
                "SELECT * FROM account WHERE (%s::text IS NULL OR account_ref>%s) ORDER BY account_ref LIMIT 51",
                (after_ref, after_ref),
            )
            return tuple(_identity(row) for row in rows)

    async def catalog_owner_names(self, actor: AccountSession, account_refs: tuple[str, ...]) -> dict[str, str]:
        """批量补充获准目录页的归属人名称；平台管理员可跨组织，停用账号保留署名。"""
        if len(account_refs) > 50:
            raise AccountError("account_identity_invalid", 422)
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            current = await self._require_session_context_in_transaction(db, actor)
            rows = (
                (
                    await db.fetch_all(
                        "SELECT account_ref,username FROM account WHERE (%s OR organization_context_ref=%s) "
                        "AND account_ref = ANY(%s::text[])",
                        (
                            current.role is AccountRole.PLATFORM_ADMIN,
                            current.organization_context_ref,
                            list(account_refs),
                        ),
                    )
                )
                if account_refs
                else ()
            )
            return {row["account_ref"]: row["username"] for row in rows}

    async def mcp_preferences(self, actor: AccountSession) -> tuple[str, ...]:
        """读取当前账号在当前组织的默认选择；服务失效不删除用户的选择。"""
        async with self.database.transaction(read_only=True) as db:
            await db.lock("wb_identity", "security", shared=True)
            current = await self._require_session_context_in_transaction(db, actor)
            rows = await db.fetch_all(
                "SELECT plugin_id FROM mcp_preference WHERE account_ref=%s AND organization_context_ref=%s "
                "ORDER BY plugin_id", (current.account_ref, current.organization_context_ref),
            )
            return tuple(row["plugin_id"] for row in rows)

    async def update_mcp_preference(self, actor: AccountSession, plugin_id: str, selected: bool) -> tuple[str, ...]:
        """只改一个服务的默认选择；关闭即删除该行，并发修改其他服务不会互相覆盖。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            current = await self._require_session_context_in_transaction(db, actor)
            identity = (current.account_ref, current.organization_context_ref, plugin_id)
            if selected:
                await db.execute(
                    "INSERT INTO mcp_preference(account_ref,organization_context_ref,plugin_id) "
                    "VALUES(%s,%s,%s) ON CONFLICT DO NOTHING", identity,
                )
            else:
                await db.execute(
                    "DELETE FROM mcp_preference WHERE account_ref=%s AND organization_context_ref=%s AND plugin_id=%s",
                    identity,
                )
            rows = await db.fetch_all(
                "SELECT plugin_id FROM mcp_preference WHERE account_ref=%s AND organization_context_ref=%s "
                "ORDER BY plugin_id", (current.account_ref, current.organization_context_ref),
            )
            return tuple(row["plugin_id"] for row in rows)

    async def sharing_directory(
        self,
        actor: AccountSession,
        kind: Literal["user", "department"],
        *,
        after_ref: str | None = None,
        organization_context_ref: str | None = None,
    ) -> tuple[tuple[str, str], ...]:
        """指定获准组织的启用成员或部门；平台管理员可选择其他组织，不返回账号管理属性。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            current = await self._require_session_context_in_transaction(db, actor)
            organization = organization_context_ref or current.organization_context_ref
            if current.role is not AccountRole.PLATFORM_ADMIN and organization != current.organization_context_ref:
                raise AccountError("sharing_target_unavailable", 422)
            if kind == "user":
                rows = await db.fetch_all(
                    "SELECT account_ref,username FROM account WHERE enabled=1 AND organization_context_ref=%s "
                    "AND (%s::text IS NULL OR account_ref>%s) ORDER BY account_ref LIMIT 51",
                    (organization, after_ref, after_ref),
                )
            elif kind == "department":
                rows = await db.fetch_all(
                    "SELECT DISTINCT department_ref FROM account WHERE enabled=1 AND organization_context_ref=%s "
                    "AND (%s::text IS NULL OR department_ref>%s) ORDER BY department_ref LIMIT 51",
                    (organization, after_ref, after_ref),
                )
            else:
                raise AccountError("sharing_target_kind_invalid", 422)
            return tuple(
                (row["account_ref"], row["username"])
                if kind == "user"
                else (row["department_ref"], row["department_ref"])
                for row in rows
            )

    async def require_sharing_targets(
        self,
        actor: AccountSession,
        user_refs: tuple[str, ...],
        department_refs: tuple[str, ...],
        *,
        organization_context_ref: str,
    ) -> None:
        """核对空间所属组织内的所有目标；目标组织须与当前账号或平台管理范围一致。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            current = await self._require_session_context_in_transaction(db, actor)
            if (
                current.role is not AccountRole.PLATFORM_ADMIN
                and organization_context_ref != current.organization_context_ref
            ):
                raise AccountError("sharing_target_unavailable", 422)
            for field, refs in (("account_ref", user_refs), ("department_ref", department_refs)):
                if len(refs) > 1000 or any(not is_wire_safe_reference(ref) for ref in refs):
                    raise AccountError("sharing_target_unavailable", 422)
                if not refs:
                    continue
                placeholders = ",".join("%s" for _ in refs)
                rows = await db.fetch_all(
                    f"SELECT DISTINCT {field} FROM account WHERE enabled=1 AND organization_context_ref=%s "
                    f"AND {field} IN ({placeholders})",
                    (organization_context_ref, *refs),
                )
                if {row[field] for row in rows} != set(refs):
                    raise AccountError("sharing_target_unavailable", 422)

    async def create_account(
        self,
        actor: AccountSession,
        *,
        username: str,
        encoded: str,
        organization_context_ref: str,
        department_ref: str,
        role: AccountRole,
        trace_id: str | None = None,
    ) -> AccountIdentity:
        """事务外计算密码，事务内核对管理员并创建账号。"""
        validate_username(username)
        _validate_identity(organization_context_ref, department_ref, role)
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=False)
            await self._require_administrator(db, actor)
            return await self._insert_account(
                db,
                username=username,
                encoded=encoded,
                organization_context_ref=organization_context_ref,
                department_ref=department_ref,
                role=role,
                actor_ref=actor.account_ref,
                trace_id=trace_id,
            )

    async def update_identity(
        self,
        actor: AccountSession,
        *,
        account_ref: str,
        organization_context_ref: str,
        department_ref: str,
        role: AccountRole,
        enabled: bool,
        expected_authorization_revision: int,
        trace_id: str | None = None,
    ) -> AccountIdentity:
        """身份变更撤销该账号全部会话；跨组织轮换分区，禁止停用或降级最后一个平台管理员。"""
        _validate_identity(organization_context_ref, department_ref, role)
        if type(enabled) is not bool:
            raise AccountError("account_identity_invalid", 422)
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=False)
            await self._require_administrator(db, actor)
            row = await db.fetch_one("SELECT * FROM account WHERE account_ref=%s", (account_ref,))
            if row is None:
                raise AccountError("account_unavailable", 404)
            if row["authorization_revision"] != expected_authorization_revision:
                raise AccountError("account_revision_conflict", 409)
            administrators = await db.fetch_one(
                "SELECT count(*) AS count FROM account WHERE role='platform_admin' AND enabled=1"
            )
            if administrators is None:
                raise RuntimeError("平台管理员计数缺失")
            if (
                row["role"] == AccountRole.PLATFORM_ADMIN
                and row["enabled"]
                and (role is not AccountRole.PLATFORM_ADMIN or not enabled)
                and administrators["count"] == 1
            ):
                raise AccountError("last_platform_administrator_required", 409)
            if (row["organization_context_ref"], row["department_ref"], row["role"], bool(row["enabled"])) != (
                organization_context_ref,
                department_ref,
                role.value,
                enabled,
            ):
                partition = (
                    secrets.token_hex(32)
                    if row["organization_context_ref"] != organization_context_ref
                    else row["authorization_space_ref"]
                )
                await db.execute(
                    "UPDATE account SET organization_context_ref=%s,department_ref=%s,role=%s,enabled=%s,"
                    "authorization_space_ref=%s,authorization_revision=authorization_revision+1 "
                    "WHERE account_ref=%s",
                    (organization_context_ref, department_ref, role.value, int(enabled), partition, account_ref),
                )
                await self._revoke_account_sessions(db, account_ref)
                await append_account_audit(db, now_us=timestamp_microseconds(self.clock()), trace_id=trace_id,
                                           actor_ref=actor.account_ref, account_ref=account_ref,
                                           action="identity_changed", revision=expected_authorization_revision + 1)
            result = _identity(await db.fetch_one("SELECT * FROM account WHERE account_ref=%s", (account_ref,)))
            return result

    async def bind_operation_origin(
        self,
        *,
        operation_ref: str,
        request_digest: bytes,
        session: AccountSession,
        organization_context_ref: str,
        scope_refs: frozenset[str],
    ) -> None:
        """受理前固定本次完整请求的授权候选，不把候选存在解释为控制库已经受理。

        同一操作的重新确认可产生不同摘要，候选只追加不覆盖；控制库的唯一受理摘要决定后台身份。
        不允许换账户或组织，也不在响应未知时删除旧候选；重放同一候选不改变其绑定时间。
        """
        require_uuidv7_v1(operation_ref, field_name="operation_ref")
        if (
            type(request_digest) is not bytes
            or len(request_digest) != 32
            or not is_wire_safe_reference(organization_context_ref)
            or not isinstance(scope_refs, frozenset)
            or any(not is_wire_safe_reference(s) for s in scope_refs)
        ):
            raise AccountError("operation_origin_invalid", 422)
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            await db.lock("wb_identity_operation", operation_ref)
            current = await self._require_session_context_in_transaction(db, session)
            if current.organization_context_ref != organization_context_ref:
                raise AccountError("operation_origin_invalid", 403)
            other_subject = await db.fetch_one(
                "SELECT 1 FROM operation_origin WHERE operation_ref=%s "
                "AND (account_ref<>%s OR organization_context_ref<>%s) LIMIT 1",
                (operation_ref, current.account_ref, organization_context_ref),
            )
            if other_subject is not None:
                raise AccountError("operation_origin_conflict", 409)
            previous = await db.fetch_one(
                "SELECT 1 FROM operation_origin WHERE operation_ref=%s AND request_digest=%s",
                (operation_ref, request_digest),
            )
            if previous is None:
                await db.execute(
                    "INSERT INTO operation_origin VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        operation_ref,
                        request_digest,
                        current.account_ref,
                        organization_context_ref,
                        current.authorization_space_ref,
                        current.department_ref,
                        current.role.value,
                        json.dumps(sorted(scope_refs), separators=(",", ":")),
                        timestamp_microseconds(self.clock()),
                    ),
                )

    async def bind_batch_revision(self, operation_ref: str, original_digest: bytes, revised_digest: bytes) -> None:
        """沿用原上传的主体、授权上限和登记时间，为已核实的同批修订绑定新摘要。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            await db.lock("wb_identity_operation", operation_ref)
            await db.execute(
                "INSERT INTO operation_origin SELECT operation_ref,%s,account_ref,organization_context_ref,"
                "authorization_space_ref,department_ref,role,scope_refs,bound_at FROM operation_origin "
                "WHERE operation_ref=%s AND request_digest=%s ON CONFLICT DO NOTHING",
                (revised_digest, operation_ref, original_digest),
            )
            matching = await db.fetch_one(
                "SELECT 1 FROM operation_origin src JOIN operation_origin dst USING (operation_ref) "
                "WHERE src.operation_ref=%s AND src.request_digest=%s AND dst.request_digest=%s "
                "AND (src.account_ref,src.organization_context_ref,src.authorization_space_ref,src.department_ref,"
                "src.role,src.scope_refs,src.bound_at) = (dst.account_ref,dst.organization_context_ref,"
                "dst.authorization_space_ref,dst.department_ref,dst.role,dst.scope_refs,dst.bound_at)",
                (operation_ref, original_digest, revised_digest),
            )
            if matching is None:
                raise AccountError("operation_origin_invalid", 403)

    async def login_candidate(self, username: str) -> LoginCandidate | None:
        """散列前原子占用账号预算与实例预算；未知用户名不创建预算行。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            await db.lock("wb_identity", "login_budget")
            account = await db.fetch_one("SELECT * FROM account WHERE username=%s", (username,))
            await self._reserve_login_budget_in_transaction(db, account["account_ref"] if account is not None else None)
        if account is None or not account["enabled"]:
            return None
        return LoginCandidate(
            account["account_ref"],
            account["password_hash"],
            account["credential_revision"],
            account["authorization_revision"],
        )

    async def _reserve_login_budget_in_transaction(self, db: PostgresTransaction, account_ref: str | None) -> None:
        """每账号每分钟五次，实例每分钟六十次；成功登录只清除该账号预算。"""
        budget = await db.fetch_one("SELECT * FROM login_budget")
        if budget is None:
            raise RuntimeError("工作台登录预算控制行缺失")
        # 等待写锁的请求不能拿排队前的时间重置其他请求已经提交的新窗口。
        now = timestamp_microseconds(self.clock())
        attempts = budget["attempts"] if 0 <= now - budget["window_at"] < 60_000_000 else 0
        if attempts >= 60:
            raise AccountError("login_rate_limited", 429)
        await db.execute(
            "UPDATE login_budget SET window_at=%s,attempts=%s WHERE singleton=1",
            (budget["window_at"] if attempts else now, attempts + 1),
        )
        if account_ref is not None:
            row = await db.fetch_one(
                "SELECT login_window_at,login_attempts FROM account WHERE account_ref=%s", (account_ref,)
            )
            if row is None:
                raise AccountError("account_unavailable", 404)
            failures = row["login_attempts"] if 0 <= now - row["login_window_at"] < 60_000_000 else 0
            if failures >= 5:
                raise AccountError("login_rate_limited", 429)
            await db.execute(
                "UPDATE account SET login_window_at=%s,login_attempts=%s WHERE account_ref=%s",
                (row["login_window_at"] if failures else now, failures + 1, account_ref),
            )

    async def issue_session(
        self, account_ref: str, credential_revision: int, authorization_revision: int
    ) -> tuple[str, AccountSession]:
        """双修订一致且账号有效才签发；每个账号最多八个会话，不挤出其他账号。"""
        token = secrets.token_urlsafe(32)
        # 业务引用须满足共用 SafeRef；Cookie 和 CSRF 凭据仍使用不受该语法限制的随机字节编码。
        ref = secrets.token_hex(32)
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            await db.lock("wb_identity", "login_budget")
            await db.lock("wb_identity_sessions", account_ref)
            account = await db.fetch_one(
                "SELECT * FROM account WHERE account_ref=%s AND credential_revision=%s "
                "AND authorization_revision=%s AND enabled=1",
                (account_ref, credential_revision, authorization_revision),
            )
            if account is None:
                raise AccountError("session_revoked")
            now = timestamp_microseconds(self.clock())
            await db.execute(
                "DELETE FROM session_revocation WHERE revoked_at<=%s", (now - SESSION_MAX_SECONDS * 1_000_000,)
            )
            await db.execute("DELETE FROM account_audit WHERE occurred_at<=%s", (now - RETENTION_US,))
            await db.execute(
                "DELETE FROM session WHERE expires_at<=%s OR used_at<=%s", (now, now - SESSION_IDLE_SECONDS * 1_000_000)
            )
            await db.execute(
                """DELETE FROM session WHERE session_ref IN (
                SELECT session_ref FROM session WHERE account_ref=%s
                ORDER BY created_at DESC,session_ref DESC OFFSET 7)""",
                (account_ref,),
            )
            await db.execute(
                "INSERT INTO session VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    ref,
                    _token_digest(token),
                    account_ref,
                    secrets.token_urlsafe(32),
                    credential_revision,
                    authorization_revision,
                    now,
                    now,
                    now + SESSION_MAX_SECONDS * 1_000_000,
                ),
            )
            await db.execute("UPDATE account SET login_attempts=0 WHERE account_ref=%s", (account_ref,))
        return token, await self.read_session(ref=ref)

    async def read_session(
        self, *, token: str | None = None, ref: str | None = None, touch: bool = False
    ) -> AccountSession:
        """取得当前记录后核对绝对和空闲截止；后台轮询不触碰活动时间。"""
        if (token is None) == (ref is None) or token is not None and len(token) != 43:
            raise AccountError("login_required")
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            session = await self._read_session_in_transaction(db, token=token, ref=ref, touch=touch)
        return session

    async def read_authorization_session(
        self,
        *,
        ref: str,
        account_ref: str,
        authorization_space_ref: str,
        permission_epoch: str,
    ) -> AccountSession:
        """当前知识授权区分明确撤销和自然到期；缺失会话本身不能证明用户退出。

        撤销标记与账户版本在同一读事务内核对，不续期原会话。标记自撤回起保留一个完整
        会话最大周期，只在后续登录维护时清理；清理后仍须通过原会话检查，缺失标记不恢复允许。
        """
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            account = await db.fetch_one("SELECT * FROM account WHERE account_ref=%s", (account_ref,))
            if account is None:
                raise AccountError("login_required")
            if (
                not account["enabled"]
                or account["authorization_space_ref"] != authorization_space_ref
                or str(account["authorization_revision"]) != permission_epoch
            ):
                raise AccountError("session_context_changed")
            if await db.fetch_one("SELECT 1 FROM session_revocation WHERE session_ref=%s", (ref,)):
                raise AccountError("session_revoked")
            session = await self._read_session_in_transaction(db, ref=ref)
            return session

    async def _read_session_in_transaction(
        self,
        db: PostgresTransaction,
        *,
        token: str | None = None,
        ref: str | None = None,
        touch: bool = False,
    ) -> AccountSession:
        """在调用方拥有的事务内复用唯一会话检查；不另开连接、不提交、不更新操作业务状态。

        浏览器入口提供已经核定形状的单一 Cookie 或会话引用，内部写用例只提供原会话引用。
        只读事务不续期；活动及账户写用例持有写事务，防止撤销穿过检查和写入之间。
        """
        field, value = ("token_digest", _token_digest(token)) if token is not None else ("session_ref", ref)
        row = await db.fetch_one(
            f"""SELECT s.*,a.username,a.authorization_space_ref,a.organization_context_ref,a.department_ref,a.role
            FROM session s JOIN account a ON a.account_ref=s.account_ref
                AND a.credential_revision=s.credential_revision AND a.authorization_revision=s.authorization_revision
            WHERE s.{field}=%s AND a.enabled=1"""
            + (" FOR UPDATE OF s" if touch else ""),
            (value,),
        )
        # 活动读在 SELECT 行锁处也会等待；取得当前记录后才判截止，过期活动不能复活会话。
        now = timestamp_microseconds(self.clock())
        if row is None or not (
            row["created_at"] <= now < row["expires_at"] and row["used_at"] > now - SESSION_IDLE_SECONDS * 1_000_000
        ):
            raise AccountError("login_required")
        if touch:
            await db.execute("UPDATE session SET used_at=%s WHERE session_ref=%s", (now, row["session_ref"]))
        return AccountSession(
            row["session_ref"],
            row["account_ref"],
            row["username"],
            row["authorization_space_ref"],
            row["credential_revision"],
            row["authorization_revision"],
            row["organization_context_ref"],
            row["department_ref"],
            AccountRole(row["role"]),
            row["csrf_token"],
            microseconds_timestamp(row["expires_at"]),
            microseconds_timestamp(
                min(row["expires_at"], (now if touch else row["used_at"]) + SESSION_IDLE_SECONDS * 1_000_000)
            ),
        )

    async def _require_session_context_in_transaction(
        self,
        db: PostgresTransaction,
        expected: AccountSession,
    ) -> AccountSession:
        """在原事务中重新绑定账户、授权空间与修订号；传入的会话对象不是持久授权凭证。"""
        current = await self._read_session_in_transaction(db, ref=expected.session_ref)
        if (
            current.account_ref != expected.account_ref
            or current.authorization_space_ref != expected.authorization_space_ref
            or current.credential_revision != expected.credential_revision
            or current.authorization_revision != expected.authorization_revision
            or current.organization_context_ref != expected.organization_context_ref
            or current.department_ref != expected.department_ref
            or current.role != expected.role
        ):
            raise AccountError("session_context_changed")
        return current

    async def revoke(self, session_ref: str, *, all_sessions: bool = False) -> None:
        """单会话退出幂等；全部退出只作用于请求者账号，不取消已受理知识操作。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=False)
            if all_sessions:
                current = await self._read_session_in_transaction(db, ref=session_ref)
                await self._revoke_account_sessions(db, current.account_ref)
            else:
                await db.execute(
                    "INSERT INTO session_revocation VALUES (%s,%s) ON CONFLICT(session_ref) DO NOTHING",
                    (session_ref, timestamp_microseconds(self.clock())),
                )
                await db.execute("DELETE FROM session WHERE session_ref=%s", (session_ref,))

    async def _revoke_account_sessions(self, db: PostgresTransaction, account_ref: str) -> None:
        """原事务记录并删除指定账号的会话；普通到期清理不记作主动撤销。"""
        await db.execute(
            "INSERT INTO session_revocation SELECT session_ref,%s FROM session WHERE account_ref=%s "
            "ON CONFLICT(session_ref) DO NOTHING",
            (timestamp_microseconds(self.clock()), account_ref),
        )
        await db.execute("DELETE FROM session WHERE account_ref=%s", (account_ref,))

    async def password_candidate(self, session: AccountSession) -> str:
        """同一短写事务核当前主体、占用账号预算并读取密码；散列计算在事务外执行。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            await db.lock("wb_identity", "login_budget")
            current = await self._require_session_context_in_transaction(db, session)
            await self._reserve_login_budget_in_transaction(db, current.account_ref)
            row = await db.fetch_one(
                "SELECT password_hash FROM account WHERE account_ref=%s AND credential_revision=%s",
                (current.account_ref, current.credential_revision),
            )
            if row is None:
                raise AccountError("session_revoked")
        return str(row["password_hash"])

    async def replace_password(
        self,
        encoded: str,
        *,
        account_ref: str,
        expected_session: AccountSession | None = None,
        administrator: AccountSession | None = None,
        trace_id: str | None = None,
    ) -> None:
        """同一事务改密撤销；个人改密、管理员重置与宿主恢复共享指定账号的唯一写入。

        密码验证及新散列在事务外完成，最终写入不能仅凭此前的修订号或会话检查。
        网页必须携带本人原会话或平台管理员会话；两者均省略只供受控宿主按明确账号恢复。
        """
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=False)
            if expected_session is not None and administrator is not None:
                raise AccountError("account_identity_invalid", 422)
            if (
                expected_session is not None
                and (await self._require_session_context_in_transaction(db, expected_session)).account_ref
                != account_ref
            ):
                raise AccountError("account_management_forbidden", 403)
            if administrator is not None:
                await self._require_administrator(db, administrator)
            updated = await db.fetch_one(
                "UPDATE account SET password_hash=%s,credential_revision=credential_revision+1,"
                "login_attempts=0 WHERE account_ref=%s RETURNING credential_revision",
                (encoded, account_ref),
            )
            if updated is None:
                raise AccountError("account_unavailable", 404)
            actor = expected_session or administrator
            await append_account_audit(db, now_us=timestamp_microseconds(self.clock()), trace_id=trace_id,
                                       actor_ref=actor.account_ref if actor else None, account_ref=account_ref,
                                       action="password_changed" if expected_session else "password_reset",
                                       revision=updated["credential_revision"])
            await self._revoke_account_sessions(db, account_ref)

    async def management_history(self, actor: AccountSession, *, trace_id: str | None = None,
                                 account_ref: str | None = None) -> list[AccountAuditEntry]:
        """在当前平台管理员权限内查看最近七天最新 100 条已提交动作。"""
        async with self.database.transaction() as db:
            await db.lock("wb_identity", "security", shared=True)
            await self._require_administrator(db, actor)
            rows = await db.fetch_all(
                "SELECT * FROM account_audit WHERE occurred_at>%s AND (%s::text IS NULL OR trace_id=%s) "
                "AND (%s::text IS NULL OR account_ref=%s) ORDER BY occurred_at DESC,audit_ref DESC LIMIT 100",
                (timestamp_microseconds(self.clock()) - RETENTION_US, trace_id, trace_id, account_ref, account_ref),
            )
            return [AccountAuditEntry.model_validate(dict(row)) for row in rows]


def _token_digest(token: str) -> str:
    """以摘要索引随机会话凭据；数据库不保存 Cookie 原值。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class AccountService:
    """原生异步访问 PostgreSQL，在线程中执行受限并发的密码计算。"""

    def __init__(self, store: AccountStore) -> None:
        """绑定工作台自己的存储与两个密码计算名额。"""
        self.store = store
        self._password_slots = asyncio.Semaphore(2)

    async def _password_work(self, operation: Callable[[], _T]) -> _T:
        """密码计算持有名额直至真实任务结束；取消所有权由统一异步边界处理。"""
        async with self._password_slots:
            return await await_owned_task(create_boundary_task(asyncio.to_thread(operation)))

    async def login(self, username: str, password: str) -> tuple[str, AccountSession]:
        """先检查预算，再校验密码；错误用户名同样完成一次散列计算。"""
        candidate = await self.store.login_candidate(username)
        if candidate is None:
            await self._password_work(lambda: _derive_password_hash(password[:256]))
            raise AccountError("login_failed")
        valid = await self._password_work(lambda: verify_password(password, candidate.password_hash))
        if not valid:
            raise AccountError("login_failed")
        return await self.store.issue_session(
            candidate.account_ref, candidate.credential_revision, candidate.authorization_revision
        )

    async def change_password(
        self, session: AccountSession, old: str, new: str, *, trace_id: str | None = None
    ) -> None:
        """事务外重验旧密码并计算新散列，最终写事务重验原会话，成功后全部窗口重新登录。"""
        _validate_password(new)
        encoded = await self.store.password_candidate(session)
        if not await self._password_work(lambda: verify_password(old, encoded)):
            raise AccountError("login_failed")
        replacement = await self._password_work(lambda: hash_password(new))
        await self.store.replace_password(replacement, account_ref=session.account_ref, expected_session=session,
                                          trace_id=trace_id)

    async def create_account(
        self,
        actor: AccountSession,
        *,
        username: str,
        password: str,
        organization_context_ref: str,
        department_ref: str,
        role: AccountRole,
        trace_id: str | None = None,
    ) -> AccountIdentity:
        """账号创建复用限额密码计算，最终授权仍在存储事务核对。"""
        encoded = await self._password_work(lambda: hash_password(password))
        return await self.store.create_account(
            actor,
            username=username,
            encoded=encoded,
            trace_id=trace_id,
            organization_context_ref=organization_context_ref,
            department_ref=department_ref,
            role=role,
        )

    async def reset_password(self, actor: AccountSession, *, account_ref: str, password: str,
                             trace_id: str | None = None) -> None:
        """管理员重置只撤销目标账号凭据，不改变其组织、角色或授权分区。"""
        encoded = await self._password_work(lambda: hash_password(password))
        await self.store.replace_password(encoded, account_ref=account_ref, administrator=actor, trace_id=trace_id)
