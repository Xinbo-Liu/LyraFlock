"""真实 PostgreSQL 测试的实例绑定与重建 fixture，不提供内存 SQL 替身或隐式跳过。"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from agent_contracts.deployment.postgres_roles import ApplicationDeploymentKind
    from app.infrastructure.postgres import PostgresDatabase, PostgresProfile, PostgresTransaction
    from tests.postgres_resources import PostgresTestResource, PostgresTestScope
    from tests.postgres_schema_snapshots import PostgresSchemaSnapshots

_PHASE_TIMINGS: dict[str, tuple[int, float, float]] = {}


def _add_phase(label: str, count: int, elapsed: float, maximum: float) -> None:
    """合并本进程或 worker 回传的数据库准备计时。"""
    calls, total, longest = _PHASE_TIMINGS.get(label, (0, 0.0, 0.0))
    _PHASE_TIMINGS[label] = (calls + count, total + elapsed, max(longest, maximum))


def _record_phase(label: str, started: float) -> float:
    """汇总阶段的次数和耗时，返回下一阶段的起点。"""
    finished = perf_counter()
    elapsed = finished - started
    _add_phase(label, 1, elapsed, elapsed)
    return finished


def pytest_sessionfinish(session: pytest.Session) -> None:
    """让并行准出的控制进程也能报告数据库准备成本。"""
    worker = getattr(session.config, "workeroutput", None)
    if worker is not None and _PHASE_TIMINGS:
        worker["lyraflock_postgres_timings"] = _PHASE_TIMINGS


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: object) -> None:
    """累加正常返回的计时；异常 worker 的终态由资源报告处理。"""
    for label, timing in getattr(node, "workeroutput", {}).get("lyraflock_postgres_timings", {}).items():
        _add_phase(label, *timing)


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    """输出本轮 PostgreSQL 准备阶段的调用次数、累计耗时和最大耗时。"""
    if not _PHASE_TIMINGS:
        return
    terminalreporter.section('PostgreSQL 测试数据库准备耗时')
    for label, (count, total, maximum) in sorted(_PHASE_TIMINGS.items()):
        terminalreporter.write_line(f'{label}: count={count} total={total:.3f}s max={maximum:.3f}s')


def reject_statement(monkeypatch: pytest.MonkeyPatch, prefix: str) -> None:
    """在指定修改边界执行真实失败 SQL，验证此前写入接受同一个事务回滚。"""
    from app.infrastructure.postgres import PostgresTransaction

    original = PostgresTransaction.execute

    async def execute(tx: PostgresTransaction, sql: str, params: tuple[object, ...] = ()) -> int:
        if sql.lstrip().upper().startswith(prefix):
            return await original(tx, "SELECT 1/0")
        return await original(tx, sql, params)

    monkeypatch.setattr(PostgresTransaction, "execute", execute)


async def _reset_test_database(
    resource: PostgresTestResource, *,
    deployment_kind: ApplicationDeploymentKind,
    snapshots: PostgresSchemaSnapshots | None = None,
) -> dict[str, PostgresProfile]:
    """按部署职责还原本 worker 的初始状态，首次安装使用正式迁移和授权入口。"""
    from agent_contracts.deployment.postgres_roles import application_domains, application_role_contracts
    from app.infrastructure.postgres import utc_microseconds
    from app.infrastructure.postgres.connection import open_installation_transaction
    from app.infrastructure.postgres.migration import install_database
    from scripts.operations.application_schema import application_schema_bundles
    from scripts.operations.runtime.application_postgres import grant_application_roles

    profiles = dict(resource.profiles)
    admin = profiles["admin"]
    roles = {}
    selected_profiles = {}
    for key in application_role_contracts(deployment_kind):
        profile_key = "admin" if key == "migration" else key
        profile = profiles[profile_key]
        roles[key] = profile.user
        selected_profiles[profile_key] = profile
    if snapshots is None:
        phase_started = perf_counter()
        async with open_installation_transaction(admin) as connection:
            phase_started = _record_phase('connection', phase_started)
            schemas = ",".join(sorted(application_domains("workbench")))
            await connection.execute(f"DROP SCHEMA IF EXISTS {schemas} CASCADE")
        _record_phase('drop_schemas', phase_started)
        if resource.scope == "exclusive_cluster":
            # 物理用例在独占集群中退休旧关系。
            phase_started = perf_counter()
            async with open_installation_transaction(admin) as connection:
                phase_started = _record_phase('connection', phase_started)
                await connection.execute("CHECKPOINT")
            _record_phase('checkpoint', phase_started)

    async def publish_fixture(connection: PostgresTransaction) -> None:
        await grant_application_roles(connection, deployment_kind=deployment_kind, roles=roles)
        # 业务测试使用确定的正常容量；容量边界用例自行覆盖样本，不依赖测试宿主磁盘水位。
        await connection.execute(
            "INSERT INTO app_ops.capacity_sample VALUES (1,%s,%s,%s,%s)",
            (admin.instance_id, 100 * 1024**3, 80 * 1024**3, utc_microseconds(datetime.now(UTC))),
        )
        await connection.execute("UPDATE app_ops.database_identity SET state='ready' WHERE singleton=1")

    installation = snapshots.installation(deployment_kind) if snapshots is not None else nullcontext(admin)
    with installation as target:
        if target is not None:
            phase_started = perf_counter()
            await install_database(
                target, deployment_kind=deployment_kind, bundles=application_schema_bundles(deployment_kind),
                finalize=publish_fixture,
            )
            _record_phase('migration_and_publication', phase_started)
    if snapshots is not None:
        phase_started = perf_counter()
        snapshots.restore(deployment_kind)
        async with open_installation_transaction(admin) as connection:
            await connection.execute("UPDATE app_ops.capacity_sample SET observed_at_us=%s",
                                     (utc_microseconds(datetime.now(UTC)),))
        _record_phase("schema_restore", phase_started)
    return selected_profiles


@pytest.fixture(scope="session")
def postgres_test_resources(
    request: pytest.FixtureRequest,
) -> dict[tuple[PostgresTestScope, str], PostgresTestResource]:
    """读取显式分用途绑定；缺资源失败，不把数据库级绑定提升为独占集群。"""
    if request.config.getoption("--local-test-resources", default="all") == "portable":
        pytest.fail("轻量测试出现未声明的动态 PostgreSQL 依赖；必须修正资源分类，不能隐式连接或跳过")
    manifest_path = os.environ.get("LYRAFLOCK_TEST_POSTGRES_BINDINGS")
    if not manifest_path:
        pytest.fail("真实 PostgreSQL 测试需要显式 LYRAFLOCK_TEST_POSTGRES_BINDINGS；测试绑定不可省略")
    from tests.postgres_resources import load_postgres_test_resources

    return load_postgres_test_resources(Path(manifest_path))


def _worker_resource(
    request: pytest.FixtureRequest, resources: dict[tuple[PostgresTestScope, str], PostgresTestResource],
    scope: PostgresTestScope,
) -> PostgresTestResource:
    """从 pytest 的真实 worker 身份选择同一用途，不回退到 main 或另一种资源。"""
    worker = getattr(request.config, "workerinput", {}).get("workerid", "main")
    if (scope, worker) not in resources:
        pytest.fail(f"PostgreSQL 测试资源缺少当前 worker 的 {scope} 绑定")
    return resources[(scope, worker)]


@contextmanager
def _postgres_event_loop_policy() -> Iterator[None]:
    """Windows 的真实 Psycopg 连接使用 Selector；退出时恢复调用者策略。"""
    previous = asyncio.get_event_loop_policy()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        yield
    finally:
        asyncio.set_event_loop_policy(previous)


@pytest.fixture(scope="session")
def postgres_test_binding(
    request: pytest.FixtureRequest,
    postgres_test_resources: dict[tuple[PostgresTestScope, str], PostgresTestResource],
) -> PostgresTestResource:
    """普通事务测试只核对自己的数据库身份；允许其他 worker 使用同一集群的不同数据库。"""
    from tests.postgres_resources import preflight_postgres_test_resource

    resource = _worker_resource(request, postgres_test_resources, "database")
    with _postgres_event_loop_policy():
        asyncio.run(preflight_postgres_test_resource(resource))
    return resource


@pytest.fixture
def postgres_exclusive_cluster_binding(
    request: pytest.FixtureRequest,
    postgres_test_resources: dict[tuple[PostgresTestScope, str], PostgresTestResource],
) -> PostgresTestResource:
    """每个物理用例在重建 Schema 前实查独占集群、其他连接及同一 PGDATA。"""
    from tests.postgres_resources import preflight_postgres_test_resource

    resource = _worker_resource(request, postgres_test_resources, "exclusive_cluster")
    with _postgres_event_loop_policy():
        asyncio.run(preflight_postgres_test_resource(resource))
    return resource


@contextmanager
def _test_databases(
    resource: PostgresTestResource, *, deployment_kind: ApplicationDeploymentKind,
    snapshots: PostgresSchemaSnapshots | None = None,
) -> Iterator[dict[str, PostgresDatabase]]:
    """共享 Schema 准备动作，不共享资源选择、业务状态或跨事件循环连接。"""
    from app.infrastructure.postgres import PostgresDatabase

    with _postgres_event_loop_policy():
        profiles = asyncio.run(_reset_test_database(resource, deployment_kind=deployment_kind, snapshots=snapshots))
        yield {domain: PostgresDatabase(profile) for domain, profile in profiles.items()}


@pytest.fixture
def postgres_test_deployment_kind() -> ApplicationDeploymentKind:
    """数据库级测试默认准备工作台完整职责，测试目录可显式选择正式应用职责。"""
    return "workbench"


@pytest.fixture(scope="session")
def postgres_schema_snapshots(postgres_test_binding: PostgresTestResource) -> Iterator[PostgresSchemaSnapshots | None]:
    """已登记测试容器的 worker 持有独立模板，外部角色绑定逐例安装。"""
    from tests.postgres_schema_snapshots import PostgresSchemaSnapshots

    with ExitStack() as cleanup:
        container = postgres_test_binding.template_container
        yield None if container is None else PostgresSchemaSnapshots(
            container, postgres_test_binding, cleanup,
        )


@pytest.fixture
def postgres_test_databases(
    postgres_test_binding: PostgresTestResource,
    postgres_test_deployment_kind: ApplicationDeploymentKind,
    postgres_schema_snapshots: PostgresSchemaSnapshots | None,
) -> Iterator[dict[str, PostgresDatabase]]:
    """重建数据库级测试的当前 worker 库，交付未启动连接池。"""
    with _test_databases(postgres_test_binding, deployment_kind=postgres_test_deployment_kind,
                         snapshots=postgres_schema_snapshots) as databases:
        yield databases


@pytest.fixture
def postgres_exclusive_cluster_databases(
    postgres_exclusive_cluster_binding: PostgresTestResource,
) -> Iterator[dict[str, PostgresDatabase]]:
    """仅向明确要求物理集群的测试交付对应职责池。"""
    with _test_databases(postgres_exclusive_cluster_binding, deployment_kind="workbench") as databases:
        yield databases


@pytest.fixture
def postgres_core_database(postgres_test_databases: dict[str, PostgresDatabase]) -> PostgresDatabase:
    """交付未启动的会话任务池。"""
    return postgres_test_databases["app_core"]




@pytest.fixture
def postgres_identity_database(postgres_test_databases: dict[str, PostgresDatabase]) -> PostgresDatabase:
    """交付未启动的账号池。"""
    return postgres_test_databases["wb_identity"]


@pytest.fixture
def postgres_upload_database(postgres_test_databases: dict[str, PostgresDatabase]) -> PostgresDatabase:
    """交付未启动的上传池。"""
    return postgres_test_databases["wb_upload"]


@pytest.fixture
async def workbench_identity_database(postgres_identity_database: PostgresDatabase) -> AsyncIterator[PostgresDatabase]:
    """在当前测试的事件循环内打开并关闭身份域连接池。"""
    async with postgres_identity_database as database:
        yield database


@pytest.fixture
async def workbench_upload_database(postgres_upload_database: PostgresDatabase) -> AsyncIterator[PostgresDatabase]:
    """在当前测试的事件循环内打开并关闭上传域连接池。"""
    async with postgres_upload_database as database:
        yield database


@pytest.fixture
def postgres_admin_database(postgres_test_databases: dict[str, PostgresDatabase]) -> PostgresDatabase:
    """交付未启动的测试迁移池，用于结构污染和权限验证。"""
    return postgres_test_databases["admin"]


@pytest.fixture
def postgres_identity_reader_database(postgres_test_databases: dict[str, PostgresDatabase]) -> PostgresDatabase:
    """独立账号只读角色；缺失绑定必须失败，不能借运行角色代替权限验证。"""
    if "identity_reader" not in postgres_test_databases:
        pytest.fail("真实 PG 测试缺少独立 identity_reader 角色")
    return postgres_test_databases["identity_reader"]


@pytest.fixture
def postgres_upload_reader_database(postgres_test_databases: dict[str, PostgresDatabase]) -> PostgresDatabase:
    """独立上传只读角色，不接受运行或维护身份作为测试替身。"""
    if "upload_reader" not in postgres_test_databases:
        pytest.fail("真实 PG 测试缺少独立 upload_reader 角色")
    return postgres_test_databases["upload_reader"]
