"""Operator 终端能力、交互端口与安全 Human Presenter。"""

from __future__ import annotations

import json
import re
import sys
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol, TextIO
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent_contracts.deployment.container import DEPLOYMENT_SERVICE_ROLES
from agent_contracts.deployment.instance_spec import CONFIGURATION_SCHEMA
from agent_contracts.deployment.postgres_roles import application_domains
from agent_contracts.deployment.storage.backup import (
    POSTGRES_BACKUP_PREVIEW_SCHEMA,
    POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA,
    POSTGRES_BACKUP_VERIFICATION_SCHEMA,
)
from agent_contracts.deployment.storage.generation import StoragePhase
from agent_contracts.observability.http import HTTP_LOG_LEVEL_VALUES
from agent_contracts.plugins.management import PLUGIN_MANAGEMENT_SCHEMA, PLUGIN_TRANSITION_ACTIONS
from agent_contracts.runtime.model_configuration import MODEL_CONFIGURATION_SCHEMA
from agent_contracts.runtime.network import NETWORK_SHOW_SCHEMA
from deploy.cli_contract import (
    RELEASE_SUMMARY_SCHEMA,
    CliDocumentResult,
    CliOutputKind,
    CliStreamColorMode,
    CliStreamResult,
    DeploymentCommandEffect,
    DeploymentCommandSpec,
    operator_text_with_command_name,
)
from deploy.control_plane.contracts import (
    DEPLOYMENT_EXPORT_RECEIPT_SCHEMA,
    DEPLOYMENT_EXPORT_SCHEMA,
    DIAGNOSTICS_SCHEMA,
    DOCTOR_SCHEMA,
    ENTRY_SCHEMA,
    HISTORY_SCHEMA,
    LOG_EVENT_SCHEMA,
    NODE_SERVICES_SCHEMA,
    PACKAGE_PLAN_SCHEMA,
    PLAN_SCHEMA,
    PREPARATION_SCHEMA,
    PROMOTION_READINESS_SCHEMA,
    QUICK_STATUS_SCHEMA,
    ROTATION_STATUS_SCHEMA,
    RUN_SCHEMA,
    STATUS_SCHEMA,
    STORAGE_SCHEMA_STATUS_SCHEMA,
    SUPPORT_BUNDLE_SCHEMA,
    WORKBENCH_LOG_EVENT_SCHEMA,
    CommandProgress,
    DeploymentRunStatus,
)
from deploy.evidence_contracts import (
    EVIDENCE_QUERY_SCHEMA,
    EVIDENCE_SUMMARY_SCHEMA,
    normalize_evidence_rfc3339_timestamp,
)
from deploy.json_contract import canonical_json_bytes
from deploy.network_presentation import present_network, present_network_locations

_RAW_LOG_CRITICAL_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:\btraceback\b|\bunhandled\s+(?:error|exception)\b|\bfatal\s+error\b)",
    re.IGNORECASE,
)
_ANSI_RESET: Final[str] = "\x1b[0m"
_HUMAN_LOG_UNCLASSIFIED_SEVERITY: Final[str] = "unclassified"
_HUMAN_LOG_SERVICE_NAMES: Final[Mapping[str, str]] = {
    "backend": "后端",
    "gateway": "网关",
}
_HUMAN_LOG_SEVERITY_LABELS: Final[Mapping[str, str]] = {
    "debug": "【调试】",
    "info": "【信息】",
    "warning": "【警告】",
    "error": "【错误】",
    "critical": "【严重】",
    _HUMAN_LOG_UNCLASSIFIED_SEVERITY: "【未分级】",
}
_HUMAN_LOG_SEVERITY_ANSI: Final[Mapping[str, str]] = {
    "warning": "\x1b[1;33m",
    "error": "\x1b[1;31m",
    "critical": "\x1b[1;97;41m",
}


_MAX_SCALAR_CHARACTERS: Final[int] = 512
_MAX_LIST_ITEMS: Final[int] = 20
_CONTROL_PATTERN: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
_DEPLOYMENT_RUN_STATUS_LABELS: Final[Mapping[str, str]] = {
    DeploymentRunStatus.RUNNING.value: "候选执行中",
    DeploymentRunStatus.FAILED.value: "候选失败",
    DeploymentRunStatus.FAILED_CANDIDATE_CLEANED.value: "候选失败且已清理",
    DeploymentRunStatus.CANCELLED_CANDIDATE_CLEANED.value: "候选已取消并清理",
    DeploymentRunStatus.CANDIDATE_CLEANUP_FAILED.value: "候选清理失败",
    DeploymentRunStatus.CANDIDATE_PASSED.value: "候选验收通过",
    DeploymentRunStatus.PROMOTING.value: "正在发布",
    DeploymentRunStatus.COMMITTED_NEEDS_ATTENTION.value: "已提交但需处置",
    DeploymentRunStatus.ROLLBACK_FAILED_AFTER_FAILED_PROMOTE.value: "安装失败后的清理未完成",
    DeploymentRunStatus.ROLLBACK_FAILED_AFTER_INTERRUPTED_PROMOTE.value: "安装中断后的清理未完成",
    DeploymentRunStatus.PROMOTED.value: "已发布",
}
_STORAGE_PHASE_LABELS: Final[Mapping[str, str]] = {
    StoragePhase.EMPTY.value: "尚未初始化",
    StoragePhase.PREPARING.value: "正在准备新代次",
    StoragePhase.PREPARED.value: "新代次已准备",
    StoragePhase.PUBLISHING.value: "正在核验并发布新代次",
    StoragePhase.ACTIVE.value: "活动代次",
}
_CANDIDATE_STATUS_LABELS: Final[Mapping[str, str]] = {
    "pending": "尚未执行",
    "previously_passed": "既有候选已通过",
    "passed": "候选已通过",
}
_PROMOTION_READINESS_STATUS_LABELS: Final[Mapping[str, str]] = {
    "pending": "尚未检查",
    "ready": "具备发布资格",
    "ready_for_explicit_promote": "等待明确发布确认",
    "recovery_required": "需要恢复未闭合发布",
    "promoted": "已经发布",
    "stale": "资格证据已失效",
}
_COLLECTION_STATUS_LABELS: Final[Mapping[str, str]] = {
    "complete": "完整",
    "partial": "部分可用",
    "unavailable": "不可用",
    "disabled": "已禁用",
    "not_applicable": "不适用",
}
_CERTIFICATE_LEVEL_LABELS: Final[Mapping[str, str]] = {
    "ok": "健康",
    "notice": "进入续期提示窗口",
    "warning": "临近到期",
    "critical": "即将到期",
    "failed": "校验失败",
}
_COMPONENT_LABELS: Final[Mapping[str, str]] = {
    "acl": "宿主来源 ACL",
    "backup": "备份目录",
    "backend": "后端服务",
    "builder": "项目构建器",
    "certificate": "TLS 证书",
    "disk": "磁盘水位",
    "gateway": "网关服务",
    "project-builder": "项目构建器",
    "registration": "活动发布登记",
    "installation_assets": "安装材料",
    "installation-assets": "安装材料",
    "shared_network": "正式共享网络",
    "shared-network": "正式共享网络",
    "storage": "应用存储",
    "systemd": "边缘 systemd 单元",
    "unmanaged-default-builder-cache": "默认构建器非受管缓存",
    "unmanaged-default-builder-cache-query": "默认构建器缓存查询",
}
_DOCTOR_COMPONENT_PREFIX_LABELS: Final[Mapping[str, str]] = {
    "container": "登记容器",
    "logging": "日志保留",
    "restart-count": "容器重启计数",
}
_OPERATIONAL_WARNING_SOURCE_LABELS: Final[Mapping[str, str]] = {
    "run_journal": "发布记录",
    "status_derived": "现场查询",
    "unclassified": "来源未分类",
}
_HUMAN_STATUS_LABELS: Final[Mapping[str, str]] = {
    "active": "活动",
    "failed": "异常",
    "healthy": "健康",
    "install": "首次安装",
    "not_checked": "未检查",
    "not_deployed": "未部署",
    "ok": "正常",
    "unknown": "未知",
    "unhealthy": "不健康",
    "warning": "需关注",
}


class HumanPresentationError(RuntimeError):
    """已完成的公开结果无法安全投影到 Human 终端。"""


class _CommandLine(str):
    """已校验的可复制命令，不再参与入口名文案替换。"""


class HumanInteractionError(RuntimeError):
    """命令在最终结果形成前违反已登记的交互合同。"""


class HumanPreviewError(HumanInteractionError):
    """确认或后续动作所需的预览无法按登记合同展示。"""


@dataclass(frozen=True)
class TerminalCapabilities:
    """分别记录三个标准通道的 TTY 能力。"""

    stdin_tty: bool
    stderr_tty: bool
    stdout_tty: bool


def _terminal_isatty(stream: object) -> bool:
    """安全查询单一标准流是否为 TTY。"""

    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return False
    try:
        return bool(isatty())
    except (OSError, ValueError):
        return False


def terminal_capabilities(
    *,
    stdin: object | None = None,
    stderr: object | None = None,
    stdout: object | None = None,
) -> TerminalCapabilities:
    """采集 stdin、stderr、stdout 的独立终端能力。

    参数:
        stdin（object | None）表示待查询输入流；为空时使用当前进程 stdin。
        stderr（object | None）表示待查询错误流；为空时使用当前进程 stderr。
        stdout（object | None）表示待查询结果流；为空时使用当前进程 stdout。

    返回:
        TerminalCapabilities: 三个通道分别采集、互不替代的 TTY 能力快照。
    """

    stdin = sys.stdin if stdin is None else stdin
    stderr = sys.stderr if stderr is None else stderr
    stdout = sys.stdout if stdout is None else stdout
    return TerminalCapabilities(
        stdin_tty=_terminal_isatty(stdin),
        stderr_tty=_terminal_isatty(stderr),
        stdout_tty=_terminal_isatty(stdout),
    )


def _safe_text(value: object, *, maximum: int = _MAX_SCALAR_CHARACTERS) -> str:
    """把公开标量清洗为无控制字符的有界单行文本。"""

    if value is None:
        text = "未知"
    elif isinstance(value, bool):
        text = "是" if value else "否"
    elif isinstance(value, str | int | float):
        text = str(value)
    else:
        text = "不可展示"
    cleaned = []
    for character in text:
        if _CONTROL_PATTERN.fullmatch(character) or unicodedata.category(character) in {"Zl", "Zp"}:
            cleaned.append(" ")
        elif unicodedata.category(character).startswith("C"):
            cleaned.append("�")
        else:
            cleaned.append(character)
    rendered = " ".join("".join(cleaned).split())
    if len(rendered) <= maximum:
        return rendered
    return rendered[: maximum - 1] + "…"


def _command_line(arguments: object) -> _CommandLine:
    """完整编码可复制的单行命令，拒绝无法安全显示的字符与超长内容。"""
    import shlex

    if not isinstance(arguments, list) or not arguments or not all(isinstance(value, str) for value in arguments):
        raise HumanPresentationError("命令显示缺少有效参数")
    command = shlex.join(arguments)
    if len(command) > 32768 or any(
        unicodedata.category(character) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for character in command
    ):
        raise HumanPresentationError("命令参数无法安全显示")
    return _CommandLine(command)


def _safe_list(value: object) -> str:
    """展示有界公开标量列表，不递归解释内部对象。"""

    if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray):
        return _safe_text(value)
    values = [_safe_text(item, maximum=96) for item in value[:_MAX_LIST_ITEMS]]
    if len(value) > _MAX_LIST_ITEMS:
        values.append("…")
    return "、".join(values) if values else "无"


def _human_status(value: object) -> str:
    """保留稳定机器值，同时提供中文运维语义。"""

    safe = _safe_text(value, maximum=96)
    label = _HUMAN_STATUS_LABELS.get(safe)
    return f"{label}（{safe}）" if label is not None else safe


def _labelled_status(value: object, labels: Mapping[str, str]) -> str:
    """按指定状态族提供中文含义，同时保留可检索的机器值。"""

    safe = _safe_text(value, maximum=96)
    label = labels.get(safe)
    return f"{label}（{safe}）" if label is not None else _human_status(value)


def _human_component(value: object) -> str:
    """把稳定组件身份投影为中文职责，并保留原机器身份。"""

    safe = _safe_text(value, maximum=96)
    label = _COMPONENT_LABELS.get(safe)
    if label is None and "." in safe:
        prefix, role = safe.split(".", 1)
        prefix_label = _DOCTOR_COMPONENT_PREFIX_LABELS.get(prefix)
        role_label = _COMPONENT_LABELS.get(role)
        if prefix_label is not None and role_label is not None:
            label = f"{role_label}{prefix_label}"
    return f"{label}（{safe}）" if label is not None else safe


def _field(document: Mapping[str, object], key: str, label: str) -> str:
    """渲染一个白名单顶层公开字段。"""

    return f"{label}：{_safe_text(document.get(key))}"


def _optional_field(document: Mapping[str, object], key: str, label: str) -> str:
    """渲染一个白名单可空字段，并把合同空值明确显示为“无”。"""

    value = document.get(key)
    return f"{label}：{'无' if value is None else _safe_text(value)}"


def _mapping_field(
    document: Mapping[str, object],
    key: str,
    nested_key: str,
    label: str,
) -> str:
    """渲染一个白名单二级公开标量字段。"""

    nested = document.get(key)
    value = nested.get(nested_key) if isinstance(nested, Mapping) else None
    return f"{label}：{_safe_text(value)}"


def _schema_versions(value: object) -> str:
    """展示已登记结构或发布声明中的版本，不增加缺席域或隐藏运维域。"""

    if not isinstance(value, Mapping):
        return _safe_text(value)
    entries = []
    for domain in application_domains("workbench"):
        if domain in value:
            entry = value[domain]
            version = entry.get("schema_version") if isinstance(entry, Mapping) else entry
            entries.append(f"{domain}={_safe_text(version, maximum=96)}")
    return "、".join(entries)


def _issues(document: Mapping[str, object]) -> list[str]:
    """只投影稳定问题 code/key/reason/remediation，不输出未知字段。"""

    raw = document.get("issues")
    if not isinstance(raw, Sequence) or isinstance(raw, str | bytes | bytearray):
        return ["问题：无"]
    lines: list[str] = []
    for item in raw[:_MAX_LIST_ITEMS]:
        if not isinstance(item, Mapping):
            continue
        code = _safe_text(item.get("code"), maximum=96)
        key = _safe_text(item.get("key", item.get("component")), maximum=96)
        reason = item.get("reason")
        line = f"- [{code}] {key}"
        if reason is not None:
            line += f"：{_safe_text(reason)}"
        lines.append(line)
        remediation = item.get("remediation")
        if remediation is not None:
            lines.append(f"  处理：{_safe_text(remediation)}")
    if len(raw) > _MAX_LIST_ITEMS:
        lines.append("- …")
    return lines or ["问题：无"]


def _present_entry(document: Mapping[str, object]) -> list[str]:
    """展示安全登记字段，不把未证明的占用者描述成受管实例。"""

    return [
        "命令入口",
        *(
            f"{label}：{_safe_text(document.get(key))}"
            for key, label in (
                ("configured_command_name", "配置名称"),
                ("command_name", "查询名称"),
                ("instance_id", "目标实例"),
                ("ownership", "归属状态"),
                ("owner_instance_id", "占用实例"),
                ("active_release_id", "活动 release"),
            )
        ),
    ]


def _present_entry_context(_document: Mapping[str, object], context: Mapping[str, object]) -> list[str]:
    """只在 Human 终端展示宿主定位路径。"""

    return [
        f"{label}：{_safe_text(context.get(key))}"
        for key, label in (
            ("host_entry", "宿主入口"),
            ("instance_entry", "实例入口"),
            ("deployment_root", "部署根"),
        )
    ]


def _present_diagnostics(document: Mapping[str, object]) -> list[str]:
    return ["错误", *_issues(document)]


def _present_diagnostic_locations(
    _document: Mapping[str, object],
    context: Mapping[str, object],
) -> list[str]:
    """展示与失败直接相关的本机路径或完整容器身份，不改变机器诊断字段。"""

    locations = context.get("locations")
    if not isinstance(locations, Sequence) or isinstance(locations, str | bytes | bytearray):
        raise HumanPresentationError("诊断定位事实不是序列")
    rendered = tuple(_safe_text(location) for location in locations[:_MAX_LIST_ITEMS])
    if not rendered:
        raise HumanPresentationError("诊断定位事实为空")
    lines = ["相关位置", *(f"- {location}" for location in rendered)]
    if len(locations) > _MAX_LIST_ITEMS:
        lines.append("- …")
    return lines


def _present_plan(document: Mapping[str, object]) -> list[str]:
    return [
        "部署计划",
        _field(document, "plan_id", "计划"),
        _mapping_field(document, "release", "release_id", "发布"),
        f"类型：{_human_status(document.get('deployment_kind'))}",
        _mapping_field(document, "observation", "duration_seconds", "运行观察秒数"),
    ]


def _present_run(document: Mapping[str, object]) -> list[str]:
    return [
        "部署执行",
        _field(document, "plan_id", "计划"),
        f"状态：{_labelled_status(document.get('status'), _DEPLOYMENT_RUN_STATUS_LABELS)}",
        _field(document, "updated_at", "更新时间"),
        f"完成阶段：{_safe_list(document.get('promotion_completed_phases'))}",
    ]


def _present_release_summary(document: Mapping[str, object]) -> list[str]:
    candidate = document.get("candidate")
    readiness = document.get("promotion_readiness")
    return [
        "部署预览",
        _field(document, "plan_id", "计划"),
        _field(document, "release_id", "发布"),
        f"类型：{_human_status(document.get('deployment_kind'))}",
        "候选状态："
        + _labelled_status(
            candidate.get("status") if isinstance(candidate, Mapping) else None,
            _CANDIDATE_STATUS_LABELS,
        ),
        "发布资格："
        + _labelled_status(
            readiness.get("status") if isinstance(readiness, Mapping) else None,
            _PROMOTION_READINESS_STATUS_LABELS,
        ),
    ]


def _present_readiness(document: Mapping[str, object]) -> list[str]:
    return [
        "发布资格",
        _field(document, "plan_id", "计划"),
        f"状态：{_labelled_status(document.get('status'), _PROMOTION_READINESS_STATUS_LABELS)}",
        f"告警代码：{_safe_list(document.get('warning_codes'))}",
    ]


def _present_status(document: Mapping[str, object]) -> list[str]:
    issues = document.get("issues")
    warning_codes = document.get("operational_warning_codes")
    registration = document.get("registration")
    storage = document.get("storage")
    return [
        "当前状态",
        _mapping_field(document, "active_release", "release_id", "活动发布"),
        f"部署状态：{_labelled_status(document.get('deployment_status'), _DEPLOYMENT_RUN_STATUS_LABELS)}",
        f"部署类型：{_human_status(document.get('deployment_kind'))}",
        _field(document, "deployment_self_verified", "部署自检"),
        (
            "登记 Run："
            + _labelled_status(
                registration.get("run_status") if isinstance(registration, Mapping) else None,
                _DEPLOYMENT_RUN_STATUS_LABELS,
            )
        ),
        _mapping_field(document, "registration", "compliant", "登记闭合"),
        (
            "存储阶段："
            + _labelled_status(
                storage.get("phase") if isinstance(storage, Mapping) else None,
                _STORAGE_PHASE_LABELS,
            )
        ),
        "活动发布运维告警：" + str(len(warning_codes) if isinstance(warning_codes, list) else "未知"),
        f"当前运行态检查项：{len(issues) if isinstance(issues, list) else '未知'}",
    ]


def _present_quick_status(document: Mapping[str, object]) -> list[str]:
    """只展示快速合同登记字段，不枚举未知组件、字段或任意映射内容。"""

    checks = document.get("checks")
    checks = checks if isinstance(checks, Mapping) else {}
    lines = ["快速状态（活动登记、容器、systemd、存储绑定）", _field(document, "collection_status", "采集状态")]
    active = document.get("active_release")
    lines.append(_field(active if isinstance(active, Mapping) else {}, "release_id", "活动发布"))
    for component, fields_to_show in (
        ("registration", (("compliant", "登记闭合"), ("run_status", "登记状态"))),
        ("services", ()),
        ("systemd", (("compliant", "单元符合预期"),)),
        ("storage", (("phase", "阶段"), ("active", "活动绑定"), ("revision", "修订"))),
    ):
        value = checks.get(component)
        fields = value if isinstance(value, Mapping) else {}
        lines.append(
            f"- {_human_component(component)}："
            + _safe_text(fields.get("collection_status", "已采集" if fields else None))
        )
        for field_name, label in fields_to_show:
            lines.append("  " + _field(fields, field_name, label))
        if component == "services":
            for role in DEPLOYMENT_SERVICE_ROLES:
                state = fields.get(role)
                state = state if isinstance(state, Mapping) else {}
                lines.append(
                    f"  {_human_component(role)}：运行={_safe_text(state.get('running'))}；"
                    f"健康={_safe_text(state.get('health'))}"
                )
                if state.get("code") is not None:
                    lines.append("    " + _field(state, "code", "原因"))
        if fields.get("code") is not None:
            lines.append("  " + _field(fields, "code", "原因"))
    lines.append("未采集：" + _safe_list(document.get("not_collected")))
    return lines


def _present_doctor_checks(
    document: Mapping[str, object],
    remediations: Mapping[tuple[str, str], str],
) -> list[str]:
    """直接渲染 doctor 的事实与等级，并按原检查身份附加处置建议。"""

    checks = document.get("checks")
    lines = [
        "诊断",
        f"状态：{_human_status(document.get('status'))}",
        _field(document, "exit_code", "退出码"),
    ]
    if isinstance(checks, Sequence) and not isinstance(checks, str | bytes | bytearray):
        for check in checks[:_MAX_LIST_ITEMS]:
            if isinstance(check, Mapping):
                name = check.get("name")
                code = check.get("code")
                remediation = (
                    remediations.get((name, code)) if isinstance(name, str) and isinstance(code, str) else None
                )
                lines.append(
                    f"- [{_human_status(check.get('severity'))}] "
                    f"{_human_component(name)}："
                    f"{_safe_text(check.get('summary'))}"
                    f"（{_safe_text(code, maximum=96)}）"
                )
                if remediation is not None:
                    lines.append(f"  处理：{_safe_text(remediation)}")
    return lines


def _present_doctor(document: Mapping[str, object]) -> list[str]:
    """渲染不携带 Human sidecar 的 canonical doctor 文档。"""

    return _present_doctor_checks(document, {})


def _present_history(document: Mapping[str, object]) -> list[str]:
    items = document.get("deployments")
    lines = ["发布历史"]
    if isinstance(items, Sequence) and not isinstance(items, str | bytes | bytearray):
        for item in items:
            if isinstance(item, Mapping):
                lines.append(
                    f"- {_safe_text(item.get('release_id'), maximum=96)} | "
                    f"{_labelled_status(item.get('status'), _DEPLOYMENT_RUN_STATUS_LABELS)} | "
                    f"{_safe_text(item.get('updated_at'), maximum=64)}"
                )
                lines.append(
                    f"  计划：{_safe_text(item.get('plan_id'), maximum=96)} | "
                    f"当前活动：{_safe_text(item.get('active'))}"
                )
    return lines if len(lines) > 1 else [*lines, "无登记记录"]


def _present_resolved_locations(
    _document: Mapping[str, object],
    context: Mapping[str, object],
) -> list[str]:
    """展示 handler 已从冻结 Profile 解析的本机真实路径。"""

    lines = [f"已用 Profile：{_safe_text(context.get('profile_path'))}"]
    plan_paths = context.get("plan_paths")
    if isinstance(plan_paths, Sequence) and not isinstance(plan_paths, str | bytes | bytearray):
        for item in plan_paths[:_MAX_LIST_ITEMS]:
            if isinstance(item, Mapping):
                lines.append(
                    f"计划文件：{_safe_text(item.get('path'))} " f"（{_safe_text(item.get('plan_id'), maximum=96)}）"
                )
                if item.get("run_path") is not None:
                    lines.append(f"Run journal：{_safe_text(item.get('run_path'))}")
    return lines


def _present_support_location(
    _document: Mapping[str, object],
    context: Mapping[str, object],
) -> list[str]:
    """展示 handler 已验证并成功创建的支持包真实路径。"""

    return [f"支持包路径：{_safe_text(context.get('output_path'))}"]


def _append_human_advisories(
    lines: list[str],
    *,
    label: str,
    value: object,
    include_component: bool,
) -> int:
    """向既有 Human 文本追加一组有界、已清洗的 advisory。"""

    if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray) or not value:
        return 0
    items = tuple(item for item in value if isinstance(item, Mapping))
    if not items:
        return 0
    lines.append(label)
    for item in items[:_MAX_LIST_ITEMS]:
        component = item.get("component")
        identity = _safe_text(item.get("code"), maximum=96)
        if include_component and isinstance(component, str):
            identity = f"{_human_component(component)} / {identity}"
        source = item.get("source")
        if isinstance(source, str):
            identity = f"{_labelled_status(source, _OPERATIONAL_WARNING_SOURCE_LABELS)} / {identity}"
        lines.append(f"- [{_human_status(item.get('severity'))}] {identity}：{_safe_text(item.get('summary'))}")
        remediation = item.get("remediation")
        if remediation is not None:
            lines.append(f"  处理：{_safe_text(remediation)}")
    if len(items) > _MAX_LIST_ITEMS:
        lines.append("- …")
    return min(len(items), _MAX_LIST_ITEMS)


def _present_status_context(
    document: Mapping[str, object],
    context: Mapping[str, object],
) -> list[str]:
    """展示 handler 已按组件、原因码及来源绑定的运行态与活动发布告警说明。"""

    lines = _present_resolved_locations(document, context)
    issues = document.get("issues")
    issue_advisories = context.get("issue_advisories")
    warning_codes = document.get("operational_warning_codes")
    warning_advisories = context.get("warning_advisories")

    rendered_issues = _append_human_advisories(
        lines,
        label="运行态检查说明：",
        value=issue_advisories,
        include_component=True,
    )
    if (
        isinstance(issues, Sequence)
        and not isinstance(issues, str | bytes | bytearray)
        and issues
        and rendered_issues == 0
    ):
        lines.append("运行态检查说明暂不可用；运行 lyfk doctor 查看完整分级。")
    rendered_warnings = _append_human_advisories(
        lines,
        label="活动发布运维告警说明：",
        value=warning_advisories,
        include_component=False,
    )
    if (
        isinstance(warning_codes, Sequence)
        and not isinstance(warning_codes, str | bytes | bytearray)
        and warning_codes
        and rendered_warnings == 0
    ):
        lines.append("活动发布运维告警说明暂不可用；使用 lyfk history 核对发布记录并重新运行 status。")
    return lines


def _present_doctor_context(
    document: Mapping[str, object],
    context: Mapping[str, object],
) -> list[str]:
    """展示同次 doctor 的诊断及已绑定检查身份的处置建议与路径。"""

    remediations: dict[tuple[str, str], str] = {}
    supplements: list[Mapping[str, object]] = []
    advisories = context.get("issue_advisories")
    if isinstance(advisories, Sequence) and not isinstance(advisories, str | bytes | bytearray):
        for advisory in advisories:
            if not isinstance(advisory, Mapping):
                continue
            check_name = advisory.get("check_name")
            check_code = advisory.get("check_code")
            if isinstance(check_name, str) and isinstance(check_code, str):
                remediation = advisory.get("remediation")
                if isinstance(remediation, str):
                    remediations.setdefault((check_name, check_code), remediation)
            else:
                supplements.append(advisory)
    lines = [
        *_present_doctor_checks(document, remediations),
    ]
    _append_human_advisories(
        lines,
        label="现场证据补充（不等同于上述机器检查码）：",
        value=supplements,
        include_component=True,
    )
    lines.extend(_present_resolved_locations(document, context))
    return lines


def _present_evidence(document: Mapping[str, object]) -> list[str]:
    query = document.get("query")
    completeness = document.get("completeness")
    lines = [
        "证据",
        _field(document, "collection_id", "采集"),
        _field(document, "generated_at", "生成时间"),
        _mapping_field(document, "release", "release_id", "活动发布"),
        "完整性："
        + _labelled_status(
            completeness.get("collection_status") if isinstance(completeness, Mapping) else None,
            _COLLECTION_STATUS_LABELS,
        ),
        f"缺口原因：{_safe_list(completeness.get('reasons') if isinstance(completeness, Mapping) else None)}",
    ]
    if isinstance(query, Mapping):
        if query.get("trace_id") is not None:
            lines.append(f"Trace：{_safe_text(query.get('trace_id'))}")
        lines.extend(
            (
                f"窗口起点：{_safe_text(query.get('since'))}",
                f"窗口终点：{_safe_text(query.get('until'))}",
            )
        )
    sources = document.get("sources")
    if isinstance(sources, Mapping):
        for name, source in sources.items():
            if isinstance(source, Mapping):
                lines.append(f"{_safe_text(name)} · {_labelled_status(source.get('status'), _COLLECTION_STATUS_LABELS)}"
                             f" · 扫描 {_safe_text(source.get('scanned'))} · 命中 {_safe_text(source.get('matched'))}"
                             + (f" · {_safe_text(source['code'])}" if source.get("code") else ""))
    aggregates = document.get("aggregates")
    if isinstance(aggregates, Mapping):
        for source, aggregate in aggregates.items():
            if not isinstance(aggregate, Mapping):
                continue
            queue = aggregate.get("current_task_queue")
            if isinstance(queue, Mapping):
                lines.append(
                    f"当前业务任务排队 {_safe_text(queue.get('queued'))} · 执行中 {_safe_text(queue.get('running'))}"
                )
            metrics = aggregate.get("metrics")
            series = metrics.get("series", {}) if isinstance(metrics, Mapping) else {}
            for name, measured in series.items():
                outcomes = measured["outcomes"]
                lines.append(f"{source} · {name} · 已观察 {measured['observations']} 次 · " +
                             "、".join(f"{result}={count}" for result, count in outcomes.items()))
    events = document.get("events")
    if isinstance(events, list):
        lines.append(f"匹配明细 {len(events)} 条")
        for event in events:
            if not isinstance(event, Mapping):
                continue
            details = event.get("details")
            parts = [event.get("occurred_at"), event.get("source"), event.get("kind")]
            if isinstance(details, Mapping):
                context = details.get("context")
                for key in (
                    "level",
                    "status",
                    "http_status",
                    "error_code",
                    "end_reason",
                    "failure_reason",
                    "result_code",
                ):
                    value = details.get(key)
                    if value is None and isinstance(context, Mapping):
                        value = context.get(key)
                    if isinstance(value, str | int):
                        parts.append(f"{key}={_safe_text(value)}")
            lines.append(" · ".join(_safe_text(part) for part in parts))
    return lines


def _present_support(document: Mapping[str, object]) -> list[str]:
    return [
        "支持包",
        _field(document, "created", "已创建"),
        f"采集状态：{_labelled_status(document.get('collection_status'), _COLLECTION_STATUS_LABELS)}",
        _field(document, "mode", "文件权限"),
        _field(document, "sha256", "SHA-256"),
        _field(document, "size_bytes", "大小（字节）"),
    ]


def _present_backup_preview(document: Mapping[str, object]) -> list[str]:
    return [
        "备份目录",
        _field(document, "catalog_digest", "Catalog 摘要"),
        _field(document, "total_count", "备份总数"),
        _field(document, "anomaly_count", "异常组数"),
        f"保留：{_safe_list(document.get('retain_refs'))}",
        f"删除：{_safe_list(document.get('delete_refs'))}",
    ]


def _present_backup_verification(document: Mapping[str, object]) -> list[str]:
    return [
        "备份验证",
        _field(document, "backup_set_ref", "备份组"),
        _field(document, "created_at_us", "创建时间（UTC微秒）"),
        _field(document, "verified", "验证通过"),
        _field(document, "manifest_sha256", "文件清单SHA-256"),
        _field(document, "plaintext_bytes", "完整归档字节数"),
    ]


def _present_backup_prune(document: Mapping[str, object]) -> list[str]:
    return [
        "备份清理",
        _field(document, "catalog_digest", "Catalog 摘要"),
        _field(document, "deleted_count", "删除数量"),
        f"已删除：{_safe_list(document.get('deleted_refs'))}",
    ]


def _present_storage_schema_status(document: Mapping[str, object]) -> list[str]:
    return [
        "数据库结构状态",
        f"登记域版本：{_schema_versions(document.get('current'))}",
        f"发布声明版本：{_schema_versions(document.get('release_versions'))}",
        _field(document, "release_versions_match", "发布声明版本相符"),
        f"现场目录核验：{_human_status(document.get('catalog_verification'))}",
        _optional_field(document, "failure_code", "失败码"),
    ]


def _present_rotation(document: Mapping[str, object]) -> list[str]:
    certificate = document.get("certificate")
    credentials = document.get("credentials")
    lines = [
        "安全材料轮换",
        "证书等级："
        + _labelled_status(
            certificate.get("level") if isinstance(certificate, Mapping) else None,
            _CERTIFICATE_LEVEL_LABELS,
        ),
        f"证书有效：{_safe_text(certificate.get('valid') if isinstance(certificate, Mapping) else None)}",
        f"剩余天数：{_safe_text(certificate.get('days_remaining') if isinstance(certificate, Mapping) else None)}",
        "公共身份有效："
        + _safe_text(certificate.get("public_identity_valid") if isinstance(certificate, Mapping) else None),
        f"身份匹配：{_safe_text(certificate.get('identity_matches') if isinstance(certificate, Mapping) else None)}",
    ]
    if isinstance(credentials, Sequence) and not isinstance(credentials, str | bytes | bytearray):
        lines.append(f"凭据数量：{len(credentials)}")
        for item in credentials[:_MAX_LIST_ITEMS]:
            if isinstance(item, Mapping):
                lines.append(
                    f"- {_safe_text(item.get('role'), maximum=96)} / "
                    f"{_safe_text(item.get('name'), maximum=96)}："
                    f"合规={_safe_text(item.get('compliant'), maximum=16)}"
                )
        if len(credentials) > _MAX_LIST_ITEMS:
            lines.append("- …")
    return lines


def _tool_rows(value: object) -> tuple[Mapping[str, object], ...]:
    """收窄机器合同中的列表字段，避免损坏数据进入人工输出迭代。"""
    return tuple(item for item in value if isinstance(item, Mapping)) if isinstance(value, list | tuple) else ()


def _present_tools(document: Mapping[str, object]) -> list[str]:
    """只展示管理合同的脱敏字段；状态样本保留更新时间和未评估授权。"""
    from agent_contracts.runtime.tool_management import (
        TOOL_CATALOG_SCHEMA,
        TOOL_DESCRIPTION_SCHEMA,
        TOOL_DIFF_SCHEMA,
        TOOL_STATUS_SCHEMA,
    )

    schema = document.get("schema")
    if schema == TOOL_CATALOG_SCHEMA:
        lines = ["模型工具支持目录", _field(document, "definition_hash", "定义摘要")]
        for tool in _tool_rows(document.get("tools")):
            if isinstance(tool, Mapping):
                lines.append(
                    f"- {_safe_text(tool.get('tool_ref'))} / {_safe_text(tool.get('category'))} / "
                    f"操作 {len(_tool_rows(tool.get('operations')))} / {_safe_text(tool.get('owner'))} / "
                    f"契约 v{_safe_text(tool.get('contract_version'))}"
                )
        return lines
    if schema == TOOL_DESCRIPTION_SCHEMA:
        return [
            "工具定义与契约",
            _field(document, "definition_hash", "定义摘要"),
            json.dumps(document.get("tool"), ensure_ascii=False, indent=2),
            "结果 Schema：",
            json.dumps(document.get("result_schema"), ensure_ascii=False, indent=2),
        ]
    if schema == TOOL_STATUS_SCHEMA:
        lines = ["工具实例状态", _field(document, "status", "可验证性"), _field(document, "reason", "原因")]
        snapshot = document.get("snapshot")
        if isinstance(snapshot, Mapping):
            lines.extend(
                [
                    _field(snapshot, "sampled_at", "快照更新时间（非健康检查时间）"),
                    _field(snapshot, "state", "实例状态"),
                    _field(snapshot, "definition_hash", "装配摘要"),
                    "授权和模型可见性：未评估",
                ]
            )
            for entry in _tool_rows(snapshot.get("tools")):
                if isinstance(entry, Mapping):
                    lines.append(
                        f"- {_safe_text(entry.get('tool_ref'))}：启用={_safe_text(entry.get('enabled'))} "
                        f"绑定={_safe_text(entry.get('bound'))} "
                        f"资源={_safe_text(entry.get('resources'))}"
                    )
        return lines
    if schema == TOOL_DIFF_SCHEMA:
        return [
            "工具目录差异",
            _field(document, "from_hash", "原摘要"),
            _field(document, "to_hash", "目标摘要"),
            *[
                f"- {_safe_text(change.get('tool_ref'))}：{_safe_text(change.get('kind'))}"
                for change in _tool_rows(document.get("changes"))
            ],
        ]
    return [
        "工具目录验证",
        _field(document, "valid", "通过"),
        _field(document, "binding_scope", "验证范围"),
        _field(document, "tool_count", "模型工具数"),
        _field(document, "operation_count", "操作数"),
        _field(document, "authorization_ref_count", "授权引用数"),
        "用户授权：未评估",
        *[
            f"- {_safe_text(issue.get('reference'))}：{_safe_text(issue.get('code'))}"
            for issue in _tool_rows(document.get("issues"))
        ],
    ]


type Presenter = Callable[[Mapping[str, object]], list[str]]


def _present_model_configuration(document: Mapping[str, object]) -> list[str]:
    """展示实际生成参数和修订；静态端点与凭据不在管理回执中。"""
    lines = ["实例模型配置", _field(document, "action", "操作")]
    if document.get("error_code"):
        return [*lines, _field(document, "error_code", "失败原因"), "请读取当前修订核对；结果未知时不要盲目重提。"]
    result = document.get("result")
    if isinstance(result, Mapping) and "models" in result:
        lines.append(_field(result, "active_model_ref", "新任务默认模型"))
        lines.extend(f"- {_safe_text(model.get('name'))}  {_safe_text(model.get('model_ref'))}"
                     for model in _tool_rows(result.get("models")))
        return lines
    revisions = result if isinstance(result, list) else [result]
    for revision in revisions:
        if not isinstance(revision, Mapping):
            continue
        lines.append(_field(revision, "revision", "修订"))
        configuration = revision.get("configuration")
        if isinstance(configuration, Mapping):
            lines.append(_field(configuration, "default_mode", "默认档位"))
            for profile in _tool_rows(configuration.get("profiles")):
                generation = profile.get("generation")
                if isinstance(generation, Mapping):
                    lines.append(f"- {_safe_text(generation.get('mode'))}，启用={_safe_text(profile.get('enabled'))}")
                    lines.extend(f"  {_safe_text(key)}={_safe_text(value)}" for key, value in generation.items()
                                 if key != "mode")
    return lines


def _present_plugins(document: Mapping[str, object]) -> list[str]:
    """只展示插件身份、状态与操作回执，不展示配置端点和秘密引用。"""
    lines = ["实例插件管理", _field(document, "action", "操作")]
    if document.get("error_code") is not None:
        lines.append(_field(document, "error_code", "失败原因"))
    result = document.get("result")
    if isinstance(result, Mapping):
        for key, label in (("operation_id", "操作 ID"), ("plugin_id", "插件"), ("revision", "配置修订"),
                           ("state", "状态"), ("phase", "阶段"), ("error_code", "原因"),
                           ("source_deployment_sha256", "登记前部署摘要"),
                           ("target_deployment_sha256", "目标部署摘要")):
            if result.get(key) is not None:
                lines.append(_field(result, key, label))
        application_status = result.get("application_status")
        if application_status == "submitted":
            lines.append("应用受理：已提交；实际生效请查看插件状态。")
        elif application_status == "unavailable":
            lines.append("配置已保存，资源暂未受理；请核对插件状态后重新应用，无需重复保存。")
        elif application_status == "not_requested":
            lines.append("应用受理：本次未请求；此回执不判断生效状态。")
        if document.get("preview") is True:
            lines.append("预览不写入状态。")
            if "target_policy" in result:
                lines.append("机器入口的 JSON 输出包含完整的部署与策略差异。")
    else:
        for item in _tool_rows(result):
            fields = []
            if "state" in item:
                fields.append(f"状态={_safe_text(item['state'])}")
            if "enabled" in item:
                fields.append(f"期望启用={_safe_text(item['enabled'])}")
            if item.get("refresh_required") is True:
                fields.append("需要刷新=是")
            if item.get("catalog_notifications") in {"unavailable", "lost"}:
                fields.append(f"目录通知={_safe_text(item['catalog_notifications'])}")
            lines.append(f"- {_safe_text(item.get('plugin_id'))}" + ("：" + " ".join(fields) if fields else ""))
            if item.get("error_code") is not None:
                lines.append(f"  原因：{_safe_text(item.get('error_code'))}")
    if document.get("action") == "configure":
        if document.get("error_code") == "plugin_control_outcome_unknown":
            lines.append("配置保存结果未知；先核对当前配置及修订，不直接重发。")
        elif document.get("error_code") is not None:
            lines.append("请读取当前配置及修订，核对上述原因后再决定是否修改。")
        if document.get("operation_id") is not None:
            lines.append("操作 ID 只关联可能发生的资源转换；未查到回执不能证明配置未保存。")
    return lines


def _present_plugin_context(document: Mapping[str, object], context: Mapping[str, object]) -> list[str]:
    """按同次请求绑定的入口和目标展示查询命令，保留路径中的空格与引号。"""

    lines: list[str] = []
    if document.get("action") == "configure":
        configuration = context.get("configuration_query_argv")
        complete = context.get("configuration_document_query_argv")
        if not isinstance(configuration, list) or not isinstance(complete, list):
            raise HumanPresentationError("插件配置查询入口缺少已绑定参数")
        lines.extend(("核对当前修订：", _command_line(configuration),
                      "读取完整非秘密配置（JSON）：", _command_line(complete)))
    operation = document.get("operation_id")
    if operation is None or (
        document.get("preview") is True and document.get("action") in PLUGIN_TRANSITION_ACTIONS
    ):
        return lines
    arguments = context.get("operation_query_argv")
    if not isinstance(arguments, list):
        raise HumanPresentationError("插件查询入口缺少已绑定参数")
    label = "资源转换回执：" if document.get("action") == "configure" else "后续查询："
    return [*lines, label, _command_line([*arguments, "--", operation])]


def _present_deployment_export(document: Mapping[str, object]) -> list[str]:
    """终端只显示同份报告的完整性与交付位置，不自动转储现场配置。"""
    lines = [
        "现场部署清单",
        "采集完整性：" + _labelled_status(document.get("collection_status"), _COLLECTION_STATUS_LABELS),
    ]
    if document.get("saved") is True:
        lines.extend(("已保存", _field(document, "output", "文件")))
    else:
        lines.extend((_field(document, "consistency", "一致性"), _field(document, "finished_at", "采集完成时间")))
    lines.append("清单保存或采集完成不表示部署健康。")
    return lines


def _present_package_preparation(document: Mapping[str, object]) -> list[str]:
    """展示固定材料、资源缺口和续作入口，准备状态不代表服务已经运行。"""

    management_only = document.get("runtime_mode") == "management"
    lines = ["标准包准备", _field(document, "preparation_id", "准备 ID"),
             _field(document, "status", "材料状态"), _field(document, "resources_ready", "最近记录的资源齐备状态"),
             "部署能力：业务部署需要容器包" if management_only else "部署状态：尚未评估"]
    product = document.get("product")
    if isinstance(product, Mapping):
        lines.append(_field(product, "release_version", "产品版本"))
    locations = document.get("locations")
    if isinstance(locations, Mapping):
        for key, label in (("deployment_root", "部署根"), ("package_root", "固定包根"), ("profile", "冻结 Profile")):
            lines.append(f"{label}：{_safe_text(locations.get(key), maximum=4096)}")
    for group in _tool_rows(document.get("resources")):
        missing = [item for item in _tool_rows(group.get("files")) if item.get("status") != "ready"]
        if missing:
            lines.append(f"资源 {_safe_text(group.get('module'))}：{len(missing)} 项待补充或验证")
    continuation = document.get("continue_argv")
    if continuation is not None:
        lines.extend(("清单导出命令：" if management_only else "部署续作命令：",
                      _command_line(continuation)))
    return lines


def _present_node_services(document: Mapping[str, object]) -> list[str]:
    lines = [_field(document, "instance", "实例"), _field(document, "node", "节点")]
    roles = document.get("roles")
    if isinstance(roles, Mapping):
        for name, row in roles.items():
            if isinstance(row, Mapping):
                status = "已对齐" if row.get("aligned") else "待核对"
                lines.append(f"{_safe_text(name)}  {status}  {_safe_text(row.get('image'))}")
    return lines


def _present_configuration(doc: Mapping[str, object]) -> list[str]:
    lines = [
        _field(doc, "configuration_digest", "配置摘要"),
        "差异项 " + _safe_list(doc.get("differences", ())),
    ]
    if doc.get("phase"):
        lines.append(f"发布操作 {doc['operation']}  {doc['phase']}")
    services = doc.get("services", {})
    if not isinstance(services, Mapping):
        raise ValueError("configuration_services_invalid")
    for name, service in services.items():
        uses = ", ".join(item["purpose"] for item in service["bindings"]) or "尚无消费者"
        slots = service.get("slots")
        capacity = f"并发 {slots}" if slots is not None else "提供方限流"
        lines.append(f"{name}  {service['node']}  {service['owner']}  {capacity}  {uses}")
    return lines


_PRESENTERS: Final[dict[str, Presenter]] = {
    CONFIGURATION_SCHEMA: _present_configuration,
    NODE_SERVICES_SCHEMA: _present_node_services,
    PREPARATION_SCHEMA: _present_package_preparation,
    DEPLOYMENT_EXPORT_SCHEMA: _present_deployment_export,
    DEPLOYMENT_EXPORT_RECEIPT_SCHEMA: _present_deployment_export,
    NETWORK_SHOW_SCHEMA: present_network,
    PLUGIN_MANAGEMENT_SCHEMA: _present_plugins,
    MODEL_CONFIGURATION_SCHEMA: _present_model_configuration,
    "lyraflockToolCatalog/v2": _present_tools,
    "lyraflockToolDescription/v2": _present_tools,
    "lyraflockToolValidation/v1": _present_tools,
    "lyraflockToolStatus/v1": _present_tools,
    "lyraflockToolDiff/v1": _present_tools,
    ENTRY_SCHEMA: _present_entry,
    DIAGNOSTICS_SCHEMA: _present_diagnostics,
    PLAN_SCHEMA: _present_plan,
    PACKAGE_PLAN_SCHEMA: _present_plan,
    RUN_SCHEMA: _present_run,
    RELEASE_SUMMARY_SCHEMA: _present_release_summary,
    PROMOTION_READINESS_SCHEMA: _present_readiness,
    STATUS_SCHEMA: _present_status,
    QUICK_STATUS_SCHEMA: _present_quick_status,
    DOCTOR_SCHEMA: _present_doctor,
    HISTORY_SCHEMA: _present_history,
    EVIDENCE_QUERY_SCHEMA: _present_evidence,
    EVIDENCE_SUMMARY_SCHEMA: _present_evidence,
    SUPPORT_BUNDLE_SCHEMA: _present_support,
    POSTGRES_BACKUP_PREVIEW_SCHEMA: _present_backup_preview,
    POSTGRES_BACKUP_VERIFICATION_SCHEMA: _present_backup_verification,
    POSTGRES_BACKUP_PRUNE_RESULT_SCHEMA: _present_backup_prune,
    STORAGE_SCHEMA_STATUS_SCHEMA: _present_storage_schema_status,
    ROTATION_STATUS_SCHEMA: _present_rotation,
}

type HumanContextPresenter = Callable[[Mapping[str, object], Mapping[str, object]], list[str]]
_HUMAN_CONTEXT_PRESENTERS: Final[dict[str, HumanContextPresenter]] = {
    NETWORK_SHOW_SCHEMA: present_network_locations,
    PLUGIN_MANAGEMENT_SCHEMA: _present_plugin_context,
    ENTRY_SCHEMA: _present_entry_context,
    DIAGNOSTICS_SCHEMA: _present_diagnostic_locations,
    STATUS_SCHEMA: _present_status_context,
    QUICK_STATUS_SCHEMA: _present_status_context,
    HISTORY_SCHEMA: _present_resolved_locations,
    SUPPORT_BUNDLE_SCHEMA: _present_support_location,
}
_HUMAN_CONTEXT_PRIMARY_PRESENTERS: Final[dict[str, HumanContextPresenter]] = {
    DOCTOR_SCHEMA: _present_doctor_context,
}


def _single_line_log_text(value: str) -> str:
    """把日志文本中的反斜杠、控制字符和 Unicode 分隔符显式编码为单行文本。

    参数:
        value（str）表示准备写入人工日志上下文或消息的已脱敏文本。

    返回:
        str: Unicode 正文保持不变，反斜杠与控制字符替换为可复制检索的转义序列。
    """

    encoded: list[str] = []
    for character in value:
        codepoint = ord(character)
        if character == "\\":
            encoded.append("\\\\")
        elif character == "\n":
            encoded.append("\\n")
        elif character == "\r":
            encoded.append("\\r")
        elif character == "\t":
            encoded.append("\\t")
        elif unicodedata.category(character) in {"Cc", "Cf", "Cs", "Zl", "Zp"}:
            if codepoint <= 0xFF:
                encoded.append(f"\\x{codepoint:02x}")
            elif codepoint <= 0xFFFF:
                encoded.append(f"\\u{codepoint:04x}")
            else:
                encoded.append(f"\\U{codepoint:08x}")
        else:
            encoded.append(character)
    return "".join(encoded)


def format_human_log_event(
    document: Mapping[str, object],
    *,
    display_timezone: str,
    color: bool = False,
) -> str:
    """把机器日志事件投影为包含完整紧凑上下文的单行人工视图。

    参数:
        document（Mapping[str, object]）表示登记容器或工作台 journal 的单条日志事件。
        display_timezone（str）表示人工时间戳使用的 IANA 时区名称。
        color（bool）表示是否为严重级别标记添加 ANSI 颜色。

    返回:
        str: 时间、服务、关联字段、状态及完整紧凑 context/exception 组成的单行视图。
    """

    schema = document.get("schema")
    service = document.get("service")
    if schema == WORKBENCH_LOG_EVENT_SCHEMA:
        time_field = "journal_timestamp"
        fields = {"schema", "service", time_field, "event", "truncated"}
        if service != "workbench":
            raise ValueError("工作台日志来源非法")
        service_label = "服务=工作台（workbench）"
    elif schema == LOG_EVENT_SCHEMA:
        time_field = "docker_timestamp"
        fields = {"schema", "release_id", "service", time_field, "event", "truncated"}
        if not isinstance(service, str) or service not in DEPLOYMENT_SERVICE_ROLES:
            raise ValueError("日志事件字段不闭合")
        service_name = _HUMAN_LOG_SERVICE_NAMES.get(service)
        service_label = f"服务={service_name}（{service}）" if service_name else f"服务={service}"
    else:
        raise ValueError("日志事件 Schema 非法")
    if set(document) != fields:
        raise ValueError("日志事件顶层字段不闭合")
    timestamp = document.get(time_field)
    event = document.get("event")
    truncated = document.get("truncated")
    if not isinstance(timestamp, str) or not isinstance(event, Mapping) or type(truncated) is not bool:
        raise ValueError("日志事件字段不闭合")
    if not timestamp.endswith("Z"):
        raise ValueError("日志 UTC 时间格式非法")
    parsed = normalize_evidence_rfc3339_timestamp(timestamp)
    try:
        display_zone = ZoneInfo(display_timezone)
    except (TypeError, ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("人工日志显示时区非法") from exc
    if type(color) is not bool:
        raise ValueError("人工日志颜色参数非法")
    try:
        local_timestamp = parsed.astimezone(display_zone).isoformat(sep=" ", timespec="milliseconds")
    except OverflowError as exc:
        raise ValueError("人工日志时间超出显示时区可表示范围") from exc
    if schema == WORKBENCH_LOG_EVENT_SCHEMA and "message" not in event:
        # 工作台的阶段记录以结构化字段表达进度，展示已经脱敏的完整事件。
        event = {"level": event.get("level"), "message": canonical_json_bytes(event).decode("utf-8")}
    severity, raw_output = _human_log_severity(event)
    parts = [
        local_timestamp,
        _human_log_severity_marker(severity, raw_output=raw_output, color=color),
        service_label,
    ]
    for field_name, label in (
        ("event_name", "事件"),
        ("trace_id", "链路"),
        ("operation_id", "操作"),
        ("status", "结果"),
    ):
        value = event.get(field_name)
        if value is not None:
            if not isinstance(value, str):
                raise ValueError(f"日志 {field_name} 字段非法")
            parts.append(f"{label}={_single_line_log_text(value)}")
    context = event.get("context")
    duration = event.get("duration_ms")
    if isinstance(context, Mapping) and duration is None:
        duration = context.get("duration_ms")
    if type(duration) is int and duration >= 0:
        parts.append(f"耗时={duration}ms")
    http_status = event.get("http_status")
    if isinstance(context, Mapping) and http_status is None:
        http_status = context.get("http_status")
    if type(http_status) is int and 100 <= http_status <= 599:
        parts.append(f"http_status={http_status}")
        if http_status == 202:
            parts.append("http_disposition=accepted")
    for field_name in ("context", "exception"):
        value = event.get(field_name)
        if value is not None:
            compact = canonical_json_bytes(value).decode("utf-8")
            parts.append(f"{field_name}={_single_line_log_text(compact)}")
    message = event.get("message")
    if message is not None:
        if not isinstance(message, str):
            raise ValueError("日志消息字段非法")
        parts.append(_single_line_log_text(message or "<无消息>"))
    if truncated:
        parts.append("<已截断>")
    return " ".join(parts)


def _human_log_severity(event: Mapping[str, object]) -> tuple[str, bool]:
    """确定人工投影的严重性，并严格限定原始输出的高置信推断。

    参数:
        event（Mapping[str, object]）表示已通过机器投影的单条日志事件。

    返回:
        tuple[str, bool]: 固定严重性键及是否属于无结构化身份的原始输出。

    异常:
        ValueError: 已提供但不符合公开级别闭集的 ``level`` 字段时抛出。
    """

    level = event.get("level")
    if level is not None:
        if not isinstance(level, str) or not level:
            raise ValueError("日志级别字段非法")
        normalized_level = level.lower()
        if normalized_level not in HTTP_LOG_LEVEL_VALUES:
            raise ValueError("日志级别字段非法")
        return normalized_level, False
    raw_output = event.get("event_name") is None
    if not raw_output:
        return _HUMAN_LOG_UNCLASSIFIED_SEVERITY, False
    message = event.get("message")
    if not isinstance(message, str):
        raise ValueError("日志消息字段非法")
    if _RAW_LOG_CRITICAL_PATTERN.search(message) is not None:
        return "critical", True
    return _HUMAN_LOG_UNCLASSIFIED_SEVERITY, True


def _human_log_severity_marker(severity: str, *, raw_output: bool, color: bool) -> str:
    """渲染固定严重性标签，并且绝不把 ANSI 控制码拼接到不可信日志文本。

    参数:
        severity（str）表示已由 ``_human_log_severity`` 收口的固定严重性键。
        raw_output（bool）表示该行没有结构化身份，需要明确标记原始输出。
        color（bool）表示是否为警告、错误或严重标签加入 ANSI 样式。

    返回:
        str: 可复制的固定标签；启用颜色时 ANSI 只包裹严重性标签且立即复位。
    """

    label = _HUMAN_LOG_SEVERITY_LABELS.get(severity, f"【{severity}】")
    ansi_prefix = _HUMAN_LOG_SEVERITY_ANSI.get(severity)
    if color and ansi_prefix is not None:
        label = f"{ansi_prefix}{label}{_ANSI_RESET}"
    return f"{label}【原始输出】" if raw_output else label


def _present_log_stream_event(
    event: Mapping[str, object],
    result: CliStreamResult,
    *,
    color: bool,
) -> str:
    """使用项目固定的人工显示时区渲染一条已验证日志事件。"""

    if result.display_timezone is None:
        raise HumanPresentationError("人工日志流缺少项目固定显示时区")
    return format_human_log_event(
        event,
        display_timezone=result.display_timezone,
        color=color,
    )


class StreamPresenter(Protocol):
    """把一个已验证公开事件投影为不带末尾换行的 Human 文本。"""

    def __call__(
        self,
        event: Mapping[str, object],
        result: CliStreamResult,
        *,
        color: bool,
    ) -> str:
        """按流结果展示参数渲染当前事件。"""


_STREAM_PRESENTERS: Final[dict[str, StreamPresenter]] = {
    LOG_EVENT_SCHEMA: _present_log_stream_event,
    WORKBENCH_LOG_EVENT_SCHEMA: _present_log_stream_event,
}


def require_command_presenters(spec: DeploymentCommandSpec) -> None:
    """在读取事件流或改变状态前确认所选命令的展示能力。只读文档按实际返回格式呈现。"""
    documents = spec.interaction.preview_contract_ids
    if spec.output.kind is CliOutputKind.STREAM:
        if any(contract not in _STREAM_PRESENTERS for contract in spec.output.contract_ids):
            raise HumanInteractionError("当前命令缺少事件展示器")
    elif spec.effect is not DeploymentCommandEffect.READ_ONLY:
        documents += spec.output.contract_ids
    if any(contract not in _PRESENTERS for contract in documents):
        raise HumanInteractionError("当前命令缺少文档展示器")


def render_human_document(result: CliDocumentResult, *, command_name: str = "lyfk") -> str:
    """按显式合同渲染安全中文终端文档，不提供 JSON fallback。

    参数:
        result（CliDocumentResult）表示已经通过命令输出闭集校验的公开文档结果。
        command_name（str）表示当前实例的人工作业入口名称。

    返回:
        str: 只含 Presenter 白名单字段、控制字符已清洗且带末尾换行的中文文本。
    """

    if result.document.get("schema") != result.contract_id:
        raise HumanPresentationError("Presenter 收到的文档 Schema 与声明身份不一致")
    presenter = _PRESENTERS.get(result.contract_id)
    if presenter is None:
        raise HumanPresentationError(f"Presenter 未登记：{result.contract_id}")
    try:
        primary_context_presenter = _HUMAN_CONTEXT_PRIMARY_PRESENTERS.get(result.contract_id)
        if result.human_context is not None and primary_context_presenter is not None:
            lines = primary_context_presenter(result.document, result.human_context)
        else:
            lines = presenter(result.document)
            if result.human_context is not None:
                context_presenter = _HUMAN_CONTEXT_PRESENTERS.get(result.contract_id)
                if context_presenter is None:
                    raise HumanPresentationError(f"Human 定位事实未登记 Presenter：{result.contract_id}")
                lines.extend(context_presenter(result.document, result.human_context))
        return "\n".join(line if isinstance(line, _CommandLine) else operator_text_with_command_name(line, command_name)
                         for line in lines) + "\n"
    except HumanPresentationError:
        raise
    except Exception as exc:
        raise HumanPresentationError("文档 Presenter 无法安全渲染登记结果") from exc


def _stream_color_enabled(result: CliStreamResult, *, stream: object) -> bool:
    """按结果携带的登记策略与目标流 TTY 能力决定是否启用 ANSI 颜色。"""

    if not isinstance(result.color_mode, CliStreamColorMode):
        raise HumanPresentationError("事件流颜色策略不属于登记闭集")
    if result.color_mode is CliStreamColorMode.NEVER:
        return False
    if result.color_mode is CliStreamColorMode.ALWAYS:
        return True
    return _terminal_isatty(stream)


def render_human_stream_event(
    result: CliStreamResult,
    event: Mapping[str, object],
    *,
    stream: object,
) -> str:
    """按事件合同选择唯一 Presenter，并渲染一条安全 Human 事件。

    参数:
        result（CliStreamResult）表示已经通过命令输出闭集校验的事件流身份与展示参数。
        event（Mapping[str, object]）表示 Schema 与流身份一致的单个公开事件。
        stream（object）表示用于 ``auto`` 颜色判定的最终输出流。

    返回:
        str: 不带末尾换行的单事件 Human 文本。
    """

    if event.get("schema") != result.event_contract_id:
        raise HumanPresentationError("事件 Presenter 收到的 Schema 与声明身份不一致")
    presenter = _STREAM_PRESENTERS.get(result.event_contract_id)
    if presenter is None:
        raise HumanPresentationError(f"事件 Presenter 未登记：{result.event_contract_id}")
    try:
        rendered = presenter(
            event,
            result,
            color=_stream_color_enabled(result, stream=stream),
        )
    except HumanPresentationError:
        raise
    except Exception as exc:
        raise HumanPresentationError("事件 Presenter 无法安全渲染登记事件") from exc
    if not isinstance(rendered, str):
        raise HumanPresentationError("事件 Presenter 返回值不是文本")
    return rendered


def write_canonical_json(value: object, *, stream: Any) -> None:
    """向标准流写入一行 canonical JSON。

    参数:
        value（object）表示经过当前输出边界验证、等待序列化的公开值。
        stream（Any）表示提供二进制 buffer 或文本 ``write`` 的目标标准流。

    序列化失败属于展示错误；仅实际写入时的断管由调用方按输出通道处理。
    """

    try:
        payload = canonical_json_bytes(value) + b"\n"
    except Exception as exc:
        raise HumanPresentationError("公开值无法序列化为 canonical JSON") from exc
    buffer = getattr(stream, "buffer", None)
    if buffer is not None:
        buffer.write(payload)
    else:
        stream.write(payload.decode("utf-8"))


@dataclass
class TerminalInteraction:
    """以 stderr + stdin 实现交互，并保持 stdout 只承载最终结果。"""

    operator_mode: bool
    capabilities: TerminalCapabilities
    stdin: TextIO
    stderr: TextIO
    preview_contract_ids: tuple[str, ...]
    may_prompt: bool
    confirmation_prefix: str | None
    command_name: str = "lyfk"

    @property
    def stdin_tty(self) -> bool:
        """读取交互输入通道的独立 TTY 能力。

        返回:
            bool: 能力快照确认 stdin 为 TTY 时为真。
        """

        return self.capabilities.stdin_tty

    @property
    def stderr_tty(self) -> bool:
        """读取预览、提示和错误通道的独立 TTY 能力。

        返回:
            bool: 能力快照确认 stderr 为 TTY 时为真。
        """

        return self.capabilities.stderr_tty

    @property
    def stdout_tty(self) -> bool:
        """读取最终结果通道的独立 TTY 能力。

        返回:
            bool: 能力快照确认 stdout 为 TTY 时为真。
        """

        return self.capabilities.stdout_tty

    def show_preview(self, result: CliDocumentResult) -> None:
        """校验登记身份后，在 stderr 输出 human 或 canonical JSON 预览。

        参数:
            result（CliDocumentResult）表示确认或 mutation 前必须展示的公开预览结果。

        异常:
            HumanPreviewError: 合同未登记、Schema 身份不一致，或渲染、序列化、写入、flush 失败时抛出。
        """

        if result.contract_id not in self.preview_contract_ids:
            raise HumanPreviewError("handler 请求了未登记的预览合同")
        if result.document.get("schema") != result.contract_id:
            raise HumanPreviewError("预览文档 Schema 与声明身份不一致")
        try:
            if self.operator_mode:
                self.stderr.write(render_human_document(result, command_name=self.command_name))
            else:
                write_canonical_json(result.document, stream=self.stderr)
            self.stderr.flush()
        except Exception as exc:
            raise HumanPreviewError("预览 Presenter 无法安全展示登记文档") from exc

    def confirmation(self, expected: str, provided: str | None) -> str | None:
        """在 stderr 提示并从 stdin 读取，不污染 stdout。

        参数:
            expected（str）表示操作者需要逐字输入的精确确认词。
            provided（str | None）表示调用方已提供的非交互确认输入。

        返回:
            str | None: 显式输入、TTY 读取值，或非 TTY 且未提供输入时的空值。
        """

        if not self.may_prompt or self.confirmation_prefix is None:
            raise HumanInteractionError("handler 请求了未登记的确认交互")
        if not expected.startswith(self.confirmation_prefix):
            raise HumanInteractionError("handler 确认词未绑定登记前缀")
        if provided is not None or not self.stdin_tty:
            return provided
        try:
            self.stderr.write(f"输入 {_safe_text(expected, maximum=160)} 继续：")
            self.stderr.flush()
            return self.stdin.readline().strip()
        except (OSError, ValueError) as exc:
            raise HumanInteractionError("确认通道无法安全读写") from exc


def write_progress(progress: CommandProgress, *, stream: TextIO | None = None) -> None:
    """尽力向 stderr 写入不含命令参数和输出原文的任务心跳。

    参数:
        progress（CommandProgress）表示登记操作、已耗时和空闲时长的安全进度快照。
        stream（TextIO | None）表示目标错误流；为空时使用当前进程 stderr。
    """

    stream = sys.stderr if stream is None else stream
    try:
        stream.write(
            f"[{_safe_text(progress.operation, maximum=96)}] 已运行 "
            f"{progress.elapsed_seconds}s，距最近进展 {progress.idle_seconds}s\n"
        )
        stream.flush()
    except (OSError, ValueError):
        # 心跳不是预览或授权条件；终端中途关闭不得终止仍在执行的外部事务。
        return


__all__ = [
    "TerminalCapabilities",
    "TerminalInteraction",
    "HumanInteractionError",
    "HumanPresentationError",
    "HumanPreviewError",
    "format_human_log_event",
    "render_human_document",
    "render_human_stream_event",
    "require_command_presenters",
    "terminal_capabilities",
    "write_canonical_json",
    "write_progress",
]
