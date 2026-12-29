"""安装并维护独立评测暂存 PG；正式评测结果留在知识库，内部历史不备份、不跨执行保留。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_contracts.deployment.container_application import application_container_configuration_digest_v1
from agent_contracts.deployment.evaluation_postgres import require_evaluation_postgres_profile_bytes
from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from app.infrastructure.app_schema import POSTGRES_SCHEMA_FINGERPRINT, POSTGRES_SCHEMA_VERSION
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.postgres import PostgresDatabase, PostgresProfile, PostgresRow, PostgresTransaction
from app.infrastructure.postgres.credentials import parse_postgres_profile
from app.infrastructure.storage.postgres_erasure import ErasureFilesystem, PostgresPhysicalErasure
from deploy.application_postgres import (
    ApplicationPostgresBinding,
    load_application_postgres_binding,
    managed_capacity_start_commands,
)
from deploy.host_file_security import (
    read_stable_bytes,
    validate_root_exclusive_directory_chain,
)
from scripts.common.python_layout import (
    repository_layout_declarations,
    repository_python_import_paths,
)
from scripts.operations.runtime.application_postgres_capacity import render_capacity_sampling_assets

_FULL_ID = re.compile(r"[0-9a-f]{64}\Z")
_STAGING_ROOT_POLICY = {
    "agent_tasks": ("delete", "任务及其轮次、步骤、输入回执和输出仅属于本次评测。"),
    "conversations": ("delete", "会话及其消息、事实、操作回执和附件仅属于本次评测。"),
    "business_audit_events": ("delete", "暂存审计事件不属于正式评测结果。"),
    "request_concurrency_leases": ("delete", "评测请求退出后不保留并发租约。"),
    "request_rate_events": ("delete", "请求速率窗口不跨评测执行保留。"),
    "knowledge_revocations": ("delete", "暂存实例的撤销投影随本次内部历史清理。"),
    "physical_erasure_obligations": ("delete", "本次清理的物理证据由 app_ops 保存。"),
    "audit_reference_claims": ("delete", "审计事件与操作回执删除后释放其引用占位。"),
    "workspace_agent_preferences": ("delete", "暂存账号的收藏和最近使用记录不跨评测执行保留。"),
    "workspace_agents": ("retain", "智能体目录为实例配置，后续评测仍使用安装的预置身份。"),
    "workspace_agent_versions": ("retain", "保留与目录和发布身份配对的不可变配置版本。"),
    "workspace_agent_audit": ("retain", "保留与配置发布版本匹配的管理记录。"),
    "storage_metadata": ("retain", "保留会话隔离方式和治理账本初始化标记。"),
    "model_selection": ("retain", "保留实例受理新任务的默认模型。"),
    "model_configuration_revisions": ("retain", "实例模型配置及修订供后续评测受理使用。"),
    "plugin_configuration_revisions": ("retain", "实例插件配置及修订供后续评测受理使用。"),
}


def _staging_dispositions(rows: list[PostgresRow]) -> dict[str, tuple[str, str]]:
    """沿已验证安装目录的删除级联归类全部持久表；遗漏或保留冲突必须先于删除暴露。"""
    tables = {row["table_name"] for row in rows}
    if any(not name.isascii() or not name.isidentifier() for name in tables):
        raise ValueError("evaluation_postgres_table_identity_invalid")
    if missing := _STAGING_ROOT_POLICY.keys() - tables:
        raise ValueError("evaluation_postgres_cleanup_policy_missing:" + ",".join(sorted(missing)))
    dispositions = dict(_STAGING_ROOT_POLICY)
    cleared = {table for table, (action, _) in dispositions.items() if action == "delete"}
    while True:
        previous = len(cleared)
        for row in rows:
            table, parent = row["table_name"], row["cascade_parent"]
            if row["parent_schema"] != "app_core" or parent not in cleared:
                continue
            if table in dispositions and dispositions[table][0] == "retain":
                raise ValueError(f"evaluation_postgres_cleanup_retained_cascade:{table}:{parent}")
            if table not in cleared:
                dispositions[table] = ("cascade", f"沿 {parent} 的 ON DELETE CASCADE 清理。")
                cleared.add(table)
        if len(cleared) == previous:
            break
    if unknown := tables - dispositions.keys():
        raise ValueError("evaluation_postgres_cleanup_unclassified:" + ",".join(sorted(unknown)))
    return dispositions


async def _retained_table_digest(transaction: PostgresTransaction, table: str) -> str:
    """完整行按固定字节顺序有界读取，配置修订数量不决定 Python 内存占用。"""
    await transaction.execute(
        "DECLARE evaluation_retained NO SCROLL CURSOR FOR "
        "SELECT row_to_json(retained)::text COLLATE \"C\" AS body FROM app_core."
        + '"' + table + '" AS retained ORDER BY body'
    )
    digest = hashlib.sha256()
    while rows := await transaction.fetch_all("FETCH FORWARD 100 FROM evaluation_retained"):
        for row in rows:
            body = row["body"].encode("utf-8")
            digest.update(len(body).to_bytes(8, "big"))
            digest.update(body)
    await transaction.execute("CLOSE evaluation_retained")
    return digest.hexdigest()


def _read(path: Path, mode: int = 0o600) -> bytes:
    """宿主输入只接受受保护祖先链中的 root 单链接普通文件。"""
    validate_root_exclusive_directory_chain(path.parent, set())
    info = path.lstat()
    if (not path.is_absolute() or path.resolve() != path or not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0 or info.st_gid != 0 or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != mode):
        raise ValueError("evaluation_postgres_file_unprotected")
    return read_stable_bytes(path, maximum_bytes=1048576)


def _write(path: Path, data: bytes, *, mode: int = 0o600, replace: bool = False) -> None:
    """只原子替换本模块闭集状态；配置和 Secret 安装不覆盖任何既有文件。"""
    validate_root_exclusive_directory_chain(path.parent, set())
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            _read(path, mode)
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
            temporary.unlink()
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _object(raw: bytes) -> dict[str, Any]:
    """严格解析宿主 JSON 对象，不接受重复键或非对象输入。"""
    value = loads_strict_json(raw.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("evaluation_postgres_object_required")
    return value


def _load_evaluation_application(path: Path) -> ApplicationPostgresBinding:
    """按登记的部署类型读取独立暂存库；不接受其他类型、活动实例或备份绑定。"""
    document = _object(_read(path))
    kind = document.get("deployment_kind")
    if kind not in ("production", "workbench"):
        raise ValueError("evaluation_postgres_deployment_kind_invalid")
    application = load_application_postgres_binding(path, expected_deployment_kind=kind)
    if not application.instance_id.endswith("-evaluation") or application.backup_binding is not None:
        raise ValueError("evaluation_postgres_must_be_independent")
    return application


def _systemctl(*arguments: str) -> subprocess.CompletedProcess[bytes]:
    """有界调用固定 systemctl，仅管理登记的恢复单元。"""
    return subprocess.run(["/usr/bin/systemctl", *arguments], capture_output=True, timeout=30, check=False)


def _evaluation_capacity_configuration(application: ApplicationPostgresBinding) -> dict[str, object]:
    """从同一数据库绑定投影容量采样身份，不引用活动应用的采样结果。"""
    return {
        "format": "lyraflockPostgresCapacity/v1", "instance_id": application.instance_id,
        "database_id": application.database_id, "storage_generation": application.storage_generation,
        "profile_file": str(application.profiles["core_maintenance"]), "pgdata": str(application.pgdata),
        "device": application.pgdata_device, "inode": application.pgdata_inode,
    }


def _evaluation_capacity_commands(application: ApplicationPostgresBinding) -> tuple[tuple[str, ...], ...]:
    """采样内容与原暂存库身份一致后才接受已登记文件和 systemd 单元。"""
    document = _object(_read(application.path))
    resources = _object(_read(Path(document["resources_manifest"])))
    sampling = resources.get("capacity_sampling")
    if not isinstance(sampling, dict) or not isinstance(sampling.get("binding_file"), dict):
        raise ValueError("evaluation_postgres_capacity_unregistered")
    path = sampling["binding_file"].get("path")
    if not isinstance(path, str) or _object(_read(Path(path))) != _evaluation_capacity_configuration(application):
        raise ValueError("evaluation_postgres_capacity_binding_mismatch")
    return managed_capacity_start_commands(application)


def _ensure_evaluation_capacity(application: ApplicationPostgresBinding) -> None:
    """独立工作台暂存库登记自己的宿主采样器；已有采样器必须通过原资源清单校验。"""
    document = _object(_read(application.path))
    registry = Path(document["resources_manifest"])
    resources = _object(_read(registry))
    if "capacity_sampling" not in resources:
        if application.deployment_kind != "workbench":
            raise ValueError("evaluation_postgres_capacity_unregistered")
        root = application.path.parent
        name = "lyraflock-" + application.instance_id + "-postgres-capacity"
        paths = {
            "binding_file": root / "postgres-capacity.json",
            "helper_file": root / "sample-postgres-capacity",
            "service_file": Path("/etc/systemd/system") / (name + ".service"),
            "timer_file": Path("/etc/systemd/system") / (name + ".timer"),
        }
        assets = render_capacity_sampling_assets(
            _evaluation_capacity_configuration(application),
            python=application.python_executable, code_root=application.code_root,
            binding_file=paths["binding_file"], helper_file=paths["helper_file"],
            service_file=paths["service_file"], timer_file=paths["timer_file"],
        )
        generation = _object(_read(application.generation_binding))
        with hold_bound_operation_lock(
            Path(generation["operation_lock"]), mode=OperationLockMode.EXCLUSIVE_MAINTENANCE,
            owner_uid=0, owner_gid=generation["operation_lock_gid"], expected_effective_uid=0,
        ):
            if _load_evaluation_application(application.path).digest != application.digest:
                raise ValueError("evaluation_postgres_installation_changed")
            resources = _object(_read(registry))
            if "capacity_sampling" in resources or any(path.exists() or path.is_symlink() for path in paths.values()):
                raise ValueError("evaluation_postgres_capacity_collision")
            for key, path in paths.items():
                mode = 0o600 if key == "binding_file" else 0o750 if key == "helper_file" else 0o644
                _write(path, assets[path], mode=mode)
            resources["capacity_sampling"] = {
                key: {"path": str(path), "sha256": hashlib.sha256(assets[path]).hexdigest()}
                for key, path in paths.items()
            }
            _write(registry, canonical_json_bytes(resources), replace=True)
    for command in _evaluation_capacity_commands(application):
        if command[0] != "systemctl" or _systemctl(*command[1:]).returncode:
            raise ValueError("evaluation_postgres_capacity_start_failed")


@dataclass(frozen=True, slots=True)
class EvaluationBinding:
    """已安装核心资源、原运行角色和独立维护角色的同谱系固定组合。"""

    value: dict[str, Any]
    digest: str
    application: ApplicationPostgresBinding
    runtime: PostgresProfile
    maintenance: PostgresProfile


def load_evaluation_binding(path: Path, *, require_timer: bool = True) -> EvaluationBinding:
    """复核原安装摘要、消费者登记、Secret、固定入口和定时恢复，不能接受手写后缀替身。"""
    raw = _read(path)
    value = _object(raw)
    expected = {
        "format", "registration_file", "application_binding", "application_binding_sha256",
        "resources_manifest", "runtime_secret_file", "runtime_secret_sha256", "active_profile_file",
        "active_profile_sha256", "helper_file", "helper_sha256", "operation_lock", "state_file",
        "service_file", "service_sha256", "timer_file", "timer_sha256", "instance_id", "database_id",
        "storage_generation", "retention", "backup_policy",
    }
    if (set(value) != expected or value["format"] != "lyraflockEvaluationPostgres/v1"
            or value["registration_file"] != str(path) or value["retention"] != "execution_only"
            or value["backup_policy"] != "forbidden"):
        raise ValueError("evaluation_postgres_registration_invalid")
    application = _load_evaluation_application(Path(value["application_binding"]))
    if application.digest != value["application_binding_sha256"]:
        raise ValueError("evaluation_postgres_installation_changed")
    source = read_stable_bytes(application.profiles["app_core"], maximum_bytes=65536)
    runtime = parse_postgres_profile(source)
    require_evaluation_postgres_profile_bytes(source)
    active_raw = read_stable_bytes(Path(value["active_profile_file"]), maximum_bytes=65536)
    active = parse_postgres_profile(active_raw)
    if (hashlib.sha256(active_raw).hexdigest() != value["active_profile_sha256"]
            or runtime.database_id == active.database_id or runtime.instance_id == active.instance_id
            or (runtime.hostaddr, runtime.port) == (active.hostaddr, active.port)
            or runtime.dbname == "knowledge_base"):
        raise ValueError("evaluation_postgres_must_be_independent")
    secret = _read(Path(value["runtime_secret_file"]), 0o400)
    if secret != source or hashlib.sha256(secret).hexdigest() != value["runtime_secret_sha256"]:
        raise ValueError("evaluation_postgres_secret_changed")
    maintenance = parse_postgres_profile(_read(application.profiles["core_maintenance"]))
    for profile in (runtime, maintenance):
        if (profile.instance_id, profile.database_id, profile.storage_generation) != (
            value["instance_id"], value["database_id"], value["storage_generation"],
        ):
            raise ValueError("evaluation_postgres_profile_identity_changed")
    if (maintenance.purpose, maintenance.domain) != ("maintenance", "app_core"):
        raise ValueError("evaluation_postgres_maintenance_role_invalid")
    for name, mode in (("helper", 0o700), ("service", 0o644), ("timer", 0o644)):
        if hashlib.sha256(_read(Path(value[name + "_file"]), mode)).hexdigest() != value[name + "_sha256"]:
            raise ValueError("evaluation_postgres_installed_asset_changed")
    digest = hashlib.sha256(raw).hexdigest()
    resources = _object(_read(Path(value["resources_manifest"])))
    if resources.get("evaluation_staging_consumer") != {"path": str(path), "sha256": digest}:
        raise ValueError("evaluation_postgres_consumer_not_registered")
    if require_timer:
        timer = Path(value["timer_file"]).name
        if any(_systemctl(action, timer).returncode for action in ("is-enabled", "is-active")):
            raise ValueError("evaluation_postgres_recovery_timer_unavailable")
        capacity_timer = _evaluation_capacity_commands(application)[-1][-1]
        if any(_systemctl(action, capacity_timer).returncode for action in ("is-enabled", "is-active")):
            raise ValueError("evaluation_postgres_capacity_timer_unavailable")
    return EvaluationBinding(value, digest, application, runtime, maintenance)


async def clear_evaluation_staging(database: PostgresDatabase, files: ErasureFilesystem, *,
                                   runtime_role: str, operation_ref: str, revision: int) -> dict[str, object]:
    """按根策略和安装外键清空暂存内容、核对保留值；物理证据形成前不释放宿主 fence。"""
    await database.validate_schema(domain="app_core", version=POSTGRES_SCHEMA_VERSION,
                                   fingerprint=POSTGRES_SCHEMA_FINGERPRINT)
    deadline = time.monotonic() + 300
    async with database.transaction(deadline=deadline) as transaction:
        await transaction.lock("evaluation-staging", database.profile.instance_id)
        sessions = await transaction.fetch_one(
            "SELECT count(*) AS count FROM pg_catalog.pg_stat_activity WHERE datname=current_database() "
            "AND usename=%s", (runtime_role,),
        )
        if sessions is None or sessions["count"] != 0:
            raise ValueError("evaluation_postgres_runtime_sessions_remain")
        databases = await transaction.fetch_all("SELECT datname FROM pg_catalog.pg_database WHERE NOT datistemplate")
        if {row["datname"] for row in databases} != {"postgres", database.profile.dbname}:
            raise ValueError("evaluation_postgres_cluster_not_exclusive")
        dispositions = _staging_dispositions(await transaction.fetch_all(
            "SELECT c.relname AS table_name,parent.relname AS cascade_parent,pn.nspname AS parent_schema "
            "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "LEFT JOIN pg_catalog.pg_constraint fk ON fk.conrelid=c.oid AND fk.contype='f' AND fk.confdeltype='c' "
            "LEFT JOIN pg_catalog.pg_class parent ON parent.oid=fk.confrelid "
            "LEFT JOIN pg_catalog.pg_namespace pn ON pn.oid=parent.relnamespace "
            "WHERE n.nspname='app_core' AND c.relkind IN ('r','p','m','f') "
            "ORDER BY c.relname,parent.relname"
        ))
        retained = {table: await _retained_table_digest(transaction, table)
                    for table, (action, _) in dispositions.items() if action == "retain"}
        # 先删除业务根触发外键与审计引用释放，最后清理审计占位。
        for table, (action, _) in dispositions.items():
            if action == "delete":
                await transaction.execute(f'DELETE FROM app_core."{table}"')
        for table, (action, _) in dispositions.items():
            if action == "retain":
                if await _retained_table_digest(transaction, table) != retained[table]:
                    raise ValueError("evaluation_postgres_cleanup_retained_changed:" + table)
            else:
                row = await transaction.fetch_one(f'SELECT EXISTS(SELECT 1 FROM app_core."{table}") AS present')
                if row is None or row["present"]:
                    raise ValueError("evaluation_postgres_cleanup_incomplete:" + table)
    async with BoundedBlockingIoRunner(max_workers=1, max_pending_operations=0) as runner:
        physical = PostgresPhysicalErasure(database, files, runner)
        receipt = await physical.execute(operation_ref, revision, deadline=deadline)
    return {**receipt, "tables": [{"table": table, "action": action, "reason": reason}
                                  for table, (action, reason) in sorted(dispositions.items())]}


def _inspect_container(identifier: str) -> dict[str, Any] | None:
    """只读精确 full ID；缺席必须由成功的完整容器 ID 清单证明。"""
    if _FULL_ID.fullmatch(identifier) is None:
        raise ValueError("evaluation_postgres_container_id_invalid")
    result = subprocess.run(["/usr/bin/docker", "container", "inspect", identifier],
                            capture_output=True, timeout=30, check=False)
    if result.returncode == 0:
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or len(rows) != 1 or rows[0].get("Id") != identifier:
            raise ValueError("evaluation_postgres_container_identity_invalid")
        return dict(rows[0])
    listing = subprocess.run(["/usr/bin/docker", "ps", "-aq", "--no-trunc"],
                             capture_output=True, timeout=30, check=False)
    if listing.returncode != 0 or identifier.encode() in listing.stdout.splitlines():
        raise ValueError("evaluation_postgres_container_unknown")
    return None


def _matches_original_container(row: dict[str, Any], expected: str) -> bool:
    """允许 Docker 将默认 OOM 开关在 false 与 null 间转换，其他配置仍须精确匹配。"""
    if application_container_configuration_digest_v1(row) == expected:
        return True
    host = row.get("HostConfig")
    if not isinstance(host, dict) or "OomKillDisable" not in host:
        return False
    value = host["OomKillDisable"]
    if value is not None and value is not False:
        return False
    alternate = dict(row)
    alternate["HostConfig"] = {**host, "OomKillDisable": False if value is None else None}
    return application_container_configuration_digest_v1(alternate) == expected


def _stop_original(container: dict[str, Any] | None) -> None:
    """孤儿恢复只能停止 pending 中的同一完整容器身份，不接管活动或另一次评测。"""
    if container is None:
        return
    row = _inspect_container(container["id"])
    if row is None:
        return
    if not _matches_original_container(row, container["digest"]):
        raise ValueError("evaluation_postgres_original_container_changed")
    if row["State"]["Running"]:
        result = subprocess.run(["/usr/bin/docker", "stop", "--timeout", "15", container["id"]],
                                capture_output=True, timeout=30, check=False)
        if result.returncode != 0:
            raise ValueError("evaluation_postgres_container_stop_unknown")
    row = _inspect_container(container["id"])
    if row is not None and row["State"]["Running"]:
        raise ValueError("evaluation_postgres_container_still_running")


def _state(binding: EvaluationBinding) -> dict[str, Any]:
    """核验持久 fence 的谱系、阶段、修订和原容器闭集。"""
    value = _object(_read(Path(binding.value["state_file"])))
    if (set(value) != {"format", "registration_sha256", "phase", "revision", "operation_ref", "container", "receipt"}
            or value["format"] != "lyraflockEvaluationPostgresFence/v1"
            or value["registration_sha256"] != binding.digest
            or value["phase"] not in {"clean", "cleaning", "running"}
            or type(value["revision"]) is not int or value["revision"] < 0):
        raise ValueError("evaluation_postgres_fence_invalid")
    if value["phase"] != "clean" and (not isinstance(value["operation_ref"], str)
            or re.fullmatch(r"evaluation_[0-9a-f]{32}", value["operation_ref"]) is None):
        raise ValueError("evaluation_postgres_fence_invalid")
    container = value["container"]
    if container is not None and (not isinstance(container, dict) or set(container) != {"id", "digest"}
            or not isinstance(container["id"], str) or _FULL_ID.fullmatch(container["id"]) is None
            or not isinstance(container["digest"], str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", container["digest"]) is None):
        raise ValueError("evaluation_postgres_fence_invalid")
    if (value["phase"] == "running" and container is None
            or value["phase"] == "clean" and (container is not None or value["operation_ref"] is not None
                                               or not isinstance(value["receipt"], dict))):
        raise ValueError("evaluation_postgres_fence_invalid")
    return value


def _save(binding: EvaluationBinding, state: dict[str, Any]) -> None:
    """在持有实例锁时原子替换同一 fence 文件，不清理未知成员。"""
    _write(Path(binding.value["state_file"]), canonical_json_bytes(state), replace=True)


async def _clean(binding: EvaluationBinding, state: dict[str, Any]) -> None:
    """所有失败保留原 operation_ref；未知提交和物理中断按同一义务续行。"""
    _stop_original(state["container"])
    state["phase"] = "cleaning"
    _save(binding, state)
    async with PostgresDatabase(binding.maintenance) as database:
        receipt = await clear_evaluation_staging(database, ErasureFilesystem(
            binding.application.pgdata, binding.application.pgdata_device, binding.application.pgdata_inode,
        ), runtime_role=binding.runtime.user, operation_ref=state["operation_ref"], revision=state["revision"])
    state.update(phase="clean", operation_ref=None, container=None, receipt=receipt)
    _save(binding, state)


async def lifecycle(binding: EvaluationBinding, action: str, container_id: str | None) -> None:
    """调用者已持同一内核锁；恢复先清旧义务，再持久登记新容器，之后才能启动工作器。"""
    state = _state(binding)
    if action == "begin":
        if not isinstance(container_id, str):
            raise ValueError("evaluation_postgres_container_required")
        row = _inspect_container(container_id)
        if row is None or row["State"]["Running"] or row["State"]["Status"] != "created":
            raise ValueError("evaluation_postgres_container_must_not_have_started")
        # 容器必须实际挂载本次交付的运行 Secret，不能用任意停机容器骗取清理能力。
        mounts = row.get("Mounts", [])
        if not any(m.get("Destination") == "/run/secrets/application_evaluation_postgres" and not m.get("RW")
                   and hashlib.sha256(read_stable_bytes(Path(m["Source"]), maximum_bytes=65536)).hexdigest()
                   == binding.value["runtime_secret_sha256"] for m in mounts):
            raise ValueError("evaluation_postgres_container_secret_unbound")
        if state["phase"] != "clean":
            await _clean(binding, state)
        state.update(phase="cleaning", revision=state["revision"] + 1,
                     operation_ref="evaluation_" + uuid.uuid4().hex, container=None, receipt=None)
        _save(binding, state)
        await _clean(binding, state)
        state.update(phase="running", revision=state["revision"] + 1,
                     operation_ref="evaluation_" + uuid.uuid4().hex,
                     container={"id": container_id, "digest": application_container_configuration_digest_v1(row)},
                     receipt=None)
        _save(binding, state)
    elif action in {"finish", "recover"}:
        if (action == "finish" and state["phase"] != "clean" and state["container"] is not None
                and (not isinstance(state["container"], dict) or state["container"].get("id") != container_id)):
            raise ValueError("evaluation_postgres_fence_owner_mismatch")
        if state["phase"] != "clean":
            await _clean(binding, state)
    else:
        raise ValueError("evaluation_postgres_action_invalid")


def _require_lock(path: Path, inherited: int | None) -> tuple[int, bool]:
    """继承父宿主的同一 open-file-description；timer 独立非阻塞获取，不能抢运行中的执行。"""
    import fcntl

    _read(path)
    owned = inherited is None
    descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW) if inherited is None else inherited
    try:
        if not os.path.samestat(os.fstat(descriptor), path.stat(follow_symlinks=False)):
            raise ValueError("evaluation_postgres_lock_changed")
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return descriptor, owned
    except BaseException:
        if owned:
            os.close(descriptor)
        raise


def helper_main(*, registration_file: Path) -> int:
    """固定 root wrapper；维护凭据和配置路径从不进入工作器参数或挂载。"""
    try:
        if os.name != "posix" or os.geteuid() != 0 or len(sys.argv) != 2:
            raise ValueError("evaluation_postgres_root_required")
        action = sys.argv[1]
        binding = load_evaluation_binding(registration_file, require_timer=action != "recover")
        if action == "recover":
            request: dict[str, Any] = {"registration_sha256": binding.digest, "lock_fd": None, "container_id": None}
        else:
            request = _object(sys.stdin.buffer.read(65537))
        if (set(request) != {"registration_sha256", "lock_fd", "container_id"}
                or request["registration_sha256"] != binding.digest):
            raise ValueError("evaluation_postgres_request_invalid")
        if action != "verify":
            descriptor, owned = _require_lock(Path(binding.value["operation_lock"]), request["lock_fd"])
            try:
                asyncio.run(lifecycle(binding, action, request["container_id"]))
            finally:
                if owned:
                    os.close(descriptor)
        sys.stdout.buffer.write(b'{"status":"ok"}')
        return 0
    except BlockingIOError:
        # timer看到活跃锁是无操作；运行入口的竞争仍失败，由宿主稍后重新受理。
        return 0 if len(sys.argv) == 2 and sys.argv[1] == "recover" else 2
    except Exception:
        sys.stderr.write("evaluation_postgres_lifecycle_failed\n")
        return 2


def _helper_wrapper(python: Path, code_root: Path, registration: Path) -> bytes:
    """为暂存库登记受信解释器与受限恢复入口。"""
    packages = repository_layout_declarations(code_root / "pyproject.toml", repository_root=code_root)
    roots = repository_python_import_paths(packages, include_devtools=False)
    program = ("import sys;from pathlib import Path;"
               f"sys.path[:0]={[str(code_root / path) for path in roots]!r};"
               "from scripts.operations.evaluation_postgres import helper_main;"
               f"raise SystemExit(helper_main(registration_file=Path({str(registration)!r})))")
    return ("#!/bin/sh\nexec " + shlex.quote(str(python)) + " -I -B -c "
            + shlex.quote(program) + ' "$@"\n').encode()


def install_registration(request_file: Path, expected_digest: str) -> None:
    """核心安装完成后登记唯一知识消费者；先注册全部资源，最后启用固定恢复定时器。"""
    if os.name != "posix" or os.geteuid() != 0:
        raise ValueError("evaluation_postgres_install_requires_root")
    raw = _read(request_file)
    if hashlib.sha256(raw).hexdigest() != expected_digest:
        raise ValueError("evaluation_postgres_install_request_changed")
    request = _object(raw)
    if set(request) != {"application_binding", "active_profile_file", "registration_file", "runtime_secret_file"}:
        raise ValueError("evaluation_postgres_install_request_invalid")
    application = _load_evaluation_application(Path(request["application_binding"]))
    runtime_raw = read_stable_bytes(application.profiles["app_core"], maximum_bytes=65536)
    require_evaluation_postgres_profile_bytes(runtime_raw)
    runtime = parse_postgres_profile(runtime_raw)
    active_path = Path(request["active_profile_file"])
    validate_root_exclusive_directory_chain(active_path.parent, set())
    active_info = active_path.stat(follow_symlinks=False)
    if not stat.S_ISREG(active_info.st_mode) or active_info.st_nlink != 1 or active_info.st_mode & 0o077:
        raise ValueError("evaluation_postgres_active_profile_unprotected")
    active_raw = read_stable_bytes(active_path, maximum_bytes=65536)
    active = parse_postgres_profile(active_raw)
    if (runtime.instance_id == active.instance_id or runtime.database_id == active.database_id
            or (runtime.hostaddr, runtime.port) == (active.hostaddr, active.port)
            or runtime.dbname == "knowledge_base"):
        raise ValueError("evaluation_postgres_must_be_independent")
    registration = Path(request["registration_file"])
    secret = Path(request["runtime_secret_file"])
    if (registration.name != "evaluation-postgres.json"
            or secret != registration.parent / "secrets/application_evaluation_postgres"):
        raise ValueError("evaluation_postgres_consumer_path_invalid")
    application_value = _object(_read(application.path))
    resources_file = Path(application_value["resources_manifest"])
    resources = _object(_read(resources_file))
    if "evaluation_staging_consumer" in resources:
        raise ValueError("evaluation_postgres_consumer_already_registered")
    root = application.path.parent
    helper, lock, state = (root / "evaluation-postgres-helper", root / "evaluation-postgres.lock",
                           root / "evaluation-postgres-fence.json")
    name = "lyraflock-evaluation-postgres-" + hashlib.sha256(runtime.instance_id.encode()).hexdigest()[:20]
    service_file = Path("/etc/systemd/system") / (name + ".service")
    timer_file = Path("/etc/systemd/system") / (name + ".timer")
    wrapper = _helper_wrapper(application.python_executable, application.code_root, registration)
    # systemd ExecStart 不经过shell；JSON双引号保护空格并拒绝控制字符/格式符。
    if any(char in str(helper) for char in "\r\n%"):
        raise ValueError("evaluation_postgres_helper_path_invalid")
    service = ("[Unit]\nDescription=Recover isolated evaluation PostgreSQL staging\n"
               "[Service]\nType=oneshot\nUser=root\nUMask=0077\nTimeoutStartSec=330\n"
               "ExecStart=" + json.dumps(str(helper)) + " recover\n").encode()
    timer = (b"[Unit]\nDescription=Recover interrupted evaluation PostgreSQL staging\n"
             b"[Timer]\nOnBootSec=30s\nOnUnitActiveSec=60s\nAccuracySec=1s\n"
             b"[Install]\nWantedBy=timers.target\n")
    value = {
        "format": "lyraflockEvaluationPostgres/v1", "registration_file": str(registration),
        "application_binding": str(application.path), "application_binding_sha256": application.digest,
        "resources_manifest": str(resources_file), "runtime_secret_file": str(secret),
        "runtime_secret_sha256": hashlib.sha256(runtime_raw).hexdigest(), "active_profile_file": str(active_path),
        "active_profile_sha256": hashlib.sha256(active_raw).hexdigest(), "helper_file": str(helper),
        "helper_sha256": hashlib.sha256(wrapper).hexdigest(), "operation_lock": str(lock), "state_file": str(state),
        "service_file": str(service_file), "service_sha256": hashlib.sha256(service).hexdigest(),
        "timer_file": str(timer_file), "timer_sha256": hashlib.sha256(timer).hexdigest(),
        "instance_id": runtime.instance_id, "database_id": runtime.database_id,
        "storage_generation": runtime.storage_generation, "retention": "execution_only", "backup_policy": "forbidden",
    }
    content = canonical_json_bytes(value)
    digest = hashlib.sha256(content).hexdigest()
    artifacts = (
        (secret, runtime_raw, 0o400),
        (helper, wrapper, 0o700),
        (lock, b"", 0o600),
        (
            state,
            canonical_json_bytes(
                {
                    "format": "lyraflockEvaluationPostgresFence/v1",
                    "registration_sha256": digest,
                    "phase": "cleaning",
                    "revision": 1,
                    "operation_ref": "evaluation_" + uuid.uuid4().hex,
                    "container": None,
                    "receipt": None,
                }
            ),
            0o600,
        ),
        (service_file, service, 0o644),
        (timer_file, timer, 0o644),
        (registration, content, 0o600),
    )
    if any(path.exists() or path.is_symlink() for path, _data, _mode in artifacts):
        raise ValueError("evaluation_postgres_install_collision")
    _ensure_evaluation_capacity(application)
    for path, data, mode in artifacts:
        _write(path, data, mode=mode)
    generation = _object(_read(application.generation_binding))
    # 与核心安装/发布共用源实例操作锁，并在锁内重读清单，避免覆盖其它已登记消费者。
    with hold_bound_operation_lock(
        Path(generation["operation_lock"]), mode=OperationLockMode.EXCLUSIVE_MAINTENANCE,
        owner_uid=0, owner_gid=generation["operation_lock_gid"], expected_effective_uid=0,
    ):
        if _load_evaluation_application(application.path).digest != application.digest:
            raise ValueError("evaluation_postgres_installation_changed")
        resources = _object(_read(resources_file))
        if "evaluation_staging_consumer" in resources:
            raise ValueError("evaluation_postgres_consumer_already_registered")
        resources["evaluation_staging_consumer"] = {"path": str(registration), "sha256": digest}
        _write(resources_file, canonical_json_bytes(resources), replace=True)
    binding = load_evaluation_binding(registration, require_timer=False)
    descriptor, owned = _require_lock(lock, None)
    try:
        asyncio.run(lifecycle(binding, "recover", None))
    finally:
        if owned:
            os.close(descriptor)
    if _systemctl("daemon-reload").returncode or _systemctl("enable", "--now", timer_file.name).returncode:
        raise ValueError("evaluation_postgres_timer_install_failed")
    load_evaluation_binding(registration)


def main() -> int:
    """安装请求通过文件和摘要固定；运行 helper 不接受任何自由数据库路径。"""
    parser = argparse.ArgumentParser(description="登记评测暂存 PostgreSQL 及固定恢复单元", allow_abbrev=False)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--expected-digest", required=True)
    args = parser.parse_args()
    install_registration(args.request, args.expected_digest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
