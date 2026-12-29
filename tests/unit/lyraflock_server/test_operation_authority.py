"""真实 PG 宿主按原主体裁决；空网络 broker 只能经私有中继取得当前权限交集。"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from hashlib import sha256
from pathlib import Path

import pytest

from app.composition.workbench.installation import WorkbenchInstallation
from app.infrastructure.postgres import PostgresDatabase
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountOperationReader, AccountSession, AccountStore
from business_workbench.context import workbench_scope_refs
from deploy.workbench_host import operation_authority
from knowledge_base.adapters.execution import operation_authority_relay as relay_module
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
from knowledge_base.adapters.postgres.publication import PostgresPublicationRepositoryV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.import_processing.import_operation_identity import ImportOperationIdentityV1
from tests.unit.lyraflock_server.installation_support import postgres_installation_for

pytestmark = pytest.mark.integration
_REF = "01940000-0000-7000-8000-000000000001"
_DIGEST = sha256(b"accepted request").digest()


@pytest.mark.parametrize(
    "case", [
        "valid", "disabled", "promoted", "wrong_digest", "wrong_deployment", "unavailable",
        pytest.param("offline", marks=(
            pytest.mark.requires_root,
            pytest.mark.release,
            pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0,
                               reason="空网络命名空间需 Linux root"),
        )),
    ]
)
def test_host_probe_binds_original_account_and_preserves_unknown_failures(
    tmp_path: Path,
    postgres_identity_database: PostgresDatabase,
    postgres_identity_reader_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """原权限限制升职后的操作；离线 broker 保持空 netns，独立宿主只读角色每次查询 PG。"""
    installation = WorkbenchInstallation.model_validate(
        {
            **postgres_installation_for(tmp_path, postgres_identity_database).model_dump(),
            "knowledge_run_ref": _REF,
        }
    )

    async def seed() -> tuple[str, AccountSession]:
        await postgres_identity_database.astart()
        try:
            store = AccountStore(postgres_identity_database)
            await store.astart()
            admin = await store.initialize(
                "administrator",
                "synthetic initial password",
                organization_context_ref="org-a",
                department_ref="operations",
            )
            _, session = await store.issue_session(admin.account_ref, 1, 1)
            account = await store.create_account(
                session,
                username="original",
                encoded="unused-password-hash",
                organization_context_ref="org-a",
                department_ref="research",
                role=AccountRole.ORGANIZATION_ADMIN,
            )
            _, actor = await store.issue_session(account.account_ref, 1, 1)
            await store.bind_operation_origin(
                operation_ref=_REF,
                request_digest=_DIGEST,
                session=actor,
                organization_context_ref="org-a",
                scope_refs=workbench_scope_refs(),
            )
            if case in {"disabled", "promoted"}:
                await store.update_identity(
                    session,
                    account_ref=account.account_ref,
                    organization_context_ref="org-a",
                    department_ref="research",
                    role=AccountRole.PLATFORM_ADMIN if case == "promoted" else AccountRole.ORGANIZATION_ADMIN,
                    enabled=case != "disabled",
                    expected_authorization_revision=1,
                )
            return account.account_ref, session
        finally:
            await postgres_identity_database.aclose()

    account_ref, session = asyncio.run(seed())
    monkeypatch.setattr(operation_authority, "load_bound_installation", lambda _path: installation)

    def bind(**values: object) -> object:
        assert values == {
            "approved_test_root": installation.knowledge_root,
            "run_ref": _REF,
            "instance_resources": installation.knowledge_resources,
        }
        return nullcontext(PRODUCTION_DEPLOYMENT_PATHS_V1)

    @asynccontextmanager
    async def reader(_installation: WorkbenchInstallation) -> AsyncIterator[AccountOperationReader]:
        """只替代已核配置文件读取；使用独立 PG 只读角色且所有池都在本次循环关闭。"""
        database = PostgresDatabase(postgres_identity_reader_database.profile)
        await database.astart()
        try:
            accounts = AccountOperationReader(database)
            await accounts.astart()
            yield accounts
        finally:
            await database.aclose()

    monkeypatch.setattr(operation_authority, "bind_isolated_deployment_paths_v1", bind)
    monkeypatch.setattr(operation_authority, "open_account_reader", reader)
    parent_reads: list[tuple[str, bytes]] = []

    async def no_publication_parent(_self: object, operation_ref: str, request_digest: bytes) -> None:
        """本组只覆盖普通操作；知识库边界明确返回没有可委托的发布父操作。"""
        parent_reads.append((operation_ref, request_digest))
        return None

    monkeypatch.setattr(PostgresPublicationRepositoryV1, "parent", no_publication_parent)
    if case == "unavailable":

        async def unavailable(*_args: object, **_kwargs: object) -> None:
            raise OSError("temporary account storage failure")

        monkeypatch.setattr(AccountOperationReader, "read_operation_actor", unavailable)
    request: dict[str, object] = {
        "operation_ref": _REF,
        "request_digest": "sha256:" + (bytes(32) if case == "wrong_digest" else _DIGEST).hex(),
        "deployment_identity": {"changed": True}
        if case == "wrong_deployment"
        else PRODUCTION_DEPLOYMENT_PATHS_V1.input_identity(),
    }
    if case == "offline":
        _resolve_from_empty_network(
            installation, postgres_identity_database, session, account_ref, request, monkeypatch
        )
    elif case == "unavailable":
        with pytest.raises(OSError):
            asyncio.run(
                operation_authority.resolve_operation_authority(
                    request, installation_file=installation.installation_path
                )
            )
    elif case == "wrong_deployment":
        with pytest.raises(ValueError, match="operation_authority_deployment_mismatch"):
            asyncio.run(
                operation_authority.resolve_operation_authority(
                    request, installation_file=installation.installation_path
                )
            )
    else:
        current = asyncio.run(
            operation_authority.resolve_operation_authority(request, installation_file=installation.installation_path)
        )
        if case in {"disabled", "wrong_digest"}:
            assert current is None
        else:
            assert isinstance(current, ManagementAccessContextV1)
            assert current.actor.user_account_ref == account_ref
            assert current.actor.organization_context_ref == "org-a"
            assert current.role is AccountRole.ORGANIZATION_ADMIN
    assert parent_reads == ([(_REF, bytes(32))] if case == "wrong_digest" else [])


def _resolve_from_empty_network(
    installation: WorkbenchInstallation,
    runtime_database: PostgresDatabase,
    session: AccountSession,
    account_ref: str,
    request: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 fork 前已关闭全部 PG 连接；子进程只发送受限帧，宿主线程独立查询并撤权。"""
    from knowledge_base.workers.content_task_broker_once import _enter_empty_network_namespace_v1

    def now() -> int:
        return time.clock_gettime_ns(time.CLOCK_BOOTTIME)

    async def disable() -> None:
        database = PostgresDatabase(runtime_database.profile)
        await database.astart()
        try:
            await AccountStore(database).update_identity(
                session,
                account_ref=account_ref,
                organization_context_ref="org-a",
                department_ref="research",
                role=AccountRole.ORGANIZATION_ADMIN,
                enabled=False,
                expected_authorization_revision=1,
            )
        finally:
            await database.aclose()

    observed: list[str] = []
    host_namespace, launcher_pid = os.readlink("/proc/self/ns/net"), os.getpid()

    def resolve(**_arguments: object) -> ManagementAccessContextV1 | None:
        observed.append(os.readlink("/proc/self/ns/net"))
        result = asyncio.run(
            operation_authority.resolve_operation_authority(request, installation_file=installation.installation_path)
        )
        if len(observed) == 1:
            asyncio.run(disable())
        return result

    monkeypatch.setattr(relay_module, "resolve_operation_authority_v1", resolve)
    started = now() - 1
    operation = ImportOperationIdentityV1(_REF, started, started + 691_200_000_000_000)
    relay = relay_module.OperationAuthorityRelayV1(
        operation=operation, deployment_paths=PRODUCTION_DEPLOYMENT_PATHS_V1, boottime_ns=now
    )
    child = os.fork()
    if child == 0:
        try:
            relay._server.close()
            client = relay_module.OperationAuthorityRelayClientV1(
                relay._child, operation=operation, launcher_pid=launcher_pid, boottime_ns=now
            )
            _enter_empty_network_namespace_v1(launcher_pid=launcher_pid)
            assert os.readlink("/proc/self/ns/net") != host_namespace
            assert len(Path("/proc/net/route").read_text().splitlines()) <= 1
            current = client.resolve(operation_ref=_REF, request_digest="sha256:" + _DIGEST.hex())
            assert current is not None and current.actor.user_account_ref == account_ref
            assert client.resolve(operation_ref=_REF, request_digest="sha256:" + _DIGEST.hex()) is None
            client.close()
        except BaseException:
            os._exit(1)
        os._exit(0)
    try:
        relay.start(broker_pid=child)
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0
        assert observed == [host_namespace, host_namespace]
    finally:
        relay.close()


def test_host_readers_have_only_their_domain_select_privileges(
    postgres_identity_reader_database: PostgresDatabase,
    postgres_upload_reader_database: PostgresDatabase,
) -> None:
    """验证真实角色 ACL 而非仅依赖事务只读选项；账户与上传 helper 均无 DML 和对方域权限。"""

    async def scenario() -> None:
        for database, own, other in (
            (postgres_identity_reader_database, "wb_identity.account", "wb_upload.upload"),
            (postgres_upload_reader_database, "wb_upload.upload", "wb_identity.account"),
        ):
            await database.astart()
            try:
                async with database.transaction() as tx:
                    row = await tx.fetch_one(
                        "SELECT has_table_privilege(current_user,%s,'SELECT') AS own_read, "
                        "has_table_privilege(current_user,%s,"
                        "'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') AS own_write, "
                        "has_table_privilege(current_user,(SELECT c.oid FROM pg_catalog.pg_class c "
                        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relname=%s),"
                        "'SELECT') AS other_read",
                        (own, own, *other.split(".")),
                    )
                    assert row == {"own_read": True, "own_write": False, "other_read": False}
            finally:
                await database.aclose()

    asyncio.run(scenario())
