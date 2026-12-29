"""插件管理机器输出及命令动作的无资源合同，宿主 CLI 不导入应用运行时。"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from agent_contracts.foundation.strict_json import canonical_json_bytes
from agent_contracts.plugins.models import PluginProbeSummary, validate_plugin_identity

PLUGIN_MANAGEMENT_SCHEMA: Literal["lyraflockPluginManagement/v3"] = "lyraflockPluginManagement/v3"
type PluginControlAction = Literal[
    "list", "status", "validate", "enable", "disable", "refresh", "operation", "configuration", "configure",
    "validate-draft", "probe",
]
type PluginControlRequestAction = PluginControlAction | Literal["catalog"]
PLUGIN_ACTIONS: tuple[PluginControlAction, ...] = (
    "list", "status", "validate", "enable", "disable", "refresh", "operation", "configuration", "configure",
    "validate-draft", "probe",
)
PLUGIN_CONTROL_ACTIONS: tuple[PluginControlRequestAction, ...] = (*PLUGIN_ACTIONS, "catalog")
PLUGIN_CONTROL_MUTATING_ACTIONS: tuple[PluginControlAction, ...] = (
    "enable", "disable", "refresh", "configure", "probe",
)
PLUGIN_CONTROL_RESPONSE_MAX_BYTES = 4 * 1024 * 1024
type PluginTransitionAction = Literal["register"]
PLUGIN_TRANSITION_ACTIONS: tuple[PluginTransitionAction, ...] = ("register",)
PLUGIN_TRANSITION_COMMANDS: tuple[str, ...] = (*PLUGIN_TRANSITION_ACTIONS, "resume")


@dataclass(frozen=True, slots=True)
class PluginProbeOperation:
    """可查询的元数据探测回执；发起人、配置摘要及验证范围不构成激活许可。"""

    operation_id: str
    plugin_id: str
    desired_revision: str
    policy_revision: int
    requested_by: str
    created_at: str
    action: Literal["probe"] = "probe"
    scope: Literal["protocol_metadata"] = "protocol_metadata"
    state: Literal["pending", "running", "completed", "failed", "interrupted"] = "pending"
    phase: str = "queued"
    error_code: str | None = None
    completed_at: str | None = None
    summary: PluginProbeSummary | None = None

    def __post_init__(self) -> None:
        """完整回执按字段闭集恢复，拒绝非有限修订和不完整的成功证明。"""
        parse_plugin_operation_id(self.operation_id)
        validate_plugin_identity(self.plugin_id)
        if (self.action != "probe" or self.scope != "protocol_metadata"
                or self.state not in {"pending", "running", "completed", "failed", "interrupted"}
                or self.phase not in {"queued", "metadata", "cleanup", "complete", "restart"}
                or type(self.policy_revision) is not int or not 1 <= self.policy_revision < 2**53
                or not isinstance(self.desired_revision, str)
                or re.fullmatch(r"[0-9a-f]{64}", self.desired_revision) is None
                or not isinstance(self.created_at, str)
                or not isinstance(self.requested_by, str) or not 0 < len(self.requested_by) <= 256
                or any(ord(character) < 32 for character in self.requested_by)
                or self.error_code is not None and (
                    not isinstance(self.error_code, str)
                    or re.fullmatch(r"[a-z][a-z0-9_]{0,127}", self.error_code) is None)):
            raise ValueError("plugin_probe_operation_invalid")
        for value in (self.created_at, self.completed_at):
            if value is not None and (not isinstance(value, str) or datetime.fromisoformat(value).utcoffset() is None):
                raise ValueError("plugin_probe_time_invalid")
        terminal = self.state in {"completed", "failed", "interrupted"}
        if (terminal != (self.completed_at is not None)
                or (self.state in {"failed", "interrupted"}) != (self.error_code is not None)
                or (self.state == "completed") != (self.phase == "complete")
                or (self.state == "interrupted") != (self.phase == "restart")
                or self.state == "pending" and self.phase != "queued"
                or self.state == "running" and self.phase not in {"metadata", "cleanup"}
                or self.summary is not None and type(self.summary) is not PluginProbeSummary
                or self.state == "completed" and (self.summary is None or self.completed_at is None)
                or self.state != "completed" and self.summary is not None):
            raise ValueError("plugin_probe_operation_result_invalid")


@dataclass(frozen=True, slots=True)
class PluginTransitionOperation:
    """维护窗口中的 MCP 登记回执；保存实例身份、部署与初始策略摘要。"""

    operation_id: str
    plugin_id: str
    action: PluginTransitionAction
    desired_revision: str
    instance_id: str
    storage_generation: str
    deployment_file: str
    source_deployment_sha256: str
    target_deployment_sha256: str
    target_policy_sha256: str
    state: Literal["pending", "running", "completed"] = "pending"
    phase: Literal["staged", "policy_committed", "deployment_switched", "completed"] = "staged"

    def __post_init__(self) -> None:
        """文件回执与恢复请求共用严格的动作、阶段、实例和摘要验证。"""
        parse_plugin_operation_id(self.operation_id)
        validate_plugin_identity(self.plugin_id)
        if self.action not in PLUGIN_TRANSITION_ACTIONS or (self.state, self.phase) not in {
                ("pending", "staged"), ("running", "policy_committed"),
                ("running", "deployment_switched"), ("completed", "completed")}:
            raise ValueError("plugin_transition_operation_invalid")
        for digest in (self.desired_revision, self.source_deployment_sha256,
                       self.target_deployment_sha256, self.target_policy_sha256):
            if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                raise ValueError("plugin_transition_digest_invalid")
        if any(not isinstance(value, str) or not value or len(value) > 4096
                for value in (self.instance_id, self.storage_generation, self.deployment_file)):
            raise ValueError("plugin_transition_identity_invalid")


class PluginControlError(RuntimeError):
    """本机控制协议失败，不回显管理配置或底层异常。"""

    def __init__(self, code: str) -> None:
        """保留供 CLI 渲染的稳定原因。"""
        self.code = code
        super().__init__(code)


def invalid_plugin_configuration(action: PluginControlRequestAction, operation_id: str | None) -> dict[str, object]:
    """未提交的配置输入错误仍携带原动作和操作身份。"""
    return {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": action, "operation_id": operation_id,
            "exit_code": 1, "error_code": "plugin_configuration_invalid"}


def plugin_management_failure(action: str, operation_id: str | None, code: str) -> dict[str, object]:
    """管理操作失败时返回原动作、可查询的操作身份和公开错误码。"""
    return {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": action, "operation_id": operation_id,
            "exit_code": 2, "error_code": code}


def plugin_management_result(
    action: PluginControlRequestAction, result: object, *, operation_id: str | None = None,
) -> dict[str, object]:
    """把服务结果投影为机器回执；失败或中断终态使用退出码 1。"""
    failed = isinstance(result, dict) and result.get("state") in {"failed", "interrupted"}
    return {"schema": PLUGIN_MANAGEMENT_SCHEMA, "action": action, "operation_id": operation_id,
            "exit_code": 1 if failed else 0, "result": result}


def encode_plugin_management_document(document: object) -> bytes:
    """实例客户端输出与目录发布预检共用完整机器文档编码。"""
    return _encode_plugin_document(document, error_code="plugin_management_result_too_large")


def encode_plugin_control_success(result: object) -> bytes:
    """控制端成功响应包含外层字段和结束换行，遵守传输字节上限。"""
    return _encode_plugin_document({"ok": True, "result": result}, error_code="plugin_control_result_too_large")


def _encode_plugin_document(document: object, *, error_code: str) -> bytes:
    """规范 JSON 和换行统一按 UTF-8 计量，各管理边界使用独立错误码。"""
    payload = canonical_json_bytes(document) + b"\n"
    if len(payload) > PLUGIN_CONTROL_RESPONSE_MAX_BYTES:
        raise PluginControlError(error_code)
    return payload


def plugin_status_by_id(value: object) -> dict[str, dict[str, object]]:
    """核验修订比对依赖的状态字段；重复身份或缺字段不能被解释为运行一致。"""
    if not isinstance(value, list):
        raise PluginControlError("plugin_status_response_invalid")
    result: dict[str, dict[str, object]] = {}
    for row in value:
        if (not isinstance(row, dict) or not isinstance(row.get("plugin_id"), str) or not row["plugin_id"]
                or not isinstance(row.get("state"), str)
                or not isinstance(row.get("desired_revision"), str) or not row["desired_revision"]
                or "active_revision" not in row or not isinstance(row["active_revision"], str | type(None))
                or type(row.get("management_pending")) is not bool or row["plugin_id"] in result):
            raise PluginControlError("plugin_status_response_invalid")
        result[row["plugin_id"]] = row
    return result


def parse_plugin_operation_id(value: object) -> str:
    """管理提交、协议和持久回执共用 ASCII 操作身份，拒绝空值及路径字符。"""
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is None:
        raise ValueError("plugin_operation_identity_invalid")
    return value


def parse_plugin_control_action(value: object) -> PluginControlAction:
    """只返回已登记的人工管理动作，不把未知命令或内部目录操作强制转换为合法动作。"""
    if not isinstance(value, str):
        raise ValueError("plugin_control_action_invalid")
    for action in PLUGIN_ACTIONS:
        if value == action:
            return action
    raise ValueError("plugin_control_action_invalid")


def parse_plugin_control_request_action(value: object) -> PluginControlRequestAction:
    """内部客户端只接受明确登记的管理或只读目录请求。"""
    if not isinstance(value, str):
        raise ValueError("plugin_control_request_action_invalid")
    for action in PLUGIN_CONTROL_ACTIONS:
        if value == action:
            return action
    raise ValueError("plugin_control_request_action_invalid")
