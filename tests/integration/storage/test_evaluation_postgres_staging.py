"""评测内部历史使用真实PG清理；宿主Secret交付不能以实例后缀替代登记。"""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from dataclasses import asdict

import pytest

from agent_contracts.runtime.model_configuration import ALL_GENERATION_CAPABILITIES, ReasoningMode
from app.application.tasks.models import TaskOwner
from app.infrastructure.conversation_store.attachments import PostgresAttachmentStore
from app.infrastructure.model_configuration import PostgresModelConfigurationStore
from app.infrastructure.plugins.policies import PostgresPluginPolicyStore
from app.infrastructure.postgres import PostgresDatabase, PostgresProfile
from app.infrastructure.storage.postgres_erasure import ErasureFilesystem
from app.schemas.attachments import AttachmentCreate
from app.schemas.time_calibration import TIME_CALIBRATION_PLUGIN_ID, TimeCalibrationConfiguration
from knowledge_base.adapters.evaluation.postgres_lifecycle import require_registered_evaluation_postgres_secret
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
from scripts.operations.evaluation_postgres import clear_evaluation_staging
from tests.postgres_resources import PostgresTestResource


def test_real_evaluation_cleanup_preserves_seeds_and_retires_body(
    postgres_exclusive_cluster_databases: dict[str, PostgresDatabase],
    postgres_exclusive_cluster_binding: PostgresTestResource,
) -> None:
    """活跃连接阻断清理；退出后消息、附件及块清零，种子和配置保留，旧关系/WAL 真实退休。"""
    pgdata = postgres_exclusive_cluster_binding.pgdata
    assert pgdata is not None
    metadata = pgdata.stat()
    files = ErasureFilesystem(pgdata, metadata.st_dev, metadata.st_ino)

    async def scenario() -> None:
        runtime = postgres_exclusive_cluster_databases["app_core"]
        maintenance = postgres_exclusive_cluster_databases["core_maintenance"]
        await runtime.astart()
        await maintenance.astart()
        try:
            async with runtime.transaction() as transaction:
                await transaction.execute(
                    "INSERT INTO conversations(authorization_space_ref,conversation_id,context_snapshot_ref,"
                    "context_snapshot_hash,audit_ref,created_at,updated_at,next_sequence,title) "
                    "VALUES('evaluation_test','conversation','context','hash','audit',1,1,1,'evaluation')"
                )
                await transaction.execute(
                    "INSERT INTO messages(authorization_space_ref,conversation_id,message_id,message_sequence,"
                    "role,created_at,finish_reason,citation_count,task_count,content_text,display_json) "
                    "VALUES('evaluation_test','conversation','message',0,'user',1,'stop',0,0,%s,'{}')",
                    ("SYNTHETIC-EVALUATION-STAGING-BODY" * 100,),
                )
                await transaction.execute(
                    "INSERT INTO workspace_agent_preferences VALUES ('writing','evaluation_test',TRUE,1)"
                )
                await transaction.execute(
                    "INSERT INTO workspace_agent_selections VALUES ('evaluation_test','conversation',1,"
                    "'writing',1,FALSE)"
                )
                await transaction.execute(
                    "INSERT INTO workspace_collaborations VALUES ('run','evaluation_test','member','conversation',"
                    "'operation','hash',1,'{}',NULL,NULL,1)"
                )
                await transaction.execute(
                    "INSERT INTO workspace_collaboration_runs VALUES ('run','one',1,'task','{}',1)"
                )
                await transaction.execute(
                    "INSERT INTO workspace_planning VALUES ('evaluation_test','member','conversation',"
                    "'operation','hash',1,NULL,NULL,NULL,NULL)"
                )
            owner = TaskOwner(source="workbench", namespace="evaluation_test", principal_id="evaluation_member")
            attachments = PostgresAttachmentStore(runtime)
            parts = (b"%PDF-", b"SYNTHETIC-EVALUATION-ATTACHMENT" * 100, b"\n%%EOF\n")
            checksum = hashlib.sha256(b"".join(parts)).hexdigest()
            attachment = await attachments.register(owner, "conversation", AttachmentCreate(
                request_key="evaluation_attachment", filename="evaluation.pdf", media_type="application/pdf",
                size_bytes=sum(map(len, parts)), sha256=checksum,
            ))

            async def chunks() -> AsyncIterator[bytes]:
                for part in parts:
                    yield part

            await attachments.put(owner, attachment, checksum, chunks())
            models = PostgresModelConfigurationStore(runtime)
            model_ref, second_ref = "model-evaluation-a", "model-evaluation-b"
            await models.prepare(((model_ref, 65536, ALL_GENERATION_CAPABILITIES),
                                  (second_ref, 65536, ALL_GENERATION_CAPABILITIES)))
            initial_model = await models.latest(model_ref)
            updated = initial_model.configuration.model_copy(update={"default_mode": ReasoningMode.LOW})
            await models.append(model_ref, updated, expected_revision=initial_model.revision,
                                modified_by="evaluation_admin")
            await models.activate(second_ref, model_ref)
            plugins = PostgresPluginPolicyStore(runtime)
            initial_plugin = await plugins.latest(TIME_CALIBRATION_PLUGIN_ID)
            await plugins.append(TIME_CALIBRATION_PLUGIN_ID, TimeCalibrationConfiguration(timezone="Etc/UTC"),
                                 expected_revision=initial_plugin.revision, modified_by="evaluation_admin")
            async with runtime.transaction(read_only=True) as transaction:
                retained = {
                    table: await transaction.fetch_all("SELECT * FROM " + table + " ORDER BY 1,2")
                    for table in (
                        "storage_metadata", "model_selection", "model_configuration_revisions",
                        "plugin_configuration_revisions", "workspace_agents", "workspace_agent_versions",
                        "workspace_agent_audit",
                    )
                }
                original = await transaction.fetch_all(
                    "SELECT pg_relation_filepath(c.oid) AS path FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='app_core' "
                    "AND c.relname IN ('messages','conversation_attachment_chunks')"
                )
            with pytest.raises(ValueError, match="runtime_sessions_remain"):
                await clear_evaluation_staging(maintenance, files, runtime_role=runtime.profile.user,
                                               operation_ref="evaluation_live_guard", revision=1)
            async with runtime.transaction() as transaction:
                assert await transaction.fetch_one("SELECT count(*) AS count FROM messages") == {"count": 1}
            await runtime.aclose()
            receipt = await clear_evaluation_staging(maintenance, files, runtime_role=runtime.profile.user,
                                                     operation_ref="evaluation_short_drill", revision=2)
            assert receipt["cleanup_revision"] == 2
            assert len(original) == 2 and all(not (pgdata / row["path"]).exists() for row in original)
            table_receipts = receipt["tables"]
            assert isinstance(table_receipts, list)
            dispositions = {row["table"]: row["action"] for row in table_receipts}
            assert dispositions["workspace_agent_preferences"] == "delete"
            assert len(retained["workspace_agents"]) == 6
            assert all(dispositions[name] == "cascade" for name in (
                "workspace_collaborations", "workspace_collaboration_runs", "workspace_planning",
                "workspace_agent_selections",
            ))
            assert (dispositions["conversation_attachments"]
                    == dispositions["conversation_attachment_chunks"] == "cascade")
            async with maintenance.transaction() as transaction:
                tables = await transaction.fetch_all(
                    "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname='app_core'"
                )
                assert set(dispositions) == {row["tablename"] for row in tables}
                for table, action in dispositions.items():
                    if action != "retain":
                        assert await transaction.fetch_one("SELECT count(*) AS count FROM " + table) == {"count": 0}
                for table, rows in retained.items():
                    assert dispositions[table] == "retain"
                    assert await transaction.fetch_all("SELECT * FROM " + table + " ORDER BY 1,2") == rows
            await runtime.astart()
        finally:
            await runtime.aclose()
            await maintenance.aclose()

    asyncio.run(scenario())


def test_evaluation_secret_rejects_instance_suffix_without_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    """凭据须登记于同一实例，仅后缀匹配不足以授予访问。"""
    from knowledge_base.adapters.evaluation import postgres_lifecycle

    profile = PostgresProfile(
        instance_id="test-evaluation", database_id="test_evaluation", storage_generation="generation_test",
        domain="app_core", host="localhost", hostaddr="127.0.0.1", port=25438, dbname="evaluation_test",
        user="evaluation_runtime", password="synthetic-test-secret", sslmode="disable",
    )

    def missing(*_args: object, **_kwargs: object) -> bytes:
        """只替换本机未安装的注册文件读取；仍执行正式Secret职责与登记分支。"""
        raise FileNotFoundError("synthetic_missing_evaluation_registration")

    monkeypatch.setattr(postgres_lifecycle, "read_trusted_root_regular_v1", missing)
    raw = json.dumps({"format": "lyraflock-application-postgres-v1", **asdict(profile)}).encode()
    with pytest.raises(FileNotFoundError, match="synthetic_missing_evaluation_registration"):
        require_registered_evaluation_postgres_secret(PRODUCTION_DEPLOYMENT_PATHS_V1, raw)
