"""停写后切换已准备的同版知识服务，不替换工作台、账户库或已有索引。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sysconfig
from contextlib import ExitStack
from pathlib import Path

from agent_contracts.deployment.runtime_layout import HOST_SYSTEMCTL_EXECUTABLE_PATH
from app.composition.workbench.installation import (
    WorkbenchInstallation,
    installation_json,
    load_bound_installation,
    require_installation_paths_without_redirects,
)
from app.filesystem.runtime_volume_locks import OperationLockMode, hold_bound_operation_lock
from deploy.knowledge_base.install_linux import (
    KnowledgeInstallation,
    finalize_workbench_task_runtime,
)
from deploy.knowledge_base.install_support import (
    RuntimeCandidateIdentity,
)
from deploy.knowledge_base.install_tasks import KnowledgeTaskAssets
from deploy.workbench_host import install_linux as host
from deploy.workbench_host.application_database import open_maintenance_database
from deploy.workbench_host.native_installation import (
    native_binding_path,
    require_application_reconciliation_complete,
    require_new_binding,
)
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from lyraflock_server.native.runtime_lease import operation_lock_path
from scripts.common.candidate_wheel import CandidateWheel, verify_installed_candidate
from scripts.common.install_candidate import main as install_candidate
from scripts.common.install_candidate import selected_candidate

_INVALID = "maintenance_knowledge_binding_invalid"


def _fingerprint(installation: WorkbenchInstallation) -> str:
    """暂停时保留原安装身份及实际应用授权摘要，防止换目录或同名重建后继承旧资料。"""
    raw = read_trusted_root_regular_v1(native_binding_path(installation), mode=0o444, maximum_bytes=16_384)
    return hashlib.sha256(installation_json(installation).encode() + raw).hexdigest()


def _validate_inputs(
    current: WorkbenchInstallation, config: Path, assets: Path, inputs: KnowledgeInstallation,
) -> CandidateWheel:
    wheel = selected_candidate("knowledge", config, assets, repository_root=current.repository_root)
    verify_installed_candidate(wheel)
    task = KnowledgeTaskAssets.read(assets)
    if (inputs.source_commit != current.frontend_source_commit
            or inputs.runtime_candidate_identity != RuntimeCandidateIdentity.from_candidate(wheel)
            or task.operator_account != current.application_instance_resources.service("backend")[1]
            or task.query is None or task.query.task_model_environment != current.formal_environment_file):
        raise ValueError(_INVALID)
    return wheel


def _attach(
    current: WorkbenchInstallation, root: Path,
) -> tuple[WorkbenchInstallation, KnowledgeInstallation, CandidateWheel]:
    if current.knowledge_root is not None:
        raise ValueError("maintenance_knowledge_action_invalid")
    config, assets = root / "service-installation.json", root / "task-assets.json"
    inputs = KnowledgeInstallation.read_installed(config)
    if root != inputs.isolated_root:
        raise ValueError(_INVALID)
    wheel = _validate_inputs(current, config, assets, inputs)
    target = WorkbenchInstallation.model_validate({
        **current.model_dump(), "knowledge_root": root, "knowledge_run_ref": inputs.run_ref,
        "knowledge_instance_resources": inputs.instance_resources.to_json_object(),
        "suspended_knowledge_digest": None,
    })
    if current.suspended_knowledge_digest is None:
        require_new_binding(target)
    elif _fingerprint(target) != current.suspended_knowledge_digest:
        raise ValueError(_INVALID)
    return target, inputs, wheel


def _suspend(current: WorkbenchInstallation) -> WorkbenchInstallation:
    if current.knowledge_root is None or current.evaluation_required:
        raise ValueError("maintenance_knowledge_action_invalid")
    require_application_reconciliation_complete(current)
    return WorkbenchInstallation.model_validate({
        **current.model_dump(), "knowledge_root": None, "knowledge_run_ref": None,
        "knowledge_instance_resources": None, "suspended_knowledge_digest": _fingerprint(current),
    })


async def _require_drained(current: WorkbenchInstallation) -> None:
    """任务允许在追问时继续用知识。待补答与执行中的工作均须先完成或明确取消。"""
    async with (
        open_maintenance_database(current, "app_core") as database,
        database.transaction(read_only=True) as transaction,
    ):
        pending = await transaction.fetch_one(
            "SELECT 1 AS pending FROM app_core.agent_tasks "
            "WHERE state IN ('queued','running','waiting_input') LIMIT 1"
        )
    if pending is not None:
        raise ValueError("maintenance_knowledge_pending")


def switch_knowledge(
    current: WorkbenchInstallation, *, root: Path | None, confirm: bool,
    prepare: Path | None = None, assets: Path | None = None,
) -> dict[str, object]:
    """只接受同一应用的已准备材料。无确认时仅读取，切换失败则撤回本轮安装文件。"""
    if os.geteuid() != 0:
        raise PermissionError("maintenance_root_linux_required")
    resources = current.application_instance_resources
    mode = OperationLockMode.EXCLUSIVE_MAINTENANCE if confirm else OperationLockMode.SHARED_RUNTIME
    with hold_bound_operation_lock(operation_lock_path(current.installation_path), mode=mode,
                                   owner_uid=0, owner_gid=resources.backend_gid, expected_effective_uid=0):
        if load_bound_installation(current.installation_path) != current:
            raise ValueError(_INVALID)
        if (prepare is None) != (assets is None):
            raise ValueError("maintenance_knowledge_action_invalid")
        if prepare is not None and assets is not None:
            if root is not None or current.knowledge_root or current.suspended_knowledge_digest:
                raise ValueError("maintenance_knowledge_action_invalid")
            pending = KnowledgeInstallation.read(prepare)
            wheel = _validate_inputs(current, prepare, assets, pending)
            if confirm:
                asyncio.run(_require_drained(current))
            args = ["--config", str(prepare), "--task-assets", str(assets), "--defer-finalization"]
            if not confirm:
                args.append("--preflight-static")
            if install_candidate("knowledge", current.repository_root, args):
                raise ValueError(_INVALID)
            return {"action": "prepare", "status": "prepared" if confirm else "preview",
                    "commit": wheel.source_commit, "run_ref": pending.run_ref}
        if root is None:
            target = _suspend(current)
        else:
            target, inputs, wheel = _attach(current, root)
        require_installation_paths_without_redirects(target)
        host._check_workbench_protection(target)
        mounts = host._query_reader_mounts(target) if root is not None else ()
        result: dict[str, object] = {"action": "enable" if root else "disable", "instance": resources.instance_id,
                  "run_ref": current.knowledge_run_ref or target.knowledge_run_ref,
                  "status": "applied" if confirm else "preview"}
        if not confirm:
            return result
        asyncio.run(_require_drained(current))
        account = host._account(resources.service("backend")[1], uid=resources.backend_uid,
                                gid=resources.backend_gid, create=False)
        layout = host._verify_install_source(target.repository_root, installation=target,
                                             installed_root=Path(sysconfig.get_path("purelib")))
        with ExitStack() as rollback:
            rollback.callback(host._run_host, str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "daemon-reload")
            host._install_backend(target, account, mounts, rollback=rollback)
            host._write(target.installation_path, installation_json(target), rollback=rollback)
            host._install_knowledge_access(target, host._helper_bootstrap(target, layout), rollback=rollback)
            if root is not None:
                rollback.callback(host._run_host, str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
                                  "disable", "--now", target.knowledge_resources.target_unit)
                finalize_workbench_task_runtime(source_root=target.repository_root, knowledge_root=root,
                    run_ref=inputs.run_ref, candidate_wheel=wheel, inputs=inputs)
            else:
                host._run_host(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "disable", current.knowledge_resources.target_unit)
            rollback.pop_all()
        return result
