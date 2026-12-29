"""验证 PostgreSQL 基线 manifest、分片闭集与联合 DDL 身份。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

import knowledge_base.adapters.postgres.baseline_resources as baseline_resources
from knowledge_base.adapters.postgres.baseline_functions import baseline_function_rows, read_function_rows


def _manifest_document() -> dict[str, object]:
    """读取正式 manifest 的独立可修改 JSON 副本。"""

    raw: object = json.loads(
        baseline_resources.BASELINE_RESOURCE_ROOT.joinpath("manifest.json").read_text(encoding="utf-8")
    )
    assert isinstance(raw, dict)
    assert all(isinstance(key, str) for key in raw)
    return {key: value for key, value in raw.items() if isinstance(key, str)}


def _write_manifest(root: Path, document: dict[str, object]) -> None:
    """把测试 manifest 写成严格 UTF-8 JSON。"""

    root.mkdir()
    (root / "manifest.json").write_text(
        json.dumps(document, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )


def test_baseline_manifest_orders_exact_sql_closed_set() -> None:
    """正式目录的全部 SQL 必须且只能由 manifest 登记一次。"""

    manifest = baseline_resources.load_postgres_baseline_manifest_v2()
    resources = baseline_resources.postgres_baseline_resources_v1(manifest)

    assert tuple(resource.name for resource in resources) == manifest.part_names
    assert len(manifest.part_names) == len(set(manifest.part_names))
    assert frozenset(manifest.part_names) == frozenset(
        child.name
        for child in baseline_resources.BASELINE_RESOURCE_ROOT.iterdir()
        if child.is_file() and child.name.endswith(".sql")
    )


def test_baseline_prepare_and_ready_are_control_only_functions() -> None:
    """首次备份准备入口只授权控制服务，不能交给查询或导入角色。"""
    grants = baseline_resources.load_postgres_baseline_manifest_v2().function_grants
    operations = {"prepare_access_change_baseline_v1", "access_change_baseline_ready_v1"}
    assert operations <= grants["control_service"]
    assert operations.isdisjoint(grants["import_build_service"])
    assert operations.isdisjoint(grants["query_reader"])


def test_baseline_parts_reassemble_exact_resource_bytes() -> None:
    """基线按 manifest 原序逐字节拼接，不插入分隔符或修改 SQL。"""

    payload, resources = baseline_resources.read_postgres_baseline_bytes_v1()

    assert len(resources) == len(baseline_resources.load_postgres_baseline_manifest_v2().part_names)
    assert payload == b"".join(resource.read_bytes() for resource in resources)
    assert payload.startswith(b"-- ")
    assert payload.endswith(b"\n")


@pytest.mark.parametrize("extra_name", ("99_unregistered.sql", "notes.txt"))
def test_unregistered_baseline_resource_fails_closed(
    extra_name: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录出现任何未登记资源时都不得扫描、忽略或形成第二套维护入口。"""

    document = _manifest_document()
    document["parts"] = ["00_first.sql"]
    root = tmp_path / "baseline"
    _write_manifest(root, document)
    (root / "00_first.sql").write_text("SELECT 1;\n", encoding="utf-8")
    (root / extra_name).write_text("unregistered\n", encoding="utf-8")
    monkeypatch.setattr(baseline_resources, "BASELINE_RESOURCE_ROOT", root)

    manifest = baseline_resources.load_postgres_baseline_manifest_v2()
    with pytest.raises(baseline_resources.PostgresBaselineResourceError, match="资源目录闭集不一致"):
        baseline_resources.postgres_baseline_resources_v1(manifest)


def test_manifest_part_path_cannot_escape_baseline_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """manifest 只能登记扁平受控文件名，不能借相对路径读取目录外内容。"""

    document = _manifest_document()
    document["parts"] = ["../outside.sql"]
    root = tmp_path / "baseline"
    _write_manifest(root, document)
    monkeypatch.setattr(baseline_resources, "BASELINE_RESOURCE_ROOT", root)

    with pytest.raises(baseline_resources.PostgresBaselineResourceError, match="分片名称非法"):
        baseline_resources.load_postgres_baseline_manifest_v2()


def test_manifest_part_order_must_match_numeric_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """文件名前缀是维护者可见顺序，manifest 不得声明与其相反的第二套次序。"""

    document = _manifest_document()
    document["parts"] = ["20_second.sql", "10_first.sql"]
    root = tmp_path / "baseline"
    _write_manifest(root, document)
    monkeypatch.setattr(baseline_resources, "BASELINE_RESOURCE_ROOT", root)

    with pytest.raises(baseline_resources.PostgresBaselineResourceError, match="严格递增"):
        baseline_resources.load_postgres_baseline_manifest_v2()


def test_manifest_principals_must_reference_declared_role_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """principal 改名未同步角色目录时必须在装配前失败，不能把漂移延后到数据库比较。"""

    document = _manifest_document()
    principals = document["principals"]
    assert isinstance(principals, dict)
    principals["migrator"] = "kb_missing_migrator"
    root = tmp_path / "baseline"
    _write_manifest(root, document)
    monkeypatch.setattr(baseline_resources, "BASELINE_RESOURCE_ROOT", root)

    with pytest.raises(baseline_resources.PostgresBaselineResourceError, match="principal 不在应用角色闭集"):
        baseline_resources.load_postgres_baseline_manifest_v2()


def test_removed_comment_marker_is_not_an_alternate_manifest_format() -> None:
    """只接受不含注释标记的当前 manifest，不保留第二种活动格式。"""
    document = _manifest_document()
    document["catalog_format_version"] = "v0.1.0"
    with pytest.raises(baseline_resources.PostgresBaselineResourceError):
        baseline_resources.parse_postgres_baseline_manifest_document_v2(document)


def test_current_baseline_derives_function_identities_from_the_packaged_sql() -> None:
    """全部获准调用的函数必须来自同一份可离线读取的 SQL 声明。"""
    manifest = baseline_resources.load_postgres_baseline_manifest_v2()
    sql = baseline_resources.read_postgres_baseline_bytes_v1(manifest)[0].decode("utf-8")
    owners = {schema: manifest.principals[role + "_owner"] for role, schema in manifest.schemas.items()}

    rows = baseline_function_rows(sql, owners)

    names = {row.partition("|")[0] for row in rows}
    assert len(names) == len(rows)
    for allowed_functions in manifest.function_grants.values():
        assert {"kb_control." + name for name in allowed_functions} <= names
    assert any(row.startswith('kb_control.acl_policy_covers_v1|kb_control_owner|0|search_path=""|') for row in rows)


_FUNCTION_BODY = "\nBEGIN\n    RETURN QUERY SELECT $inner$CREATE FUNCTION decoy();$inner$::text, p_at;\nEND;\n"
_FUNCTION_SQL = (
    "CREATE FUNCTION kb_control.example(p_at timestamptz, p_names text[] DEFAULT '{}'::text[], "
    "p_allow boolean DEFAULT false) RETURNS TABLE(result text, effective_at timestamp with time zone) "
    "LANGUAGE plpgsql STABLE STRICT SECURITY DEFINER SET search_path TO '' SET \"TimeZone\" TO 'UTC' "
    "AS $body$" + _FUNCTION_BODY + "$body$;"
)
_FUNCTION_OWNERS = {"kb_control": "kb_control_owner"}


class _FunctionCursor:
    """提供独立构造的 pg_proc 观察，不调用源声明读取器生成预期数据。"""

    def __init__(self) -> None:
        self.name = "kb_control.example"
        self.owner = "kb_control_owner"
        self.security_definer = True
        self.configuration = ["TimeZone=UTC", 'search_path=""']
        self.identity: dict[str, object] = {
            "language": "plpgsql", "kind": "f", "strict": True, "leakproof": False,
            "returns_set": True, "volatility": "s", "parallel": "u", "cost": "100", "rows": "1000",
            "arguments": [
                ["p_at", "i", "pg_catalog.timestamptz"], ["p_names", "i", "pg_catalog._text"],
                ["p_allow", "i", "pg_catalog.bool"], ["result", "t", "pg_catalog.text"],
                ["effective_at", "t", "pg_catalog.timestamptz"],
            ],
            "returns": "pg_catalog.record", "defaults": "'{}'::text[], false", "body": _FUNCTION_BODY,
            "binary": None, "sql_body": False, "variadic": False, "support": False, "transforms": False,
        }

    def __enter__(self) -> _FunctionCursor:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, query: str, params: Sequence[object] | None = None) -> None:
        return None

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> tuple[tuple[object, ...], ...]:
        return ((self.name, self.owner, self.security_definer, self.configuration, self.identity, 2),)


def test_function_identity_preserves_body_and_ignores_quoted_or_commented_declarations() -> None:
    """顶层词法边界、类型别名和配置顺序均不改变真实函数身份，正文原样核对。"""
    unrelated = (
        "-- CREATE FUNCTION hidden();\n"
        "/* outer /* nested */ CREATE FUNCTION hidden(); */\n"
        "SELECT 'text''; CREATE FUNCTION hidden();';\n"
        'SELECT "CREATE FUNCTION hidden; ""quoted""";\n'
        "DO $outer$ BEGIN PERFORM 'CREATE FUNCTION hidden();'; END; $outer$;\n"
    )
    expected = read_function_rows(_FunctionCursor())

    assert baseline_function_rows(unrelated + _FUNCTION_SQL, _FUNCTION_OWNERS) == expected
    assert baseline_function_rows(
        _FUNCTION_SQL.replace("p_at timestamptz", "p_at timestamp with time zone"), _FUNCTION_OWNERS,
    ) == expected
    assert baseline_function_rows(
        _FUNCTION_SQL.replace(_FUNCTION_BODY, _FUNCTION_BODY + "\n"), _FUNCTION_OWNERS,
    ) != expected


@pytest.mark.parametrize("change", (
    "default", "return", "argument", "owner", "security", "configuration", "configuration_boundary", "sql_body",
))
def test_function_catalog_drift_cannot_match_the_source_declaration(change: str) -> None:
    """正文相同也不能掩盖参数、执行身份、配置或函数形式的变化。"""
    cursor = _FunctionCursor()
    if change == "default":
        cursor.identity["defaults"] = "'{}'::text[], true"
    elif change == "return":
        cursor.identity["returns"] = "pg_catalog.text"
    elif change == "argument":
        arguments = cursor.identity["arguments"]
        assert isinstance(arguments, list)
        arguments[0] = ["renamed", "i", "pg_catalog.timestamptz"]
    elif change == "owner":
        cursor.owner = "unexpected_owner"
    elif change == "security":
        cursor.security_definer = False
    elif change == "configuration":
        cursor.configuration = ["TimeZone=UTC", "search_path=public"]
    elif change == "configuration_boundary":
        cursor.configuration = ['search_path="",timezone=UTC']
    else:
        cursor.identity["sql_body"] = True

    assert read_function_rows(cursor) != baseline_function_rows(_FUNCTION_SQL, _FUNCTION_OWNERS)


@pytest.mark.parametrize("sql", (
    _FUNCTION_SQL.replace("LANGUAGE plpgsql", "LANGUAGE plpgsql SUPPORT kb_control.helper"),
    _FUNCTION_SQL.removesuffix("$body$;"),
    _FUNCTION_SQL + _FUNCTION_SQL,
))
def test_function_declaration_rejects_unknown_attributes_incomplete_body_or_duplicates(sql: str) -> None:
    """不能跳过未知属性、不完整正文或重复定义后仍声称得到完整函数身份。"""
    with pytest.raises(baseline_resources.PostgresBaselineResourceError):
        baseline_function_rows(sql, _FUNCTION_OWNERS)
