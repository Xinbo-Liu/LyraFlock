"""停服维护窗口中的 MCP 登记；中断只允许按原操作显式恢复。"""

from __future__ import annotations

import os
import shutil
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from uuid import uuid4

from pydantic import TypeAdapter

from agent_contracts.deployment.runtime_layout import MODEL_CATALOG_FILENAME, MODEL_GENERATION_FILENAME
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.plugins.management import PluginTransitionAction, PluginTransitionOperation
from agent_contracts.plugins.models import PluginDeploymentBinding, document_digest
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
    PluginConfigurationNotFound,
)
from app.filesystem.private_files import read_private_configuration_bytes
from app.infrastructure.plugins.configuration import (
    PluginConfigurationError,
    PluginOperationStore,
    atomic_plugin_deployment,
    atomic_private_json,
    parse_plugin_deployments,
    plugin_transition_marker,
    read_private_json,
)
from app.infrastructure.plugins.mcp.configuration import (
    compose_mcp_configuration,
    initial_mcp_policy,
    is_mcp_binding,
)
from app.schemas.mcp_configuration import McpPluginConfiguration
from app.schemas.plugin_configuration import PluginConfiguration
from host_filesystem.file_identity import chmod_directory_nofollow
from host_filesystem.path_safety import has_redirect_path_component

_POLICY = TypeAdapter(PluginConfiguration)


def _read_document(path: Path, *, deployment: bool = False) -> object:
    if not deployment:
        return read_private_json(path)
    owner = path.stat(follow_symlinks=False).st_uid if os.name == "posix" and os.geteuid() == 0 else None
    return loads_strict_json(read_private_configuration_bytes(
        path, purpose="插件登记材料", expected_owner_uid=owner,
    ).decode("utf-8"))


@dataclass(frozen=True, slots=True)
class _Deployment:
    document: dict[str, object]
    bindings: dict[str, PluginDeploymentBinding]

    @property
    def digest(self) -> str:
        return document_digest(self.document)


def _deployment(path: Path) -> _Deployment:
    document = _read_document(path, deployment=True)
    bindings = parse_plugin_deployments(document)
    if not isinstance(document, dict):
        raise ValueError("plugin_deployment_document_invalid")
    return _Deployment(document, {binding.plugin_id: binding for binding in bindings})


def _policy(path: Path) -> PluginConfiguration:
    return _POLICY.validate_python(_read_document(path))


def _policy_digest(configuration: PluginConfiguration) -> str:
    return document_digest(configuration.model_dump(mode="json"))


def _private_directory(path: Path) -> None:
    """仅在已拥有的私有父目录下创建叶目录，root 保留实例运行属主。"""
    if has_redirect_path_component(path):
        raise ValueError("plugin_transition_path_unsafe")
    parent = path.parent.stat(follow_symlinks=False)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    else:
        chmod_directory_nofollow(path, 0o700)
        if os.name == "posix" and os.geteuid() == 0:
            os.chown(path, parent.st_uid, parent.st_gid, follow_symlinks=False)
    metadata = path.stat(follow_symlinks=False)
    if not path.is_dir() or metadata.st_mode & 0o077 or metadata.st_uid != parent.st_uid:
        raise ValueError("plugin_transition_directory_invalid")


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


@dataclass(frozen=True, slots=True)
class PluginTransitionPlan:
    """预览与执行共享同一已验证计划；预览不创建暂存文件或数据库修订。"""

    operation: PluginTransitionOperation
    source: _Deployment
    target: _Deployment
    target_policy: PluginConfiguration

    def preview(self) -> dict[str, object]:
        """展示实际部署与策略差异，凭据只有受控文件引用，不读取内容。"""
        identity = self.operation.plugin_id
        return {
            **asdict(self.operation), "maintenance_required": True,
            "target_deployment": _binding_document(self.target.bindings[identity]),
            "target_policy": self.target_policy.model_dump(mode="json"),
        }


def _binding_document(binding: PluginDeploymentBinding) -> dict[str, object]:
    return {"plugin_id": binding.plugin_id, "implementation_ref": binding.implementation_ref,
            "configuration": loads_strict_json(binding.configuration_json),
            "credential_refs": loads_strict_json(binding.credential_refs_json)}


class PluginTransitionService:
    """调用者必须持有已登记实例的维护锁；本服务不拥有网络、秘密或运行资源。"""

    def __init__(self, *, deployment_file: Path, operations: PluginOperationStore,
                 policies: PluginConfigurationService, instance_id: str, storage_generation: str) -> None:
        self.deployment_file, self.operations, self.policies = deployment_file, operations, policies
        self.instance_id, self.storage_generation = instance_id, storage_generation

    def _receipt(self, operation_id: str) -> PluginTransitionOperation:
        operation = self.operations.load(operation_id)
        if not isinstance(operation, PluginTransitionOperation) or (
                operation.instance_id, operation.storage_generation, operation.deployment_file) != (
                self.instance_id, self.storage_generation, str(self.deployment_file)):
            raise ValueError("plugin_transition_operation_mismatch")
        return operation

    def deployment_digest(self) -> str:
        """返回完整规范部署声明的摘要，用于预览后提交时的精确比较。"""
        return _deployment(self.deployment_file).digest

    def _require_independent_deployment(self) -> None:
        """派生目录缺失或发布标记损坏都不解除实例配置发布的归属。"""
        for filename in (MODEL_GENERATION_FILENAME, MODEL_CATALOG_FILENAME):
            try:
                self.deployment_file.with_name(filename).lstat()
            except FileNotFoundError:
                continue
            raise PluginConfigurationConflict(
                "此实例的插件部署由实例配置发布，请更新 plugins.source.json 或 models.json"
            )

    async def plan(self, *, action: PluginTransitionAction, plugin_id: str, operation_id: str,
                   expected_revision: int, expected_deployment_sha256: str,
                   deployment_file: Path) -> PluginTransitionPlan:
        """核对新增身份、完整部署摘要及其他实例不变，生成停用策略且不写入状态。"""
        if action != "register":
            raise ValueError("plugin_transition_action_invalid")
        self._require_independent_deployment()
        marker = plugin_transition_marker(self.deployment_file)
        if marker.exists() or marker.is_symlink():
            raise PluginConfigurationError("plugin_transition_pending")
        if self.operations.load(operation_id) is not None:
            raise PluginConfigurationConflict("操作 ID 已存在，请显式恢复或使用新的操作 ID")
        source = _deployment(self.deployment_file)
        if source.digest != expected_deployment_sha256:
            raise PluginConfigurationConflict("插件部署声明已改变")
        if type(expected_revision) is not int or expected_revision != 0 or plugin_id in source.bindings:
            raise PluginConfigurationConflict("新增插件身份已经登记")
        try:
            await self.policies.current(plugin_id)
        except PluginConfigurationNotFound:
            pass
        else:
            raise PluginConfigurationConflict("新增插件策略已经存在")
        target = _deployment(deployment_file)
        if plugin_id not in target.bindings or not is_mcp_binding(target.bindings[plugin_id]):
            raise ValueError("plugin_transition_target_invalid")
        if {key: value for key, value in source.bindings.items() if key != plugin_id} != {
                key: value for key, value in target.bindings.items() if key != plugin_id}:
            raise ValueError("plugin_transition_changes_other_instances")
        target_policy = initial_mcp_policy(target.bindings[plugin_id])
        runtime = compose_mcp_configuration(target.bindings[plugin_id], target_policy)
        operation = PluginTransitionOperation(
            operation_id, plugin_id, action, runtime.revision, self.instance_id, self.storage_generation,
            str(self.deployment_file), source.digest, target.digest, _policy_digest(target_policy),
        )
        return PluginTransitionPlan(operation, source, target, target_policy)

    def _staged(self, operation: PluginTransitionOperation) -> PluginTransitionPlan:
        root = self.operations.path / operation.operation_id
        source, target = _deployment(root / "source.json"), _deployment(root / "target.json")
        target_policy = _policy(root / "target-policy.json")
        if (source.digest, target.digest, _policy_digest(target_policy)) != (
                operation.source_deployment_sha256, operation.target_deployment_sha256,
                operation.target_policy_sha256):
            raise ValueError("plugin_transition_staging_changed")
        if not isinstance(target_policy, McpPluginConfiguration):
            raise ValueError("plugin_transition_staging_kind_invalid")
        runtime = compose_mcp_configuration(target.bindings[operation.plugin_id], target_policy)
        if target_policy.enabled or runtime.revision != operation.desired_revision:
            raise ValueError("plugin_transition_staging_revision_invalid")
        return PluginTransitionPlan(operation, source, target, target_policy)

    def _stage(self, plan: PluginTransitionPlan) -> None:
        _private_directory(self.operations.path.parent)
        _private_directory(self.operations.path)
        root = self.operations.path / plan.operation.operation_id
        if root.exists() or root.is_symlink():
            raise PluginConfigurationError("plugin_transition_staging_conflict")
        temporary = self.operations.path / ("." + plan.operation.operation_id + "." + uuid4().hex)
        _private_directory(temporary)
        try:
            atomic_plugin_deployment(temporary / "source.json", plan.source.document)
            atomic_plugin_deployment(temporary / "target.json", plan.target.document)
            atomic_private_json(temporary / "target-policy.json", plan.target_policy.model_dump(mode="json"))
            atomic_private_json(temporary / "operation.json", {"schema": 2, **asdict(plan.operation)})
            os.rename(temporary, root)
            _sync_directory(self.operations.path)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)

    async def execute(self, plan: PluginTransitionPlan) -> PluginTransitionOperation:
        """先完整暂存和建立启动阻断标记，再追加策略、切换声明并解除阻断。"""
        self._require_independent_deployment()
        if self.operations.load(plan.operation.operation_id) is not None:
            raise PluginConfigurationConflict("操作 ID 已存在，请显式恢复")
        self._stage(plan)
        return await self.resume(plan.operation.operation_id)

    async def resume(self, operation_id: str, *, preview: bool = False) -> PluginTransitionOperation:
        """只恢复原操作的已记录输入；摘要或策略证明不一致时保留停用和启动阻断。"""
        operation = self._receipt(operation_id)
        if preview:
            self._staged(operation)
            return operation
        marker = plugin_transition_marker(self.deployment_file)
        marker_present = marker.exists() or marker.is_symlink()
        if operation.state == "completed" and not marker_present:
            return operation
        self._require_independent_deployment()
        plan = self._staged(operation)
        proof = {"schema": 1, "operation_id": operation_id,
                 "source_deployment_sha256": operation.source_deployment_sha256,
                 "target_deployment_sha256": operation.target_deployment_sha256}
        if marker_present:
            if _read_document(marker) != proof:
                raise ValueError("plugin_transition_marker_mismatch")
        else:
            atomic_private_json(marker, proof)
        deployment = _deployment(self.deployment_file)
        if deployment.digest not in {operation.source_deployment_sha256, operation.target_deployment_sha256}:
            raise PluginConfigurationConflict("插件部署声明与登记记录不一致")
        try:
            current = await self.policies.current(operation.plugin_id)
        except PluginConfigurationNotFound:
            current = None
        already_committed = (current is not None and current.revision == 1
            and current.modified_by == "plugin-transition:" + operation_id
            and _policy_digest(current.configuration) == operation.target_policy_sha256)
        if not already_committed:
            if deployment.digest != operation.source_deployment_sha256 or current is not None:
                raise PluginConfigurationConflict("插件策略与登记记录不一致")
            await self.policies.transition(operation.plugin_id, plan.target_policy,
                action=operation.action, expected_revision=0, operation_id=operation_id)
        operation = replace(operation, state="running", phase="policy_committed")
        self.operations.save(operation)
        deployment = _deployment(self.deployment_file)
        if deployment.digest == operation.source_deployment_sha256:
            atomic_plugin_deployment(self.deployment_file, plan.target.document)
        elif deployment.digest != operation.target_deployment_sha256:
            raise PluginConfigurationConflict("插件部署声明在切换前改变")
        operation = replace(operation, phase="deployment_switched")
        self.operations.save(operation)
        operation = replace(operation, state="completed", phase="completed")
        self.operations.save(operation)
        marker.unlink()
        _sync_directory(marker.parent)
        return operation
