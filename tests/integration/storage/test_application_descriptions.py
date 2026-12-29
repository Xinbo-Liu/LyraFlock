"""在已安装的 PostgreSQL 上验证各应用域的原生说明发布、独立读回与 CLI 身份绑定。"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from agent_contracts.deployment.postgres_roles import application_role_contracts
from agent_contracts.deployment.storage.descriptions import (
    DATABASE_DESCRIPTION_RESOURCES,
    DescriptionCatalog,
    parse_description_catalog,
)
from app.composition.workbench import installation
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.postgres import descriptions as application_descriptions_module
from app.infrastructure.postgres.catalog import catalog_fingerprint
from app.infrastructure.postgres.contracts import PostgresDomain, PostgresProfile
from app.infrastructure.postgres.descriptions import inspect_application_descriptions
from scripts.operations.database_descriptions import _application_schema, load_catalogs, main
from tests.unit.lyraflock_server.installation_support import postgres_installation_for

pytestmark = pytest.mark.integration


def test_application_description_change_preserves_real_structure_and_metadata(
    postgres_test_databases: dict[str, PostgresDatabase], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一个已发布实例覆盖全部应用域，核验序列继承、漂移拒绝、事务回滚、独立读回及反序同步。"""
    catalogs = [
        catalog for catalog in load_catalogs()[0]
        if DATABASE_DESCRIPTION_RESOURCES[catalog.store].application_domain is not None
    ]
    roles = application_role_contracts("workbench")

    async def scenario() -> None:
        prepared: list[tuple[PostgresDomain, int, str, DescriptionCatalog]] = []
        async with postgres_test_databases["admin"] as writer:
            async with writer.transaction(read_only=True) as tx:
                physical_comment = await tx.fetch_one(
                    "SELECT shobj_description(oid,'pg_database') AS comment "
                    "FROM pg_database WHERE datname=current_database()"
                )
            for catalog in catalogs:
                domain, version, fingerprint = _application_schema(catalog.store)
                reader_domain = "app_core" if domain == "app_ops" else domain
                reader = next(name for name, identity in roles.items() if identity == (reader_domain, "read_only"))
                async with postgres_test_databases[reader] as database:
                    async with database.transaction(read_only=True) as tx:
                        await tx.execute(f"SET LOCAL search_path={domain},app_ops,pg_catalog")
                        before = await catalog_fingerprint(tx, domain)
                        marker = await tx.fetch_one("SELECT * FROM app_ops.schema_versions WHERE domain=%s", (domain,))
                        sequences = await tx.fetch_all(
                            "SELECT c.oid,c.relname AS identity,"
                            "pg_catalog.obj_description(c.oid,'pg_class') AS comment "
                            "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                            "WHERE n.nspname=%s AND c.relkind='S' ORDER BY c.relname", (domain,),
                        )
                    original = await inspect_application_descriptions(
                        database, domain=domain, version=version, fingerprint=fingerprint, catalog=catalog,
                    )
                    assert original.status == "current" and original.difference.complete
                    assert not original.difference.changed
                    sequence_objects = {item.identity: item for item in original.objects if item.kind == "sequence"}
                    assert sequence_objects.keys() == {row["identity"] for row in sequences}
                    objects = [item.to_document() for item in catalog.objects]
                    targets = [next(item for item in objects if item["kind"] == kind) for kind in ("table", "column")]
                    for sequence in sequence_objects.values():
                        assert sequence.derived_from is not None and sequence.derived_from[0] == "column"
                        parent = next(
                            item for item in objects if (item["kind"], item["identity"]) == sequence.derived_from
                        )
                        if parent not in targets:
                            targets.append(parent)
                    for target in targets:
                        target["description"] = "核验说明含中文'\\路径; 完成度 100%。"
                    revised = parse_description_catalog(json.dumps({
                        "schema": "databaseDescriptions/v1", "store": catalog.store, "objects": objects,
                    }, ensure_ascii=False).encode(), store=catalog.store)
                    assert revised.digest != catalog.digest
                    if not prepared:
                        with pytest.raises(ValueError, match="structure_or_coverage_incomplete"):
                            async with writer.transaction() as tx:
                                await tx.execute(f"CREATE SEQUENCE {domain}.unowned_description_sequence")
                                uncovered = await application_descriptions_module.sync_application_descriptions(
                                    tx, profile=writer.profile, domain=domain, version=version,
                                    fingerprint=fingerprint, catalog=revised,
                                )
                                assert uncovered.inspection.difference.missing == (
                                    ("sequence", "unowned_description_sequence"),
                                )
                                await application_descriptions_module.sync_application_descriptions(
                                    tx, profile=writer.profile, domain=domain, version=version,
                                    fingerprint=fingerprint, catalog=revised, apply=True,
                                )
                        for change in ("ENABLE ROW LEVEL SECURITY", "FORCE ROW LEVEL SECURITY"):
                            with pytest.raises(ValueError, match="structure_or_coverage_incomplete"):
                                async with writer.transaction() as tx:
                                    await tx.execute(f"ALTER TABLE {domain}.{targets[0]['identity']} {change}")
                                    await application_descriptions_module.sync_application_descriptions(
                                        tx, profile=writer.profile, domain=domain, version=version,
                                        fingerprint=fingerprint, catalog=revised, apply=True,
                                    )
                        with pytest.raises(RuntimeError, match="native comment interruption"):
                            async with writer.transaction() as tx:
                                execute = tx.execute

                                async def interrupt(
                                    statement: str, params: tuple[object, ...] = (),
                                    execute: Callable[[str, tuple[object, ...]], Awaitable[int]] = execute,
                                ) -> int:
                                    count = await execute(statement, params)
                                    if statement.startswith("COMMENT ON "):
                                        raise RuntimeError("native comment interruption")
                                    return count

                                with monkeypatch.context() as patch:
                                    patch.setattr(tx, "execute", interrupt)
                                    await application_descriptions_module.sync_application_descriptions(
                                        tx, profile=writer.profile, domain=domain, version=version,
                                        fingerprint=fingerprint, catalog=revised, apply=True,
                                    )
                        assert (await inspect_application_descriptions(
                            database, domain=domain, version=version, fingerprint=fingerprint, catalog=catalog,
                        )).objects == original.objects
                    async with writer.transaction(read_only=True) as tx:
                        preview = await application_descriptions_module.sync_application_descriptions(
                            tx, profile=writer.profile, domain=domain, version=version,
                            fingerprint=fingerprint, catalog=revised,
                        )
                    assert preview.inspection.difference.changed
                    async with writer.transaction() as tx:
                        applied = await application_descriptions_module.sync_application_descriptions(
                            tx, profile=writer.profile, domain=domain, version=version,
                            fingerprint=fingerprint, catalog=revised, apply=True,
                        )
                    assert applied.applied_count == len(preview.inspection.difference.changed)
                    observed = await inspect_application_descriptions(
                        database, domain=domain, version=version, fingerprint=fingerprint, catalog=revised,
                    )
                    assert observed.difference.complete and not observed.difference.changed
                    comments = {item.key: item.comment for item in observed.objects}
                    for target in targets:
                        kind, identity = target["kind"], target["identity"]
                        assert isinstance(kind, str) and isinstance(identity, str)
                        assert comments[(kind, identity)] == target["description"]
                    async with database.transaction(read_only=True) as tx:
                        await tx.execute(f"SET LOCAL search_path={domain},app_ops,pg_catalog")
                        for sequence_row in sequences:
                            sequence_object = sequence_objects[sequence_row["identity"]]
                            assert sequence_object.derived_from is not None
                            table, column = sequence_object.derived_from[1].split(".")
                            native = await tx.fetch_one(
                                "SELECT pg_catalog.pg_get_serial_sequence("
                                "pg_catalog.format('%%I.%%I',%s::text,%s::text),%s::text)::regclass::oid AS oid,"
                                "pg_catalog.obj_description(%s::oid,'pg_class') AS comment",
                                (domain, table, column, sequence_row["oid"]),
                            )
                            assert native == {"oid": sequence_row["oid"], "comment": comments[sequence_object.key]}
                            assert native["comment"] != sequence_row["comment"]
                            assert native["comment"].endswith(next(
                                item["description"] for item in targets
                                if (item["kind"], item["identity"]) == sequence_object.derived_from
                            ))
                        assert await catalog_fingerprint(tx, domain) == before
                        after_marker = await tx.fetch_one(
                            "SELECT * FROM app_ops.schema_versions WHERE domain=%s", (domain,),
                        )
                        assert after_marker == marker
                    assert (await inspect_application_descriptions(
                        database, domain=domain, version=version + 1, fingerprint=fingerprint, catalog=revised,
                    )).status == "structure_drift"
                prepared.append((domain, version, fingerprint, revised))
            for domain, version, fingerprint, revised in reversed(prepared):
                async with writer.transaction() as tx:
                    repeated = await application_descriptions_module.sync_application_descriptions(
                        tx, profile=writer.profile, domain=domain, version=version,
                        fingerprint=fingerprint, catalog=revised, apply=True,
                    )
                    assert repeated.applied_count == 0
            async with writer.transaction(read_only=True) as tx:
                assert await tx.fetch_one(
                    "SELECT shobj_description(oid,'pg_database') AS comment "
                    "FROM pg_database WHERE datname=current_database()"
                ) == physical_comment

    asyncio.run(scenario())


def _write_profile(path: Path, profile: PostgresProfile) -> None:
    """在测试目录按 CLI 接受的 Secret 格式写入指定身份。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"format": "lyraflock-application-postgres-v1", **asdict(profile)}), encoding="utf-8")
    path.chmod(0o600)


@pytest.mark.usefixtures("prevalidated_windows_private_acl")
def test_application_cli_reads_only_explicit_independent_role(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase],
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """在同一已发布实例逐域使用独立读身份，核验工作台绑定和错域、错路径、跨实例的回执。"""
    installed = postgres_installation_for(tmp_path, postgres_test_databases["admin"])

    def load_installed(path: Path, *, require_frontend_identity: bool = True) -> installation.WorkbenchInstallation:
        assert path == installed.installation_path and require_frontend_identity is False
        return installed

    monkeypatch.setattr(installation, "load_bound_installation", load_installed)
    readers = {domain: name for name, (domain, purpose) in application_role_contracts("workbench").items()
               if purpose == "read_only"}
    role_error = "应用说明只能使用所选域的独立只读身份；app_ops 可沿用同实例读身份"
    for store, resource in DATABASE_DESCRIPTION_RESOURCES.items():
        domain = resource.application_domain
        if domain is None:
            continue
        reader_domain = "app_core" if domain == "app_ops" else domain
        reader_name = readers[reader_domain]
        reader = postgres_test_databases[reader_name].profile
        secret = tmp_path / (reader_name + ".json")
        args = ["check", "--store", store]
        if domain.startswith("wb_"):
            secret = getattr(installed.application_postgres_secrets, reader_name)
            args.extend(["--workbench-config", str(installed.installation_path)])
        _write_profile(secret, reader)
        assert main([*args, "--application-reader-profile", str(secret)]) == 0
        output = capsys.readouterr().out
        observed = json.loads(output)
        assert observed["structure_status"] == "current" and observed["coverage_status"] == "complete"
        assert observed["domain"] == domain and observed["applied_count"] == 0
        assert observed["metadata_status"] == "current" and observed["difference"]["changed_count"] == 0
        assert reader.password not in output

        denied = [(postgres_test_databases[reader_domain].profile, secret, role_error)]
        if store == "workbench_ocr":
            upload_secret = installed.application_postgres_secrets.upload_reader
            denied.extend((
                (postgres_test_databases["upload_reader"].profile, upload_secret, role_error),
                (reader, upload_secret, "工作台职责 Secret 路径与原安装不一致"),
                (replace(reader, instance_id="different-instance"), secret, "应用 PostgreSQL 说明身份与原安装不一致"),
            ))
        for rejected, path, reason in denied:
            _write_profile(path, rejected)
            assert main([*args, "--application-reader-profile", str(path)]) == 1
            output = capsys.readouterr().out
            assert json.loads(output) == {"store": store, "status": "not_verified", "reason": reason}
            assert rejected.password not in output
