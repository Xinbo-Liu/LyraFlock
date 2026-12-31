"""汇集领域工具定义，生成实例装配视图与宿主业务权限支持目录。"""

from __future__ import annotations

from collections import defaultdict
from functools import cache
from typing import TYPE_CHECKING

from agent_contracts.runtime.tool_catalog import ToolSpec
from app.application.auth.catalog import AuthorizationCatalogState
from app.application.plugins.presentation import UserToolDefinition
from app.application.tasks.attachment_tool import attachment_tool_spec
from app.application.tasks.calculator import calculator_tool_spec
from app.application.tasks.calendar_tool import calendar_tool_spec
from app.application.tasks.control_tool_specs import TASK_CONTROL_SPECS
from app.application.tasks.runtime_catalog import AGENT_TOOL_SPECS
from app.application.tools.catalog import CompiledToolCatalog
from app.application.tools.management_models import ToolInstanceEntry
from knowledge_base.application.agent_tools.tools import knowledge_tool_spec

if TYPE_CHECKING:
    from app.application.tasks.tools import TaskToolBindings


@cache
def builtin_user_tools() -> tuple[UserToolDefinition, ...]:
    """内建用户工具的单一登记，同时供执行目录与用户展示投影使用。"""
    return (
        UserToolDefinition(knowledge_tool_spec("catalog"), "知识库目录", "在当前授权范围内查找资料和文件。"),
        UserToolDefinition(knowledge_tool_spec("search"), "知识库检索", "检索当前授权资料中与问题相关的内容。"),
        UserToolDefinition(knowledge_tool_spec("read"), "知识库阅读", "读取已定位的资料原文及引用位置。"),
        UserToolDefinition(attachment_tool_spec(), "会话附件", "读取本对话所选文件、图片和图表，保留资料位置与引用。"),
        UserToolDefinition(calculator_tool_spec(), "计算器", "根据已读取的数值和明确常量进行可追溯计算。"),
        UserToolDefinition(calendar_tool_spec(), "日期查询", "按指定时区查询今天的日期和星期。"),
    )


@cache
def builtin_tool_specs() -> tuple[ToolSpec, ...]:
    """用户工具与执行控制共享执行登记，控制指令不进入用户插件目录。"""
    return (*(item.spec for item in builtin_user_tools()), *AGENT_TOOL_SPECS, *TASK_CONTROL_SPECS)


@cache
def installed_user_tools() -> tuple[UserToolDefinition, ...]:
    """用户目录还提供工作台专用 OCR 入口，实际可用性由实例状态确定。"""
    from internal_plugins.lyra_web.provider import web_tool_spec
    from internal_plugins.ocr.provider import ocr_tool_spec

    return (
        *builtin_user_tools(),
        UserToolDefinition(web_tool_spec(), "网页检索", "按本任务许可检索公开网页并核对原文。",
                           plugin_id="lyra_web"),
        UserToolDefinition(ocr_tool_spec(), "图片 OCR", "识别图片中的文字和表格，保存原图和识别历史。",
                           plugin_id="ocr", entrypoint="ocr", model_callable=False),
    )


@cache
def supported_tool_catalog() -> CompiledToolCatalog:
    """编译随代码发布的任务工具，不创建资源、不读取环境或用户授权。"""
    return CompiledToolCatalog(builtin_tool_specs())


def instance_tool_entries(bindings: TaskToolBindings) -> tuple[ToolInstanceEntry, ...]:
    """从实际绑定及其操作配置生成管理视图；初始化事实不等于外部服务实时健康。"""
    bindings = bindings.current_bindings()
    bound = {spec.tool_ref: spec for spec in bindings.catalog.specs}
    supported = {spec.tool_ref: spec for spec in supported_tool_catalog().specs}
    supported.update(bound)
    entries = []
    for reference, spec in sorted(supported.items()):
        is_bound = reference in bound
        operations = bindings.available_operations(reference) if is_bound else ()
        available_ids = set(operations)
        initialized = {resource for op in spec.operations if op.operation_id in available_ids
                       for resource in op.resources}
        resources = {resource: "initialized" if resource in initialized else "unavailable"
                     for op in spec.operations for resource in op.resources}
        entries.append(ToolInstanceEntry.model_validate({
            "tool_ref": reference, "supported": True, "enabled": is_bound,
            "bound": is_bound, "available_operations": operations, "resources": resources,
        }))
    return tuple(entries)


def build_authorization_catalog() -> AuthorizationCatalogState:
    """登记代码自带的业务授权引用；插件配置权限由同一实例状态继续接收。"""
    installed: dict[str, list[ToolSpec]] = defaultdict(list)
    for tool in installed_user_tools():
        if tool.plugin_id is not None:
            installed[tool.plugin_id].append(tool.spec)
    return AuthorizationCatalogState(base_plugin_specs={key: tuple(specs) for key, specs in installed.items()})
