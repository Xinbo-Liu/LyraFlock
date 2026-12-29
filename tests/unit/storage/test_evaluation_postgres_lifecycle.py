"""评测暂存生命周期的未知结果 fence 与禁止备份边界，不把故障注入当成物理擦除证据。"""

import asyncio
import copy
import json
import os
import stat
import subprocess
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path

import pytest

from agent_contracts.deployment.container import APPLICATION_POSTGRES_IMAGE
from agent_contracts.deployment.container_application import application_container_configuration_digest_v1
from app.infrastructure.postgres import PostgresDatabase, PostgresProfile, PostgresRow
from app.infrastructure.storage.postgres_backup import BackupDestination, PostgresBackupError, PostgresBackupSpec
from app.infrastructure.storage.postgres_backup.service import _spec
from deploy.application_postgres import ApplicationPostgresBinding
from scripts.operations import evaluation_postgres as maintenance


@pytest.mark.parametrize("fault", (None, "unclassified", "retained_cascade"))
def test_evaluation_cleanup_derives_cascade_coverage_and_rejects_policy_gaps(fault: str | None) -> None:
    """真实根策略与目录外键共同决定范围；两级附件链、遗漏表和保留冲突分别可区分。"""
    rows: list[PostgresRow] = [
        {"table_name": table, "cascade_parent": None, "parent_schema": None}
        for table in maintenance._STAGING_ROOT_POLICY
    ]
    # 目录读取的输入替身，不执行删除，也不把图遍历当作真实外键或物理退役证据。
    rows.extend((
        {"table_name": "conversation_attachment_chunks", "cascade_parent": "conversation_attachments",
         "parent_schema": "app_core"},
        {"table_name": "conversation_attachments", "cascade_parent": "conversations", "parent_schema": "app_core"},
    ))
    if fault == "unclassified":
        rows.append({"table_name": "unclassified_content", "cascade_parent": None, "parent_schema": None})
    elif fault == "retained_cascade":
        rows.append({"table_name": "model_configuration_revisions", "cascade_parent": "conversation_attachments",
                     "parent_schema": "app_core"})
    if fault is not None:
        with pytest.raises(ValueError, match="evaluation_postgres_cleanup_" + fault):
            maintenance._staging_dispositions(rows)
    else:
        dispositions = maintenance._staging_dispositions(rows)
        assert dispositions["conversation_attachments"][0] == "cascade"
        assert dispositions["conversation_attachment_chunks"][0] == "cascade"
        assert dispositions["audit_reference_claims"][0] == "delete"
        assert dispositions["model_configuration_revisions"][0] == "retain"


@pytest.mark.parametrize("before,after", [(False, None), (None, False)])
def test_evaluation_container_identity_accepts_only_equivalent_docker_oom_defaults(
    before: bool | None, after: bool | None,
) -> None:
    """Docker 退出时规范化 OOM 默认值不妨碍恢复，真正的安全配置变化仍被拒绝。"""
    host_config: dict[str, bool | int | None] = {"OomKillDisable": before, "Memory": 1024}
    original = {"Id": "a" * 64, "Created": "synthetic", "Image": "sha256:" + "b" * 64,
                "Config": {"Labels": {"owner": "evaluation"}},
                "HostConfig": host_config, "Mounts": []}
    expected = application_container_configuration_digest_v1(original)
    observed_host_config = copy.deepcopy(host_config)
    observed = {**original, "HostConfig": observed_host_config}
    observed_host_config["OomKillDisable"] = after
    assert maintenance._matches_original_container(observed, expected)
    assert observed_host_config["OomKillDisable"] is after
    observed_host_config["OomKillDisable"] = True
    assert not maintenance._matches_original_container(observed, expected)
    observed_host_config["OomKillDisable"] = after
    observed_host_config["Memory"] = 2048
    assert not maintenance._matches_original_container(observed, expected)


def _binding(root: Path) -> maintenance.EvaluationBinding:
    """构造未安装的纯测试身份；本文件只在连接失败前观察 pending，不执行任何真实维护。"""
    profile = PostgresProfile(
        instance_id="unit-evaluation", database_id="evaluation_unit", storage_generation="generation_unit",
        domain="app_core", host="localhost", hostaddr="127.0.0.1", port=25438, dbname="evaluation_unit",
        user="evaluation_runtime", password="synthetic-only", sslmode="disable",
    )
    application = ApplicationPostgresBinding(
        path=root / "application.json", digest="a" * 64, instance_id=profile.instance_id,
        database_id=profile.database_id, storage_generation=profile.storage_generation,
        python_executable=root / "python", code_root=root / "code", generation_binding=root / "generation.json",
        backup_binding=root / "backup.json", profiles={}, pgdata=root / "postgres", pgdata_device=1, pgdata_inode=1,
        state_root=root / "state", postgres_image=APPLICATION_POSTGRES_IMAGE, postgres_port=25438,
        postgres_bind_address="127.0.0.1", container_name="unit-evaluation-postgres",
        cluster_password_file=root / "cluster-password", application_maintenance_binding=root / "maintenance.json",
        application_maintenance_helper=root / "maintenance", application_maintenance_binding_sha256="b" * 64,
        application_maintenance_helper_sha256="c" * 64,
    )
    return maintenance.EvaluationBinding(
        {"state_file": str(root / "fence.json")}, "d" * 64, application, profile,
        replace(profile, purpose="maintenance", user="evaluation_maintenance"),
    )


def test_cleanup_connection_failure_keeps_same_persistent_obligation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """维护连接结果未知时保留原 operation/ref/revision；不得形成 clean 或成功证据。"""
    binding = _binding(tmp_path)
    state = {"phase": "running", "revision": 4, "operation_ref": "evaluation_" + "e" * 32,
             "container": None, "receipt": None}
    saved: list[dict[str, object]] = []

    def record(_binding: maintenance.EvaluationBinding, value: dict[str, object]) -> None:
        """截取待持久化 fence；文件原子性由实际宿主文件边界测试负责。"""
        saved.append(copy.deepcopy(value))

    async def unavailable(_self: PostgresDatabase) -> None:
        """只注入连接阶段故障，不能伪造任何已提交 SQL 或物理证明。"""
        raise RuntimeError("synthetic_connection_outcome_unknown")

    monkeypatch.setattr(maintenance, "_save", record)
    monkeypatch.setattr(PostgresDatabase, "astart", unavailable)
    with pytest.raises(RuntimeError, match="synthetic_connection_outcome_unknown"):
        asyncio.run(maintenance._clean(binding, state))
    assert saved == [{"phase": "cleaning", "revision": 4, "operation_ref": "evaluation_" + "e" * 32,
                      "container": None, "receipt": None}]
    assert state == saved[0]


def test_evaluation_staging_refuses_backup_before_destination_or_database_io(tmp_path: Path) -> None:
    """暂存实例即使拥有安装器分配的备份角色，也不能把评测正文留进全量制品。"""
    binding = _binding(tmp_path)
    backup = replace(binding.runtime, domain="app_ops", purpose="backup", max_size=1)
    spec = PostgresBackupSpec(
        backup, "source", "backup", tmp_path / "workspace",
        BackupDestination("destination", "registered", tmp_path / "destination", tmp_path / "missing.json"),
        (), 1024 * 1024, 30,
    )
    with pytest.raises(PostgresBackupError, match="evaluation_staging_backup_forbidden"):
        _spec(spec)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("kind", ["production", "workbench"])
def test_evaluation_binding_uses_registered_deployment_kind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    """工作台暂存库和正式暂存库均须按自己登记的类型完成严格绑定检查。"""
    application = replace(_binding(tmp_path).application, backup_binding=None)
    monkeypatch.setattr(maintenance, "_read", lambda _path: json.dumps({"deployment_kind": kind}).encode())
    observed: list[str] = []

    def load(_path: Path, *, expected_deployment_kind: str) -> ApplicationPostgresBinding:
        """记录真实登记类型，其他严格校验仍由生产加载器负责。"""
        observed.append(expected_deployment_kind)
        return application

    monkeypatch.setattr(maintenance, "load_application_postgres_binding", load)
    assert maintenance._load_evaluation_application(tmp_path / "application.json") is application
    assert observed == [kind]


def test_evaluation_binding_rejects_other_type_or_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未知类型和允许备份的实例不能登记为评测暂存资源。"""
    path = tmp_path / "application.json"
    monkeypatch.setattr(maintenance, "_read", lambda _path: b'{"deployment_kind":"unknown"}')
    with pytest.raises(ValueError, match="deployment_kind_invalid"):
        maintenance._load_evaluation_application(path)
    monkeypatch.setattr(maintenance, "_read", lambda _path: b'{"deployment_kind":"workbench"}')
    monkeypatch.setattr(maintenance, "load_application_postgres_binding",
                        lambda *_args, **_kwargs: _binding(tmp_path).application)
    with pytest.raises(ValueError, match="must_be_independent"):
        maintenance._load_evaluation_application(path)


def test_evaluation_capacity_is_bound_to_its_own_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即使有登记的采样器，也不能借用另一实例的 PGDATA 或维护角色。"""
    application = replace(_binding(tmp_path).application, backup_binding=None,
                          profiles={"core_maintenance": tmp_path / "maintenance-profile.json"})
    registry = tmp_path / "resources.json"
    sample = tmp_path / "capacity.json"
    values: dict[Path, dict[str, object]] = {
        application.path: {"resources_manifest": str(registry)},
        registry: {"capacity_sampling": {"binding_file": {"path": str(sample)}}},
        sample: maintenance._evaluation_capacity_configuration(application),
    }
    monkeypatch.setattr(maintenance, "_read", lambda path: json.dumps(values[path]).encode())
    commands = (("systemctl", "enable", "--now", "evaluation.timer"),)
    monkeypatch.setattr(maintenance, "managed_capacity_start_commands", lambda _binding: commands)
    assert maintenance._evaluation_capacity_commands(application) == commands
    values[sample]["pgdata"] = str(tmp_path / "other-postgres")
    with pytest.raises(ValueError, match="capacity_binding_mismatch"):
        maintenance._evaluation_capacity_commands(application)


def test_workbench_evaluation_registers_and_starts_missing_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无工作台宿主进程的暂存库也会登记自己的采样器并启动定时器。"""
    application = replace(_binding(tmp_path).application, backup_binding=None, deployment_kind="workbench",
                          profiles={"core_maintenance": tmp_path / "maintenance-profile.json"})
    registry = tmp_path / "resources.json"
    state: dict[Path, bytes] = {
        application.path: json.dumps({"resources_manifest": str(registry)}).encode(),
        registry: b"{}",
        application.generation_binding: json.dumps({"operation_lock": str(tmp_path / "lock"),
                                                    "operation_lock_gid": 10511}).encode(),
    }
    monkeypatch.setattr(maintenance, "_read", lambda path: state[path])
    monkeypatch.setattr(maintenance, "_load_evaluation_application", lambda _path: application)
    monkeypatch.setattr(maintenance, "hold_bound_operation_lock", lambda *_args, **_kwargs: nullcontext())

    def render(configuration: dict[str, object], **paths: Path) -> dict[Path, bytes]:
        """生成测试资产，保留容量绑定的真实身份内容。"""
        return {paths[key]: json.dumps(configuration).encode() if key == "binding_file" else b"unit"
                for key in ("binding_file", "helper_file", "service_file", "timer_file")}

    monkeypatch.setattr(maintenance, "render_capacity_sampling_assets", render)
    monkeypatch.setattr(maintenance, "_write",
                        lambda path, data, **_kwargs: state.__setitem__(path, data))
    commands = (("systemctl", "daemon-reload"), ("systemctl", "enable", "--now", "evaluation.timer"))
    monkeypatch.setattr(maintenance, "managed_capacity_start_commands", lambda _binding: commands)
    invoked: list[tuple[str, ...]] = []

    def systemctl(*arguments: str) -> subprocess.CompletedProcess[bytes]:
        """记录登记单元命令，不执行宿主 systemd。"""
        invoked.append(arguments)
        return subprocess.CompletedProcess(arguments, 0)

    monkeypatch.setattr(maintenance, "_systemctl", systemctl)
    maintenance._ensure_evaluation_capacity(application)
    registered = json.loads(state[registry])["capacity_sampling"]
    assert set(registered) == {"binding_file", "helper_file", "service_file", "timer_file"}
    assert invoked == [("daemon-reload",), ("enable", "--now", "evaluation.timer")]


@pytest.mark.skipif(os.name != "posix", reason="POSIX 文件模式与 umask 校验")
def test_evaluation_assets_keep_declared_mode_under_restrictive_umask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """严格 umask 不能让 systemd 单元与其登记的文件模式不一致。"""
    monkeypatch.setattr(maintenance, "validate_root_exclusive_directory_chain", lambda *_args: None)
    path = tmp_path / "evaluation.service"
    previous = os.umask(0o077)
    try:
        maintenance._write(path, b"unit", mode=0o644)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
