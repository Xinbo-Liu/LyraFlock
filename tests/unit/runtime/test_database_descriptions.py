"""说明资源的准确定位、覆盖差异及离线检索，不以字段数量或汉字匹配代替语义复核。"""

import asyncio
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.storage.descriptions import (
    DATABASE_DESCRIPTION_RESOURCES,
    DescriptionCatalog,
    ObjectDescription,
    ObservedObject,
    compare_descriptions,
    parse_description_catalog,
    postgres_comment_literal,
)
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.postgres import descriptions as application_descriptions_module
from app.infrastructure.postgres.connection import PostgresTransaction
from app.infrastructure.postgres.contracts import PostgresProfile
from app.infrastructure.postgres.descriptions import inspect_application_descriptions
from knowledge_base.adapters.postgres import descriptions as postgres_descriptions_module
from knowledge_base.adapters.postgres import migrations as postgres_migrations
from knowledge_base.adapters.qdrant import descriptions as qdrant_descriptions_module
from knowledge_base.adapters.qdrant.control_client import QdrantControlClientV1, QdrantControlError
from knowledge_base.adapters.qdrant.descriptions import (
    METADATA_KEY,
    METADATA_PREFIX,
    collection_description_metadata,
    collection_description_patch,
    sync_qdrant_descriptions,
)
from knowledge_base.domain.foundation.collection_identity import CollectionKind
from scripts.operations import database_descriptions
from scripts.operations.database_descriptions import load_catalogs, main


def test_overloads_and_qualified_objects_remain_distinct() -> None:
    """相同函数名的不同签名和不同表的同名约束不会互相覆盖。"""
    identities = [
        ("function", "scope.lookup(uuid)"),
        ("function", "scope.lookup(text)"),
        ("constraint", "scope.first.valid"),
        ("constraint", "scope.second.valid"),
    ]
    objects = [
        {
            "kind": kind,
            "identity": identity,
            "description": "核验所属记录的访问条件。",
            "sources": ["src/owner.py#read"],
        }
        for kind, identity in identities
    ]
    document = {"schema": "databaseDescriptions/v1", "store": "test", "objects": objects}
    payload = json.dumps(document, ensure_ascii=False).encode("utf-8")
    catalog = parse_description_catalog(payload, store="test")
    assert len(catalog.select(kind="function")) == 2
    assert len(catalog.select(identity="scope.first.valid")) == 1
    assert len(catalog.select(query="访问条件")) == 4
    objects.append(objects[0])
    with pytest.raises(ValueError, match="身份重复"):
        parse_description_catalog(json.dumps(document).encode(), store="test")


def test_missing_dangling_and_changed_are_independent() -> None:
    """说明缺失、已删除对象的悬空说明与文字变化分别报告。"""
    expected = (
        ObjectDescription("column", "items.name", "资料名称；来自导入请求。", ("src/items.py",)),
        ObjectDescription("table", "removed", "旧记录。", ("src/items.py",)),
    )
    observed = (
        ObservedObject("column", "items.name", "text", "名称"),
        ObservedObject("table", "items", "table", None),
    )
    difference = compare_descriptions(expected, observed)
    assert difference.missing == (("table", "items"),)
    assert difference.dangling == (("table", "removed"),)
    assert difference.changed == (expected[0],)
    assert not difference.complete


def test_comment_literal_preserves_chinese_quotes_and_backslash() -> None:
    """原生 COMMENT 字面量保持中文和引号，拒绝 PostgreSQL 无法表达的 NUL。"""
    assert postgres_comment_literal("中文'\\路径") == "E'中文''\\\\路径'"
    assert postgres_comment_literal(None) == "NULL"
    with pytest.raises(ValueError, match="NUL"):
        postgres_comment_literal("\0")


def test_qdrant_merge_patch_preserves_other_keys_and_removes_own_obsolete_keys() -> None:
    """PATCH 合并接口必须显式删除旧键，已同步时不重复写入。"""
    metadata = {"operator": {"team": "search"}, METADATA_PREFIX + "v0": {"old": True}}
    patch = collection_description_patch(metadata, "retrieval")
    assert "operator" not in patch
    assert patch[METADATA_PREFIX + "v0"] is None
    assert patch[METADATA_KEY] == collection_description_metadata("retrieval")[METADATA_KEY]
    assert (
        collection_description_patch({**collection_description_metadata("retrieval"), "operator": 1}, "retrieval") == {}
    )
    assert metadata["operator"] == {"team": "search"}


def test_offline_query_reports_unverified_live_state(capsys: pytest.CaptureFixture[str]) -> None:
    """离线查询不把当前资源误报为现场已完成同步。"""
    assert main(["show", "--store", "qdrant", "credentials.credential_ref"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["mode"] == "offline"
    assert output["metadata_status"] == "not_verified"
    assert output["stores"][0]["objects"][0]["identity"] == "credentials.credential_ref"


def test_packaged_offline_list_reads_shared_domains_without_database_drivers(tmp_path: Path) -> None:
    """按正式包的导入布局，从源码树外使用标准库读取各共享域。"""
    root = Path(__file__).resolve().parents[3]
    result = subprocess.run(
        [sys.executable, "-BS", "-m", database_descriptions.__name__, "list", "--kind", "schema"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONUTF8": "1", "PYTHONPATH": os.pathsep.join((str(root), str(root / "src")))},
        capture_output=True, check=True, timeout=10,
    )
    report = json.loads(result.stdout)
    stores = {entry["store"]: entry["objects"] for entry in report["stores"]}
    for name in ("conversation", "application_operations", "workbench_accounts", "workbench_uploads", "workbench_ocr"):
        assert stores[name]
    assert report["mode"] == "offline"


@pytest.fixture
def knowledge_description_connection(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """替换安装、作业及数据库传输，实例内结构比较、说明选择和同步判定走正式实现。"""
    from deploy.knowledge_base import install_linux
    from knowledge_base.adapters.postgres import connection as postgres_connection
    from knowledge_base.cli.database_descriptions import execute_description_operation, parse_description_request
    from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1

    resources = KnowledgeInstanceResourcesV1.create(
        instance_id="description-review", source_commit="a" * 40, operator_gid=1000, endpoint_profile="production",
    )
    monkeypatch.setattr(database_descriptions, "load_catalogs", MagicMock(side_effect=FileNotFoundError))
    monkeypatch.setattr(install_linux.KnowledgeInstallation, "read_installed", lambda _path: SimpleNamespace(
        instance_resources=resources, source_commit="a" * 40,
    ))
    monkeypatch.setattr(install_linux, "run_database_description_job", lambda _installation, request:
        execute_description_operation(
            endpoints=KnowledgeServiceEndpointsV1.from_instance(resources), request=parse_description_request(request),
        ))
    connection = MagicMock()
    connection.autocommit = False
    connection.cursor.return_value.__enter__.return_value.fetchone.return_value = (180000,)
    opener = MagicMock()
    opener.return_value.__enter__.return_value = connection
    monkeypatch.setattr(postgres_connection, "open_postgres_transaction_connection", opener)
    return connection


@pytest.mark.usefixtures("knowledge_description_connection")
@pytest.mark.parametrize("cleanup_unknown", (True, False))
def test_description_cli_preserves_only_verified_cleanup_identity(
    cleanup_unknown: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """公开入口保留清理异常的完整容器定位，其他异常原文和私密路径仍不进入回执。"""
    from deploy.knowledge_base import install_linux
    from deploy.temporary_container import TemporaryContainerCleanupError

    container_id = "d" * 64
    private_path = "/private/instance-credentials"
    error = TemporaryContainerCleanupError(container_id) if cleanup_unknown else RuntimeError(private_path)
    monkeypatch.setattr(install_linux, "run_database_description_job", MagicMock(side_effect=error))
    assert main(["check", "--store", "qdrant", "--instance-config", "/installed.json"]) == 1
    captured = capsys.readouterr()
    output = json.loads(captured.out)
    assert output["store"] == "qdrant" and output["status"] == "not_verified"
    assert output["coverage_status"] == output["metadata_status"] == "not_verified"
    assert output["error_type"] == type(error).__name__
    assert private_path not in captured.out and not captured.err
    if cleanup_unknown:
        assert output["container_id"] == container_id and output["cleanup_status"] == "unknown"
    else:
        assert "container_id" not in output and "cleanup_status" not in output


@pytest.mark.parametrize("failure", ("drift", "unavailable"))
def test_qdrant_prerequisite_failure_preserves_target_without_reading_postgres_comments(
    failure: str, knowledge_description_connection: MagicMock,
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """上游失败只说明集合尚未核验，不把Qdrant请求改报为PostgreSQL说明操作。"""
    snapshot = replace(postgres_migrations.locked_catalog_snapshot(), tables=())
    read = MagicMock(
        return_value=snapshot, side_effect=OSError("connection unavailable") if failure == "unavailable" else None,
    )
    comments = MagicMock(side_effect=AssertionError("Qdrant不应读取PostgreSQL全文注释"))
    monkeypatch.setattr(postgres_descriptions_module, "read_catalog_snapshot", read)
    monkeypatch.setattr(postgres_descriptions_module, "read_postgres_description_objects", comments)
    assert main(["check", "--store", "qdrant", "--instance-config", "/installed.json"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["store"] == "qdrant"
    assert output["metadata_status"] == output["coverage_status"] == "not_verified"
    if failure == "drift":
        assert output["prerequisite_store"] == "postgres"
        assert output["structure_status"] == "structure_drift"
        assert any(item.startswith("tables:") for item in output["structure_difference"]["missing"])
    comments.assert_not_called()
    cursor = knowledge_description_connection.cursor.return_value.__enter__.return_value
    assert cursor.execute.call_args_list[0].args == (
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",
    )


@pytest.mark.parametrize("binding", ("current", "missing_attempt", "wrong_collection"))
def test_qdrant_registered_collections_distinguish_active_and_historical_attempts(binding: str) -> None:
    """活动版本必须绑定已采用尝试；历史集合及空空间只提供归属，不宣称现场必然存在。"""
    space = "018f0a12-3457-7abc-8123-456789abcdef"
    empty_space = "018f0a12-3458-7abc-8123-456789abcdef"
    attempt = "018f0a12-3459-7abc-8123-456789abcdef"
    active = "kb_" + space.replace("-", "") + "_" + attempt.replace("-", "")
    historical = "kb_" + space.replace("-", "") + "_" + "a" * 32
    version = "018f0a12-345a-7abc-8123-456789abcdef"
    row: list[str | None] = [space, version, attempt, active, active, "active", "succeeded"]
    if binding == "missing_attempt":
        row[2] = row[4] = None
    elif binding == "wrong_collection":
        row[4] = historical
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.side_effect = [[(active,), (historical,)], [tuple(row), (empty_space, *([None] * 6))]]
    if binding == "current":
        registered = postgres_descriptions_module.registered_description_collections(connection)
        assert registered.required == frozenset({active})
        assert registered.kinds == {active: "retrieval", historical: "retrieval",
            "kb_credential_" + space.replace("-", ""): "credentials",
            "kb_credential_" + empty_space.replace("-", ""): "credentials"}
    else:
        with pytest.raises(postgres_descriptions_module.CollectionRegistrationNotReady, match=version):
            postgres_descriptions_module.registered_description_collections(connection)
    assert cursor.execute.call_args.args == ("RESET ROLE",)


def test_qdrant_missing_active_registration_reports_unverified_prerequisite(
    knowledge_description_connection: MagicMock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """活动指针存在而采用关系缺失时，命令明确报告控制库登记未就绪。"""
    monkeypatch.setattr(postgres_descriptions_module, "read_catalog_snapshot",
        lambda _connection: postgres_migrations.locked_catalog_snapshot())
    cursor = knowledge_description_connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.side_effect = [[], [("space", "active-version", None, None, None, None, None)]]
    assert main(["check", "--store", "qdrant", "--instance-config", "/installed.json"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["store"] == "qdrant" and output["status"] == "incomplete"
    assert output["prerequisite_store"] == "postgres" and output["registration_status"] == "not_verified"
    assert output["coverage_status"] == output["metadata_status"] == "not_verified"
    assert "active-version" in output["reason"] and "构建集合登记" in output["reason"]


def test_postgres_sync_reports_before_and_reread_differences(
    knowledge_description_connection: MagicMock, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """同一次真实同步判定分别输出写前与回读差异，避免current仍携带待写数量。"""
    catalog = postgres_descriptions_module.postgres_descriptions()
    target = next(item for item in catalog.objects if item.kind == "table")
    before = tuple(postgres_descriptions_module.PostgresDescriptionObject(
        ObservedObject(item.kind, item.identity, "", None if item == target else item.description),
        "kb_catalog_owner" if item.identity.startswith("kb_catalog.") else "kb_control_owner",
        "TABLE " + item.identity if item == target else "", None,
    ) for item in catalog.objects if item.kind != "role")
    after = tuple(replace(item, observed=replace(item.observed, comment=target.description))
        if item.observed.key == target.key else item for item in before)
    snapshot = postgres_migrations.locked_catalog_snapshot()
    monkeypatch.setattr(postgres_descriptions_module, "read_catalog_snapshot", lambda _connection: snapshot)
    monkeypatch.setattr(postgres_migrations, "read_catalog_snapshot", lambda _connection: snapshot)
    monkeypatch.setattr(postgres_descriptions_module, "read_postgres_description_objects",
        MagicMock(side_effect=(before, before, after)))
    assert main(["sync", "--store", "postgres", "--instance-config", "/installed.json", "--apply"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["before_difference"]["changed_count"] == output["applied_count"] == 1
    assert output["difference"]["changed_count"] == 0
    assert output["metadata_status"] == "current"
    cursor = knowledge_description_connection.cursor.return_value.__enter__.return_value
    statements = [call.args[0] for call in cursor.execute.call_args_list]
    assert statements[0] == "SET TRANSACTION ISOLATION LEVEL READ COMMITTED"
    assert not any("REPEATABLE READ" in statement or "READ ONLY" in statement for statement in statements)
    assert sum(statement.startswith("COMMENT ON ") for statement in statements) == 1


def test_qdrant_description_change_only_updates_its_collection_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    """修订凭据说明只改变凭据模板，已同步的检索集合不产生无关写入。"""
    retrieval = collection_description_metadata("retrieval")
    credentials = collection_description_metadata("credentials")
    original = qdrant_descriptions_module.qdrant_descriptions()
    objects = [item.to_document() for item in original.objects]
    target = next(item for item in objects if item["identity"] == "credentials.state")
    target["description"] = str(target["description"]) + "；由控制任务回读核验。"
    revised = parse_description_catalog(json.dumps({
        "schema": "databaseDescriptions/v1", "store": "qdrant", "objects": objects,
    }, ensure_ascii=False).encode(), store="qdrant")
    assert revised.digest != original.digest
    monkeypatch.setattr(qdrant_descriptions_module, "qdrant_descriptions", lambda: revised)
    assert collection_description_metadata("retrieval") == retrieval
    assert collection_description_patch(retrieval, "retrieval") == {}
    assert collection_description_patch(credentials, "credentials") == collection_description_metadata("credentials")
    assert collection_description_metadata("credentials") != credentials


@pytest.mark.parametrize(("coverage_status", "exit_code"), (("complete", 0), ("incomplete", 1)))
def test_offline_check_uses_one_observation_for_report_and_exit(
    coverage_status: str,
    exit_code: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """退出状态采用已输出的同一份检查结果，不能因再次读取而与报告矛盾。"""
    calls: list[str] = []
    report: dict[str, object] = {"store": "qdrant", "coverage_status": coverage_status}

    def observe(catalog: DescriptionCatalog) -> dict[str, object]:
        """记录每次观察，并在重复读取时返回相反的完整性结果。"""
        calls.append(catalog.store)
        if len(calls) > 1:
            return {"store": catalog.store, "coverage_status": "complete" if exit_code else "incomplete"}
        return report

    monkeypatch.setattr(database_descriptions, "check_offline", observe)
    assert main(["check", "--store", "qdrant"]) == exit_code
    output = json.loads(capsys.readouterr().out)
    assert output["stores"] == [report]
    assert calls == ["qdrant"]


@pytest.mark.parametrize("comment", (None, "   ", "过时说明", "资料名称；来自导入请求。"))
def test_application_inspection_preserves_native_comment_difference(comment: str | None) -> None:
    """应用适配器保留系统目录实际读到的空、空白和旧注释，不把结构有效等同于文案一致。"""
    expected = ObjectDescription("table", "items", "资料名称；来自导入请求。", ("src/items.py",))
    connection = MagicMock(spec=PostgresTransaction)
    connection.fetch_one = AsyncMock(return_value=None)

    async def fetch_all(statement: str, parameters: object = ()) -> list[dict[str, object]]:
        if "FROM objects ORDER BY kind,identity" in statement:
            return [{"kind": "table", "identity": "items", "definition": "table", "comment": comment,
                     "parent": None, "owner": "migration", "address": 'TABLE "app_core"."items"',
                     "derived_kind": None, "derived_identity": None}]
        return []

    connection.fetch_all = fetch_all
    database = MagicMock(spec=PostgresDatabase)
    database.profile = SimpleNamespace(domain="app_core", storage_generation="generation")
    database.transaction.return_value.__aenter__.return_value = connection
    result = asyncio.run(inspect_application_descriptions(
        database, domain="app_core", version=1, fingerprint="baseline",
        catalog=DescriptionCatalog("conversation", (expected,), "description"),
    ))
    assert result.difference.complete
    assert result.difference.changed == (() if comment == expected.description else (expected,))
    assert result.objects[0].comment == comment
    assert result.status == "structure_drift"
    connection.execute.assert_awaited_once_with("SET LOCAL search_path = app_core, app_ops, pg_catalog")


@pytest.mark.parametrize("fault", (None, "structure", "coverage", "owner", "readback"))
def test_application_native_sync_requires_current_scope_and_rereads_comments(
    fault: str | None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录替身验证写入边界与回执；不作为真实 PostgreSQL 事务、权限或 SQL 语法的证据。"""
    profile = PostgresProfile(
        instance_id="instance", database_id="database", storage_generation="generation", domain="app_ops",
        host="postgres", hostaddr="127.0.0.1", port=5432, dbname="application", user="migration",
        password="test-secret", sslmode="disable", purpose="migration",
    )
    schema = ObjectDescription("schema", "app_core", "会话域。", ("src/schema.py",))
    table = ObjectDescription("table", "items", "中文'\\路径 100%", ("src/items.py",))
    catalog = parse_description_catalog(json.dumps({
        "schema": "databaseDescriptions/v1", "store": "conversation",
        "objects": [item.to_document() for item in ((schema,) if fault == "coverage" else (schema, table))],
    }, ensure_ascii=False).encode(), store="conversation")
    comments = {schema.key: schema.description, table.key: "旧说明"}
    written: list[str] = []
    transaction = MagicMock(spec=PostgresTransaction)

    async def fetch_one(statement: str, _parameters: object = ()) -> dict[str, object]:
        if "FROM app_ops.database_identity" in statement:
            return {key: getattr(profile, key) for key in ("instance_id", "database_id", "storage_generation")}
        return {"schema_version": 2 if fault == "structure" else 1, "schema_fingerprint": "ddl",
                "storage_generation": "generation", "catalog_fingerprint": "catalog"}

    async def fetch_all(_statement: str, _parameters: object = ()) -> list[dict[str, object]]:
        return [{
            "kind": item.kind, "identity": item.identity, "definition": "schema object",
            "comment": comments[item.key], "parent": None,
            "owner": "foreign_owner" if fault == "owner" else "migration",
            "address": 'SCHEMA "app_core"' if item == schema else 'TABLE "app_core"."items"',
            "derived_kind": None, "derived_identity": None,
        } for item in (schema, table)]

    async def execute(statement: str, _parameters: object = ()) -> int:
        if statement.startswith("COMMENT ON "):
            written.append(statement)
            assert statement == "COMMENT ON TABLE \"app_core\".\"items\" IS E'中文''\\\\路径 100%%'"
            if fault != "readback":
                comments[table.key] = table.description
        return 0

    transaction.fetch_one = AsyncMock(side_effect=fetch_one)
    transaction.fetch_all = AsyncMock(side_effect=fetch_all)
    transaction.execute = AsyncMock(side_effect=execute)
    monkeypatch.setattr(application_descriptions_module, "catalog_fingerprint", AsyncMock(return_value="catalog"))

    async def scenario() -> None:
        async def sync(apply: bool) -> application_descriptions_module.ApplicationDescriptionResult:
            return await application_descriptions_module.sync_application_descriptions(
                transaction, profile=profile, domain="app_core", version=1, fingerprint="ddl",
                catalog=catalog, apply=apply,
            )

        if fault in {"structure", "coverage"}:
            preview = await sync(False)
            assert preview.applied_count == 0
            with pytest.raises(ValueError, match="structure_or_coverage_incomplete"):
                await sync(True)
        elif fault == "owner":
            with pytest.raises(ValueError, match="object_owner_mismatch"):
                await sync(True)
        elif fault == "readback":
            with pytest.raises(RuntimeError, match="readback_mismatch"):
                await sync(True)
        else:
            preview = await sync(False)
            assert preview.inspection.difference.changed == (table,) and not written
            applied = await sync(True)
            assert applied.applied_count == len(preview.inspection.difference.changed) == 1
            assert applied.remaining_difference.complete and not applied.remaining_difference.changed
            assert (await sync(True)).applied_count == 0
        assert len(written) == (1 if fault in {None, "readback"} else 0)

    asyncio.run(scenario())


@pytest.mark.parametrize(("store", "domain"), [
    (store, resource.application_domain) for store, resource in DATABASE_DESCRIPTION_RESOURCES.items()
    if resource.application_domain is not None
])
def test_application_offline_check_does_not_invent_catalog_coverage(store: str, domain: str) -> None:
    """无现场连接时仍核语义资源，不把当前 DDL 文本当成实际结构已安装或覆盖完成。"""
    report = database_descriptions.check_offline(load_catalogs(store)[0][0])
    assert report["coverage_status"] == report["structure_status"] == "not_verified"
    assert report["domain"] == domain


@pytest.mark.parametrize(
    "arguments",
    (
        ["check", "--store", "workbench_accounts", "--instance-config", "/knowledge.json"],
        ["check", "--store", "postgres", "--workbench-config", "/workbench.json"],
        ["sync", "--store", "auth", "--application-reader-profile", "/reader.json", "--apply"],
    ),
)
def test_description_cli_rejects_cross_owner_configuration(arguments: list[str]) -> None:
    """应用域、知识 PostgreSQL 和 Qdrant 使用不同实例身份；不得把另一域配置静默忽略。"""
    with pytest.raises(SystemExit) as caught:
        main(arguments)
    assert caught.value.code == 2


@pytest.mark.parametrize("arguments", (
    ["check", "--store", "postgres", "--kind", "column", "--query", "不存在的说明"],
    ["sync", "--store", "postgres", "--kind", "column", "--query", "不存在的说明"],
    ["show", "--store", "qdrant", " \t"],
))
def test_description_cli_rejects_invalid_scope_before_reading_resources(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """整库操作须覆盖完整范围，单对象查询须给出明确身份。"""
    def unexpected_read(store: str | None = None) -> None:
        pytest.fail("无效筛选参数必须在读取资源或连接实例前拒绝")

    monkeypatch.setattr(database_descriptions, "load_catalogs", unexpected_read)
    with pytest.raises(SystemExit) as caught:
        main(arguments)
    assert caught.value.code == 2


def test_knowledge_job_rejects_blank_show_identity() -> None:
    """实例内入口也在连接存储前核对单对象身份。"""
    from knowledge_base.cli.database_descriptions import parse_description_request

    with pytest.raises(ValueError, match="^database_description_identity_invalid$"):
        parse_description_request({
            "store": "postgres", "command": "show", "apply": False, "identity": " \t", "kind": "", "query": "",
        })


class _MetadataClient(QdrantControlClientV1):
    """模拟 Qdrant 逐键合并和一次中断；不模拟点写入或集合创建。"""

    def __init__(self) -> None:
        self.names: tuple[str, ...] = ("kb_credential_" + "1" * 32, "kb_credential_" + "2" * 32)
        self.metadata: dict[str, dict[str, object]] = {
            name: {"operator": "保留", METADATA_PREFIX + "v0": {"obsolete": True}} for name in self.names
        }
        self.vectors: dict[str, dict[str, object]] = dict.fromkeys(self.names, {})
        self.fail_next = self.names[1]
        self.patches: list[str] = []

    def request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, object] | None = None,
        bearer: str | None = None,
        allowed_statuses: frozenset[int] = frozenset({200}),
    ) -> tuple[int, Mapping[str, object] | None]:
        if path == "/collections":
            return 200, {"result": {"collections": [{"name": name} for name in self.names]}}
        name = path.removeprefix("/collections/")
        if method == "PATCH":
            assert body is not None
            metadata = self.metadata[name]
            assert isinstance(metadata, dict)
            patch = body["metadata"]
            assert isinstance(patch, dict)
            for key, value in patch.items():
                if value is None:
                    metadata.pop(key, None)
                else:
                    metadata[key] = value
            self.patches.append(name)
            return 200, {"status": "ok", "result": True}
        assert method == "GET"
        if name == self.fail_next and name in self.patches:
            self.fail_next = ""
            raise QdrantControlError("qdrant readback unavailable")
        return 200, {
            "status": "ok",
            "result": {
                "config": {
                    "params": {"vectors": self.vectors[name], "sparse_vectors": {}},
                    "metadata": deepcopy(self.metadata[name]),
                },
                "payload_schema": {},
            },
        }


def test_qdrant_interruption_reports_pending_and_idempotent_retry() -> None:
    """补丁已生效而回读中断时保留未核验状态，重试先观察且不重写已一致的集合。"""
    client = _MetadataClient()
    registered: dict[str, CollectionKind] = dict.fromkeys(client.names, "credentials")
    first = sync_qdrant_descriptions(client, registered, required=frozenset(), apply=True)
    assert first["status"] == "incomplete"
    assert first["completed"] == [client.names[0]]
    assert first["pending"] == [client.names[1]]
    assert first["verified_count"] == 1
    second = sync_qdrant_descriptions(client, registered, required=frozenset(), apply=True)
    assert second["applied_count"] == 0 and second["status"] == "current" and second["verified_count"] == 2
    assert client.patches == list(client.names)
    for metadata in client.metadata.values():
        assert isinstance(metadata, dict) and metadata["operator"] == "保留"
        assert METADATA_PREFIX + "v0" not in metadata


def test_qdrant_structure_drift_stops_writes_before_first_patch() -> None:
    """未知集合结构只报告漂移；批次预检未通过时不提前修改其他集合。"""
    client = _MetadataClient()
    client.vectors[client.names[1]] = {"unexpected": {}}
    result = sync_qdrant_descriptions(
        client, dict.fromkeys(client.names, "credentials"), required=frozenset(), apply=True,
    )
    assert result["status"] == "incomplete"
    assert result["applied_count"] == 0
    assert result["pending"] == list(client.names)
    assert client.patches == []


@pytest.mark.parametrize("scope", ("active", "retired", "empty_space"))
def test_qdrant_absent_collections_report_required_and_verified_scope(scope: str) -> None:
    """必需集合缺席不能为current；历史回收和空空间仍明确报告实查为零。"""
    client = _MetadataClient()
    unowned = "kb_credential_" + "f" * 32
    client.names = (unowned,)
    credential = "kb_credential_" + "1" * 32
    retrieval = "kb_" + "1" * 32 + "_" + "a" * 32
    registered: dict[str, CollectionKind] = {credential: "credentials"}
    if scope != "empty_space":
        registered[retrieval] = "retrieval"
    required = frozenset({retrieval}) if scope == "active" else frozenset()
    receipt = sync_qdrant_descriptions(client, registered, required=required, apply=True)
    assert receipt["status"] == ("incomplete" if scope == "active" else "current")
    assert receipt["registered_count"] == receipt["absent_count"] == len(registered)
    assert receipt["registered_collections"] == receipt["absent_registered"] == sorted(registered)
    assert receipt["required_count"] == len(required)
    assert receipt["required_collections"] == receipt["absent_required"] == sorted(required)
    assert receipt["verified_count"] == 0 and receipt["verified_collections"] == []
    assert receipt["pending"] == sorted(required) and receipt["unowned_collections"] == [unowned]
    assert receipt["applied_count"] == 0 and client.patches == []
    if scope == "active":
        assert receipt["collections"] == [{"identity": retrieval, "kind": "retrieval", "status": "not_verified",
            "structure_status": "not_verified", "reason": "活动知识版本必需的集合缺席"}]
