"""读取实例插件部署声明及受控凭证，保存生命周期回执；不写入用户使用策略。"""

from __future__ import annotations

import os
import re
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, replace
from dataclasses import fields as dataclass_fields
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json, loads_strict_json
from agent_contracts.plugins.management import (
    PluginProbeOperation,
    PluginTransitionOperation,
    parse_plugin_operation_id,
)
from agent_contracts.plugins.models import PluginDeploymentBinding, PluginProbeSummary
from app.filesystem.private_files import read_private_bytes, read_private_configuration_bytes
from app.filesystem.windows_acl import protect_windows_private_file
from app.schemas.mcp_instances import McpTrialReceipt, McpUnchangedImport
from host_filesystem.file_identity import chmod_directory_nofollow
from host_filesystem.path_safety import has_redirect_path_component, normalize_absolute_path

if TYPE_CHECKING:
    from app.application.plugins.manager import PluginOperation

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}\Z")


class PluginConfigurationError(ValueError):
    """配置或私密文件违反受管边界，只暴露稳定代码。"""

    def __init__(self, code: str) -> None:
        """错误码不包含路径、配置正文或凭证内容。"""
        self.code = code
        super().__init__(code)


def read_private_json(path: Path) -> object:
    """按私密文件权限规则读取 JSON；root 使用已绑定路径的实际属主核验。"""
    owner = path.stat(follow_symlinks=False).st_uid if os.name == "posix" and os.geteuid() == 0 else None
    raw = read_private_bytes(path, purpose="插件受管文档", max_bytes=65536, expected_owner_uid=owner)
    return loads_strict_json(raw.decode("utf-8"))


def _validate_parent(path: Path) -> None:
    """原子写入前拒绝重定向组件；Linux 管理目录必须由当前账户或受管属主持有。"""
    if has_redirect_path_component(path) or not path.parent.is_dir():
        raise PluginConfigurationError("plugin_file_path_unsafe")
    metadata = path.parent.stat(follow_symlinks=False)
    if os.name == "posix" and (
        metadata.st_mode & 0o022 or os.geteuid() not in {0, metadata.st_uid}
    ):
        raise PluginConfigurationError("plugin_directory_permissions_invalid")


def atomic_private_json(path: Path, document: object) -> None:
    """以独立临时文件替换完整文档，持久化后才返回；保留已有受管属主。"""
    _atomic_private_json(path, document, maximum_bytes=65536)


def atomic_plugin_deployment(path: Path, document: object) -> None:
    """部署声明独立使用 512 KiB 写入预算；字段、条数和单条上限与读取一致。"""
    parse_plugin_deployments(document)
    _atomic_private_json(path, document, maximum_bytes=512 * 1024)


def _atomic_private_json(path: Path, document: object, *, maximum_bytes: int) -> None:
    _validate_parent(path)
    encoded = canonical_json_bytes(document)
    if len(encoded) > maximum_bytes:
        raise PluginConfigurationError("plugin_document_too_large")
    previous = path.stat(follow_symlinks=False) if path.exists() else None
    if previous is not None and (not stat.S_ISREG(previous.st_mode) or previous.st_nlink != 1):
        raise PluginConfigurationError("plugin_file_type_invalid")
    temporary = path.with_name("." + path.name + "." + uuid4().hex + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            if os.name == "nt":
                protect_windows_private_file(temporary)
            if os.name == "posix" and os.geteuid() == 0:
                owner = previous or path.parent.stat(follow_symlinks=False)
                os.fchown(stream.fileno(), owner.st_uid, owner.st_gid)
            if os.name == "posix":
                os.fchmod(stream.fileno(), 0o600 if previous is None else stat.S_IMODE(previous.st_mode) & 0o600)
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def exclusive_private_lock(path: Path) -> Iterator[None]:
    """持有内核进程锁；异常退出自动释放，不留下需要猜测清理的占位锁。"""
    _validate_parent(path)
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    created = True
    try:
        descriptor = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        created = False
        descriptor = os.open(path, flags)
    try:
        if created and os.name == "posix":
            os.fchmod(descriptor, 0o600)
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise PluginConfigurationError("plugin_lock_type_invalid")
        if os.name == "posix" and (metadata.st_mode & 0o077 or os.geteuid() not in {0, metadata.st_uid}):
            raise PluginConfigurationError("plugin_lock_permissions_invalid")
        try:
            if sys.platform == "win32":
                if metadata.st_size == 0:
                    os.write(descriptor, b"\x00")
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise PluginConfigurationError("plugin_configuration_busy") from None
        yield
    finally:
        os.close(descriptor)


class PluginDeploymentStore:
    """维护实例绑定的插件配置文件；管理请求不能替换该路径。"""

    def __init__(self, path: Path, *, max_bytes: int = 512 * 1024) -> None:
        """冻结显式绝对路径，不创建文件或读取秘密。"""
        if type(max_bytes) is not int or not 0 < max_bytes <= 1024 * 1024:
            raise PluginConfigurationError("plugin_deployment_budget_invalid")
        self.path = normalize_absolute_path(path, field_name="plugin_configuration")
        self._max_bytes = max_bytes

    def load(self) -> tuple[PluginDeploymentBinding, ...]:
        """严格读取 schema 2 部署声明，拒绝启用状态及未知字段。"""
        pending = plugin_transition_marker(self.path)
        if pending.exists() or pending.is_symlink():
            raise PluginConfigurationError("plugin_transition_pending")
        try:
            owner = self.path.stat(follow_symlinks=False).st_uid if os.name == "posix" and os.geteuid() == 0 else None
            document = loads_strict_json(read_private_configuration_bytes(
                self.path, purpose="插件部署声明", max_bytes=self._max_bytes, expected_owner_uid=owner,
            ).decode("utf-8"))
            return parse_plugin_deployments(document)
        except (OSError, ValueError):
            raise PluginConfigurationError("plugin_configuration_invalid") from None

    def get(self, plugin_id: str) -> PluginDeploymentBinding:
        """每次重新读取受管文件，防止管理操作拿过期配置进行提交。"""
        for configuration in self.load():
            if configuration.plugin_id == plugin_id:
                return configuration
        raise PluginConfigurationError("plugin_configuration_unknown")

    def resolve_credential(self, reference: str) -> str:
        """只读取固定 secrets 目录内一个无路径分隔的私密文件，禁止环境及绝对路径引用。"""
        candidate = self.credential_path(reference)
        owner = candidate.stat(follow_symlinks=False).st_uid if os.name == "posix" and os.geteuid() == 0 else None
        raw = read_private_bytes(candidate, purpose="插件凭证", max_bytes=8192, expected_owner_uid=owner)
        value = raw.decode("utf-8").rstrip("\r\n")
        if not value:
            raise PluginConfigurationError("plugin_credential_empty")
        return value

    def credential_path(self, reference: str) -> Path:
        """运行读取和诊断定位共用引用规则；定位本身不打开凭据文件。"""
        _validate_reference(reference)
        return self.path.parent / "secrets" / reference


def _validate_reference(value: object) -> None:
    """引用是普通文件名，不能借路径遍历或协议前缀扩大秘密读取范围。"""
    if not isinstance(value, str) or _REFERENCE.fullmatch(value) is None or value in {".", ".."}:
        raise PluginConfigurationError("plugin_credential_reference_invalid")


def plugin_transition_marker(path: Path) -> Path:
    """部署目录中的单一切换标记同时约束宿主声明与容器内只读视图。"""
    return path.with_name(path.name + ".transition")


def parse_plugin_deployments(document: object) -> tuple[PluginDeploymentBinding, ...]:
    """运行读取、离线暂存和原子切换使用同一部署文档合同。"""
    if (not isinstance(document, dict) or set(document) != {"schema", "plugins"}
            or type(document["schema"]) is not int or document["schema"] != 2):
        raise ValueError("plugin_deployment_document_invalid")
    records = document["plugins"]
    if not isinstance(records, list) or len(records) > 32:
        raise ValueError("plugin_deployment_records_invalid")
    configurations = []
    for record in records:
        if (not isinstance(record, dict) or set(record) != {
                "plugin_id", "implementation_ref", "configuration", "credential_refs"}
                or not isinstance(record["configuration"], dict) or not isinstance(record["credential_refs"], dict)
                or len(canonical_json_bytes(record)) > 65536):
            raise ValueError("plugin_deployment_record_invalid")
        configuration = PluginDeploymentBinding(
            record["plugin_id"], record["implementation_ref"],
            dumps_canonical_json(record["configuration"]), dumps_canonical_json(record["credential_refs"]),
        )
        for reference in record["credential_refs"].values():
            _validate_reference(reference)
        configurations.append(configuration)
    if len({item.plugin_id for item in configurations}) != len(configurations):
        raise ValueError("plugin_deployment_duplicate")
    return tuple(configurations)


class PluginOperationStore:
    """持久化非秘密操作回执；重启将未完成在线操作标为中断，维护切换保留阶段并显式恢复。"""

    def __init__(self, path: Path) -> None:
        """冻结由组合根指定的实例操作回执目录。"""
        self.path = normalize_absolute_path(path, field_name="plugin_operation_store")

    def save(
        self,
        operation: PluginOperation
        | PluginTransitionOperation
        | PluginProbeOperation
        | McpTrialReceipt
        | McpUnchangedImport,
    ) -> None:
        """同步落盘操作回执，供管理查询及后续阶段确认。"""
        online_path = _operation_path(self.path, operation.operation_id)
        transition_path = _transition_operation_path(self.path, operation.operation_id)
        path, other = ((transition_path, online_path) if isinstance(operation, PluginTransitionOperation)
                       else (online_path, transition_path))
        if other.exists() or other.is_symlink():
            raise PluginConfigurationError("plugin_operation_identity_conflict")
        if has_redirect_path_component(self.path):
            raise PluginConfigurationError("plugin_file_path_unsafe")
        try:
            self.path.mkdir(mode=0o700)
        except FileExistsError:
            pass
        else:
            if os.name == "posix":
                chmod_directory_nofollow(self.path, 0o700)
                if os.geteuid() == 0:
                    parent = self.path.parent.stat(follow_symlinks=False)
                    os.chown(self.path, parent.st_uid, parent.st_gid, follow_symlinks=False)
        if isinstance(operation, McpTrialReceipt | McpUnchangedImport):
            atomic_private_json(path, {"schema": 3, **operation.model_dump(mode="json")})
            return
        schema = 2 if isinstance(operation, PluginTransitionOperation | PluginProbeOperation) else 1
        atomic_private_json(path, {"schema": schema, **asdict(operation)})

    def load(
        self, operation_id: str
    ) -> (
        PluginOperation | PluginTransitionOperation | PluginProbeOperation | McpTrialReceipt | McpUnchangedImport | None
    ):
        """只查询一个明确操作 ID，不因缺失回执自动创建新操作。"""
        from app.application.plugins.manager import PluginOperation

        path = _operation_path(self.path, operation_id)
        transition_path = _transition_operation_path(self.path, operation_id)
        if path.exists() and transition_path.exists():
            raise PluginConfigurationError("plugin_operation_identity_conflict")
        if not path.exists() and not path.is_symlink():
            path = transition_path
        if not path.exists() and not path.is_symlink():
            return None
        document = read_private_json(path)
        if isinstance(document, dict) and document.get("schema") == 3 and document.get("operation_id") == operation_id:
            model = McpUnchangedImport if document.get("action") == "unchanged" else McpTrialReceipt
            return model.model_validate({key: value for key, value in document.items() if key != "schema"})
        if isinstance(document, dict) and type(document.get("schema")) is int and document["schema"] == 2:
            if document.get("action") == "probe":
                names = {field.name for field in dataclass_fields(PluginProbeOperation)}
                if set(document) != names | {"schema"} or document.get("operation_id") != operation_id:
                    raise PluginConfigurationError("plugin_operation_document_invalid")
                try:
                    summary = document["summary"]
                    if summary is not None:
                        if (not isinstance(summary, dict)
                                or set(summary) != {field.name for field in dataclass_fields(PluginProbeSummary)}
                                or not isinstance(summary["tool_names"], list)):
                            raise ValueError("plugin_probe_summary_invalid")
                        summary = PluginProbeSummary(**{**summary, "tool_names": tuple(summary["tool_names"])})
                    return PluginProbeOperation(**{**{key: document[key] for key in names}, "summary": summary})
                except (TypeError, ValueError):
                    raise PluginConfigurationError("plugin_operation_document_invalid") from None
            names = {field.name for field in dataclass_fields(PluginTransitionOperation)}
            if set(document) != names | {"schema"} or document.get("operation_id") != operation_id:
                raise PluginConfigurationError("plugin_operation_document_invalid")
            try:
                return PluginTransitionOperation(**{key: document[key] for key in names})
            except (TypeError, ValueError):
                raise PluginConfigurationError("plugin_operation_document_invalid") from None
        fields = {"operation_id", "plugin_id", "action", "desired_revision", "state", "phase", "error_code"}
        if (not isinstance(document, dict) or set(document) != fields | {"schema"}
                or type(document["schema"]) is not int or document["schema"] != 1):
            raise PluginConfigurationError("plugin_operation_document_invalid")
        if (any(not isinstance(document[key], str) or not document[key] for key in fields - {"error_code"})
                or document["error_code"] is not None and not isinstance(document["error_code"], str)
                or re.fullmatch(r"[0-9a-f]{64}", document["desired_revision"]) is None):
            raise PluginConfigurationError("plugin_operation_document_invalid")
        if document["operation_id"] != operation_id or document["state"] not in {
            "pending", "running", "completed", "failed", "interrupted",
        } or document["action"] not in {"enable", "disable", "refresh"}:
            raise PluginConfigurationError("plugin_operation_document_invalid")
        return PluginOperation(**{key: document[key] for key in fields})

    def completed_revisions(self, plugin_id: str) -> set[str]:
        """仅失败实例请求恢复时从既有成功回执确认可恢复修订。"""
        from app.application.plugins.manager import PluginOperation

        return {record.desired_revision for path in self.path.glob("*.json")
                if isinstance((record := self.load(path.stem)), PluginOperation)
                and record.plugin_id == plugin_id and record.state == "completed"}

    def recover_interrupted(self) -> None:
        """必须在本进程 manager.start 前执行，不触发任何插件资源动作。"""
        if not self.path.exists():
            return
        for path in self.path.glob("*.json"):
            operation = self.load(path.stem)
            if isinstance(operation, McpTrialReceipt):
                if operation.state == "running":
                    self.save(
                        operation.model_copy(update={"state": "unknown", "error_code": "plugin_call_outcome_unknown"})
                    )
                continue
            if isinstance(operation, PluginTransitionOperation | McpUnchangedImport):
                continue
            if operation is not None and operation.state in {"pending", "running"}:
                if isinstance(operation, PluginProbeOperation):
                    self.save(replace(operation, state="interrupted", phase="restart", error_code="plugin_interrupted",
                                      completed_at=datetime.now(UTC).isoformat()))
                else:
                    self.save(replace(operation, state="interrupted", phase="restart", error_code="plugin_interrupted"))


def _operation_path(root: Path, operation_id: str) -> Path:
    """把经过限定的操作 ID 映射到当前实例目录，拒绝路径注入。"""
    try:
        parse_plugin_operation_id(operation_id)
    except ValueError:
        raise PluginConfigurationError("plugin_operation_identity_invalid") from None
    return root / (operation_id + ".json")


def _transition_operation_path(root: Path, operation_id: str) -> Path:
    """登记回执与其暂存声明同目录发布；同一查询 API 不依赖跨文件首次提交。"""
    _operation_path(root, operation_id)
    return root / operation_id / "operation.json"
