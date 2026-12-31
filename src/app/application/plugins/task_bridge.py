"""把插件领域调用接入任务端口；宿主持有权限、原文来源、结果引用与展示采用。"""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha256
from time import monotonic
from typing import Literal
from uuid import uuid4

from pydantic import JsonValue, TypeAdapter

from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json, loads_strict_json
from agent_contracts.plugins.models import (
    METHOD_REFERENCE_CONTRACT,
    PluginCallContext,
    PluginResult,
    PluginToolContribution,
)
from agent_contracts.plugins.source_result import SNAPSHOT_RESULT_CONTRACTS
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import DisplayArtifact, ResultPayload, TaskObservation
from agent_contracts.tasks.sources import PluginResultSourceBinding
from app.application.plugins.authorization import permits_tool_operation
from app.application.plugins.manager import PluginManager, PluginUnavailable
from app.application.tasks.authorization import TaskKnowledgeAuthorization
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.tool_results import resolve_result_value

type PluginInputPreparer = Callable[[dict[str, JsonValue], TaskToolContext], dict[str, JsonValue]]
_OBSERVATION = TypeAdapter(TaskObservation)
_PREVIEW = TypeAdapter(dict[str, JsonValue])
_ROWS = TypeAdapter(tuple[dict[str, str | int | float | bool | None], ...])


class PluginTaskTool:
    """执行一个原轮插件工具合同；管理器在借用当前资源前重新核权并核对原轮贡献。"""

    def __init__(self, contribution: PluginToolContribution, manager: PluginManager,
                 authorization: TaskKnowledgeAuthorization, *,
                 prepare_input: PluginInputPreparer | None = None) -> None:
        """只注入当前插件调用所需端口，输入准备器由组合根显式绑定。"""
        if not contribution.model_callable:
            raise ValueError("plugin_not_model_callable")
        self.contribution, self.manager, self.authorization = contribution, manager, authorization
        self.prepare_input = prepare_input

    @property
    def definition(self) -> ToolSpec:
        """返回原轮定义，不随在线刷新改变模型合同。"""
        return self.contribution.spec

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        """采用完整结果前校验预算与授权；所有会话引用均由宿主生成。"""
        if self.contribution.plugin_id == "lyra_web" and (
            context.web is None or arguments != {"queries": list(context.web.queries)}
        ):
            return TaskObservation(tool_ref=self.definition.tool_ref, status="rejected", text="检索词未获授权。")
        try:
            prepared = self.prepare_input(arguments, context) if self.prepare_input is not None else arguments
        except ValueError:
            return TaskObservation(tool_ref=self.definition.tool_ref, status="rejected",
                                   text="工具输入不符合调用要求，请补充明确输入。")

        async def authorize() -> bool:
            """每次调用重新解析当前可信身份，并交集原轮权限上限。"""
            trusted = await self.authorization.execution_context(context.owner, context.origin.authorization_input(),
                                                                  context.execution_identity)
            if self.contribution.selection_required and self.definition.tool_ref not in context.plugin_tools:
                return False
            active_refs = {operation.authorization_ref for item in self.manager.snapshot()
                           for operation in item.spec.operations}
            if not set(self.contribution.required_authorization_refs) <= active_refs:
                return False
            return permits_tool_operation(self.definition, prepared, context.origin.authorization_input(),
                current_tool_refs=trusted.visible_tool_refs,
                current_scope_refs=tuple(trusted.effective_scope.scope_refs),
                required_authorization_refs=self.contribution.required_authorization_refs)

        remaining = max(0.0, (context.deadline_at - datetime.now(UTC)).total_seconds())
        trace = context.origin.trace_id
        try:
            result = await self.manager.invoke(self.contribution, dumps_canonical_json(prepared),
                PluginCallContext(context.step_ref, trace if isinstance(trace, str) else context.task_ref,
                                  monotonic() + remaining, web=context.web), authorize=authorize)
            # 外呼期间可撤销具体操作权限；来源核权不会替代这里的工具与 Scope 交集。
            if not await authorize():
                raise PluginUnavailable("plugin_authorization_denied")
            return self._observation(result, prepared, context)
        except PluginUnavailable as error:
            return TaskObservation(tool_ref=self.definition.tool_ref, status="unavailable",
                text="当前能力未能提供可用结果，请检查能力状态。", data={"reason_code": error.code})

    def _observation(
        self, result: PluginResult, arguments: dict[str, JsonValue], context: TaskToolContext,
    ) -> TaskObservation:
        """只转换已核权的插件结果；结果字段错误不能归因于模型输入或改变授权失败语义。"""
        try:
            status: Literal["success", "unavailable", "rejected", "needs_input"]
            status = ("success" if result.status in {"success", "empty", "degraded"} else
                      "needs_input" if result.status == "needs_clarification" else
                      "unavailable" if result.status == "unavailable" else "rejected")
            # 严格解析拒绝重复键和非有限数；规范编码检查 UTF-8 并固定预览列序。
            # 整份预览通过 JSON 解析后，行仅需校验扁平标量结构。
            data = _PREVIEW.validate_json(dumps_canonical_json(loads_strict_json(result.preview_json)))
            rows = _ROWS.validate_python(data.pop("rows", []))
            if len(rows) > 5 or any(len(row) > 8 for row in rows):
                raise PluginUnavailable("plugin_preview_capacity_exceeded")
            operation = self.definition.selected_operation(arguments)
            if operation is None:
                raise PluginUnavailable("plugin_operation_unknown")
            if result.contract_ref == METHOD_REFERENCE_CONTRACT:
                # 方法供当前模型解释问题，业务资料和可引用结果由各自的工具合同交付。
                method = result.text if result.value_json is None else json.loads(result.value_json)
                return TaskObservation(tool_ref=self.definition.tool_ref, status=status, text=method,
                                       limitations=result.warnings)
            payload = None if result.value_json is None else ResultPayload(
                result_ref="result_" + uuid4().hex, contract_ref=result.contract_ref,
                operation_id=operation.operation_id, value=json.loads(result.value_json))
            data.update(plugin_id=self.contribution.plugin_id, result_status=result.status)
            if payload is not None:
                data.update(result_ref=payload.result_ref, result_contract_ref=payload.contract_ref)
            result_path = data.get("result_path", [])
            if not isinstance(result_path, list) or any(type(item) not in (str, int) for item in result_path):
                raise PluginUnavailable("plugin_result_path_invalid")
            path = tuple(item for item in result_path if isinstance(item, str | int))
            if payload is not None:
                try:
                    resolve_result_value(payload.value, path)
                except ValueError as error:
                    raise PluginUnavailable("plugin_result_path_invalid") from error
            presentation = next((item.title for item in self.contribution.operation_presentations
                                 if item.operation_id == operation.operation_id), self.definition.tool_ref)
            title = data.get("source_label") or presentation
            if not isinstance(title, str) or not title.strip():
                raise PluginUnavailable("plugin_result_invalid")
            artifacts = (
                ()
                if not rows and payload is None and result.status not in {"failed", "unavailable", "empty", "degraded"}
                else (
                    DisplayArtifact(
                        card_ref="card_" + uuid4().hex,
                        title=title[:120],
                        text=result.text,
                        rows=rows,
                        result_ref=None if payload is None else payload.result_ref,
                        result_path=path,
                    ),
                )
            )
            bindings = () if payload is None or payload.contract_ref not in SNAPSHOT_RESULT_CONTRACTS else (
                PluginResultSourceBinding(result_ref=payload.result_ref, task_ref=context.task_ref,
                    step_ref=context.step_ref, plugin_id=self.contribution.plugin_id, tool_ref=self.definition.tool_ref,
                    operation_id=operation.operation_id, contract_ref=payload.contract_ref,
                    binding_identity=self.contribution.binding_identity,
                    content_digest=sha256(canonical_json_bytes(payload.value)).hexdigest(),
                    queried_at=datetime.now(UTC).isoformat()),)
            observation = TaskObservation(tool_ref=self.definition.tool_ref, status=status, text=result.text,
                data=data, artifacts=artifacts, limitations=result.warnings, result_payload=payload,
                source_bindings=bindings, source_refs=tuple(binding.result_ref for binding in bindings))
            # 接受域以完整观察的持久格式为准；子值可解析不保证封装后仍可回读。
            return _OBSERVATION.validate_json(_OBSERVATION.dump_json(observation), strict=True)
        except (ValueError, TypeError, RecursionError) as error:
            raise PluginUnavailable("plugin_result_invalid") from error
