"""测试 PostgreSQL 资源用途、跨 worker 隔离及物理清理前的只读真实身份门槛。"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from app.infrastructure.postgres import PostgresProfile
from scripts.operations.runtime.application_postgres import plan_application_roles
from tests import postgres_resources as resources
from tests.postgres_resources import PostgresTestResource


def _resource() -> PostgresTestResource:
    """合成连接身份仅供只读探测替身；不连接进程或借用业务配置。"""
    profile = PostgresProfile(
        instance_id="isolated-postgres-main", database_id="database_test",
        storage_generation="generation_postgres_test", domain="app_ops", purpose="migration",
        host="localhost", hostaddr="127.0.0.1", port=15432, dbname="application_test",
        user="migration_test", password="synthetic-only", sslmode="disable",
    )
    return PostgresTestResource("database", (("admin", profile),), (), "123456789")


@pytest.mark.parametrize("fault", ["shared_physical", "same_database", "forged_identity", "same_pgdata"])
def test_registered_resources_reject_cross_scope_or_worker_overlap(tmp_path: Path, fault: str) -> None:
    """不同 DNS 名称仍按集群标识相交，伪造标识也不能复用同一服务端点。"""
    left = _resource()
    profile = dict(left.profiles)["admin"]
    right = replace(left, profiles=(("admin", replace(profile, dbname="other_test")),))
    if fault == "shared_physical":
        right = replace(right, scope="exclusive_cluster",
                        profiles=(("admin", replace(profile, hostaddr="127.0.0.2", port=15433)),))
    elif fault == "same_database":
        right = left
    elif fault == "forged_identity":
        right = replace(right, system_identifier="987654321")
    else:
        left = replace(left, scope="exclusive_cluster", pgdata=tmp_path)
        right = replace(right, scope="exclusive_cluster", pgdata=tmp_path, system_identifier="987654321",
                        profiles=(("admin", replace(profile, port=15433)),))
    with pytest.raises(ValueError, match="postgres_test_(resources_overlap|endpoint_identity_conflict)"):
        resources.validate_resource_topology((left, right))


def test_independent_databases_can_share_cluster_but_physical_resource_is_separate(tmp_path: Path) -> None:
    """普通数据库可同集群；物理用途必须有另一集群身份、端点和 PGDATA。"""
    first = _resource()
    profile = dict(first.profiles)["admin"]
    second = replace(first, profiles=(("admin", replace(profile, dbname="another_test")),))
    physical = replace(first, scope="exclusive_cluster", system_identifier="987654321", pgdata=tmp_path,
                       profiles=(("admin", replace(profile, port=15433)),))
    resources.validate_resource_topology((first, second, physical))


@pytest.mark.usefixtures("prevalidated_windows_private_acl")
def test_manifest_requires_explicit_resource_pools_and_never_guesses_old_topology(tmp_path: Path) -> None:
    """旧清单不能因本机碰巧只有一库而被自动接受为独占集群。"""
    path = tmp_path / "resources.json"
    path.write_text(json.dumps({"format": "lyraflock-postgres-tests-v1", "workers": {"main": {}}}))
    path.chmod(0o600)
    with pytest.raises(ValueError, match="resource_manifest_invalid"):
        resources.load_postgres_test_resources(path)


@pytest.mark.usefixtures("prevalidated_windows_private_acl")
def test_manifest_database_scope_has_no_pgdata_or_backup_client(tmp_path: Path) -> None:
    """实际私密文件决定实例及职责，普通数据库绑定不接受服务器 PGDATA。"""
    plan = plan_application_roles(
        deployment_kind="workbench", instance_id="isolated-postgres-main", database_id="database_test",
        storage_generation="generation_postgres_test", database_name="application_test",
        host="localhost", hostaddr="127.0.0.1", port=15432, sslmode="disable",
    )
    profiles = {}
    for role, profile in plan.profiles.items():
        path = tmp_path / (role + ".json")
        path.write_text(json.dumps({"format": "lyraflock-application-postgres-v1", **asdict(profile)}))
        path.chmod(0o600)
        profiles["admin" if role == "migration" else role] = str(path)
    binding: dict[str, object] = {
        "profiles": profiles, "system_identifier": "123456789",
    }
    document = {"format": "lyraflock-postgres-tests-v2", "resources": {"database": {"main": binding}}}
    manifest = tmp_path / "resources.json"
    manifest.write_text(json.dumps(document))
    manifest.chmod(0o600)
    loaded = resources.load_postgres_test_resources(manifest)
    resource = loaded[("database", "main")]
    assert resource.pgdata is None and resource.backup_tools_file is None
    assert resource.template_container is None
    assert resources._resource({**binding, "template_container": "a" * 64}, "database").template_container == "a" * 64
    with pytest.raises(ValueError, match="template_container_invalid"):
        resources._resource({**binding, "template_container": "container-name"}, "database")
    assert dict(resource.profile_files)["admin"] == tmp_path / "migration.json"
    runtime_path = Path(profiles["app_core"])
    runtime_bytes = runtime_path.read_bytes()
    for invalid, reason in (
        (replace(plan.profiles["app_core"], purpose="read_only"), "role_binding_invalid"),
        (replace(plan.profiles["app_core"], user=plan.profiles["migration"].user), "roles_not_unique"),
    ):
        runtime_path.write_text(json.dumps({"format": "lyraflock-application-postgres-v1", **asdict(invalid)}))
        with pytest.raises(ValueError, match=reason):
            resources.load_postgres_test_resources(manifest)
    runtime_path.write_bytes(runtime_bytes)
    incomplete = dict(profiles)
    del incomplete["core_maintenance"]
    with pytest.raises(ValueError, match="postgres_test_profiles_incomplete"):
        resources._resource({**binding, "profiles": incomplete}, "database")
    binding["pgdata_volume"] = str(tmp_path)
    manifest.write_text(json.dumps(document))
    with pytest.raises(ValueError, match="resource_fields_invalid"):
        resources.load_postgres_test_resources(manifest)


@pytest.mark.parametrize("fault", ["none", "extra_database", "other_session", "live_identity", "pgdata_identity",
                                  "control_version", "database_scope"])
def test_physical_preflight_only_reads_and_rejects_wrong_live_cluster_before_schema_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """控制头与 SQL 身份分别核对；普通数据库允许其他库，物理资源任何冲突先失败。"""
    resource = replace(_resource(), scope="exclusive_cluster", pgdata=tmp_path)
    if fault == "database_scope":
        resource = replace(resource, scope="database", pgdata=None)
    control = tmp_path / "global/pg_control"
    control.parent.mkdir()
    control.write_bytes((1 if fault == "pgdata_identity" else 123456789).to_bytes(8, sys.byteorder)
                        + (1 if fault == "control_version" else 1800).to_bytes(4, sys.byteorder))
    queries: list[str] = []

    class Transaction:
        """只提供真实探测所需的查询端口，任何写 SQL 都使测试失败。"""

        async def fetch_one(self, sql: str) -> dict[str, object]:
            assert sql.startswith("SELECT ")
            queries.append(sql)
            if "pg_control_system" in sql:
                return {"system_identifier": "1" if fault == "live_identity" else resource.system_identifier,
                        "pg_control_version": 1800}
            assert "pg_stat_activity" in sql
            return {"count": 1 if fault == "other_session" else 0}

        async def fetch_all(self, sql: str) -> list[dict[str, object]]:
            assert sql.startswith("SELECT ") and "pg_database" in sql
            queries.append(sql)
            return [{"datname": name} for name in ("postgres", "application_test", *(
                ["unrelated_database"] if fault in {"extra_database", "database_scope"} else []
            ))]

    @asynccontextmanager
    async def transaction(profile: PostgresProfile) -> AsyncIterator[Transaction]:
        assert profile == dict(resource.profiles)["admin"]
        yield Transaction()

    monkeypatch.setattr(resources, "open_installation_transaction", transaction)
    failures = {"extra_database": "cluster_not_exclusive", "other_session": "cluster_has_other_sessions",
                "live_identity": "live_cluster_identity_mismatch", "pgdata_identity": "pgdata_identity_mismatch",
                "control_version": "pgdata_identity_mismatch"}
    if fault in failures:
        with pytest.raises(ValueError, match=failures[fault]):
            asyncio.run(resources.preflight_postgres_test_resource(resource))
    else:
        asyncio.run(resources.preflight_postgres_test_resource(resource))
    assert queries and (len(queries) == 1 if fault in {"live_identity", "database_scope"} else len(queries) >= 2)
