"""仅宿主可调用的多模型 OCR 插件；策略、模型部署和图片执行分别持有。"""

from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import asdict, replace
from functools import cache, partial
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.foundation.upstream import SafeUpstreamErrorReason
from agent_contracts.observability.diagnostics import DiagnosticEmitter, UpstreamDiagnosticContext
from agent_contracts.plugins.models import (
    PLUGIN_RESULT_MAX_BYTES,
    PluginCallContext,
    PluginConfiguration,
    PluginManifest,
    PluginOperationPresentation,
    PluginResult,
    PluginToolContribution,
)
from agent_contracts.plugins.ocr import OCR_AUTHORIZATION_REF, OCR_RESULT_CONTRACT, OCR_SCOPE, OcrDocument
from agent_contracts.runtime.model_configuration import model_resource_ref
from agent_contracts.runtime.native_model import read_json_object
from agent_contracts.runtime.network import NetworkEndpoint
from agent_contracts.runtime.tool_catalog import ToolOperation, ToolSpec, define_tool
from internal_plugins.ocr.configuration import OCR_IMPLEMENTATION_REF, OcrDeploymentConfiguration
from internal_plugins.ocr.engine import EngineIdentity, OcrEngineError, OcrEnginePort, UnlimitedOcrEngine
from internal_plugins.ocr.models import OcrExecutionSelection, OcrPluginConfiguration
from internal_plugins.ocr.vision import VisionOcrEngine
from model_gateway.admission import ModelAdmissionUnavailable, ModelResourceAdmission
from safe_upstream import (
    SafeUpstreamBinaryClientPort,
    SafeUpstreamError,
    SafeUpstreamJsonClient,
    SensitiveRequestHeaders,
    UpstreamJsonLimits,
)
from safe_upstream.timeouts import json_transport_timeouts

IMPLEMENTATION_REF = OCR_IMPLEMENTATION_REF


class OcrInvocation(BaseModel):
    """宿主调用的完整参数合同；模型请求不能自行取得该工具。"""

    model_config = ConfigDict(extra="forbid")
    resource_ref: str = Field(min_length=1, max_length=128)
    selection: OcrExecutionSelection


@cache
def ocr_tool_spec() -> ToolSpec:
    """OCR 不进入模型可调用目录；宿主传递图片引用及已经固定的选择。"""
    return define_tool(
        tool_ref="ocr.recognize",
        owner=__name__,
        category="local",
        description="识别宿主已授权图片中的文字和表格。",
        parameters=OcrInvocation.model_json_schema(),
        operations=(
            ToolOperation(
                "recognize",
                authorization="scoped",
                required_scopes=(OCR_SCOPE,),
                authorization_ref=OCR_AUTHORIZATION_REF,
                delegatable=False,
            ),
        ),
    )


@cache
def result_schema_json() -> str:
    """中立结果类型生成严格对象字段闭集，不另写一份输出结构。"""
    schema = TypeAdapter(OcrDocument).json_schema()

    def close_objects(node: object) -> None:
        if isinstance(node, dict):
            if node.get("type") == "object":
                node["additionalProperties"] = False
            for value in node.values():
                close_objects(value)
        elif isinstance(node, list):
            for value in node:
                close_objects(value)

    close_objects(schema)
    return dumps_canonical_json(schema)


def deployment_configuration(configuration: PluginConfiguration) -> OcrDeploymentConfiguration:
    """登记模型和声明的认证槽位；已分配的凭据引用只能指向声明的槽位。"""
    if configuration.plugin_id != "ocr" or configuration.implementation_ref != IMPLEMENTATION_REF:
        raise ValueError("ocr_identity_invalid")
    value = OcrDeploymentConfiguration.model_validate_json(configuration.configuration_json)
    keys = {model.credential_key for model in value.models if model.credential_key is not None}
    references = read_json_object(configuration.credential_refs_json)
    if not references.keys() <= keys or any(not isinstance(ref, str) or not ref for ref in references.values()):
        raise ValueError("ocr_credentials_invalid")
    return value


def validate_ocr_policy(configuration: PluginConfiguration, policy: OcrPluginConfiguration) -> None:
    """可编辑模型只引用本实例已有部署，参数上限由相同适配器校验。"""
    deployed = {model.model_ref: model for model in deployment_configuration(configuration).models}
    for model in policy.models:
        if model.model_ref not in deployed:
            raise ValueError("ocr_model_not_deployed")
        target = deployed[model.model_ref]
        target.validate_parameters(model.parameters)
        if "on" in model.modes and not target.features.thinking:
            raise ValueError("ocr_thinking_unsupported")


class OcrProvider:
    """各模型独立持有绑定服务来源的 HTTP 池，共享推理许可由宿主注入。"""

    implementation_ref = IMPLEMENTATION_REF

    def __init__(
        self,
        credential_resolver: Callable[[str], str],
        client_factory: Callable[[], SafeUpstreamBinaryClientPort] | None = None,
        *,
        admission_factory: Callable[[str], ModelResourceAdmission] | None = None,
        diagnostic_emitter: DiagnosticEmitter | None = None,
    ) -> None:
        self._credential_resolver = credential_resolver
        self._client_factory = client_factory if client_factory is not None else partial(
            SafeUpstreamJsonClient, diagnostic_emitter=diagnostic_emitter,
        )
        self._admission_factory = admission_factory
        self._diagnostic_emitter = diagnostic_emitter

    def validate(self, configuration: PluginConfiguration) -> None:
        """纯校验不打开连接；视觉请求必须有共享物理容量绑定。"""
        deployment = deployment_configuration(configuration)
        if any(model.uses_vision_transport for model in deployment.models) and self._admission_factory is None:
            raise ValueError("ocr_shared_capacity_missing")

    def network_endpoints(self, configuration: PluginConfiguration) -> tuple[NetworkEndpoint, ...]:
        """网络诊断从部署声明导出真实目标，不读取实例启用状态或凭证正文。"""
        return tuple(
            NetworkEndpoint(
                model.url("recognize"),
                model.allowed_hosts,
                model.allowed_ip_cidrs,
                600,
                transport_timeouts=json_transport_timeouts(read_seconds=600),
            )
            for model in deployment_configuration(configuration).models
        )

    def _service_headers(self, reference: object) -> SensitiveRequestHeaders:
        """每次对受保护模型发请求前读取本实例凭据，撤销或轮换对下一次请求生效。"""
        if not isinstance(reference, str) or not reference:
            raise OcrEngineError("ocr_service_access_unbound")
        try:
            token = self._credential_resolver(reference)
            if not isinstance(token, str) or not token or token.strip() != token:
                raise ValueError
            return SensitiveRequestHeaders({"Authorization": "Bearer " + token})
        except (KeyError, OSError, ValueError):
            raise OcrEngineError("ocr_service_access_unbound") from None

    async def open(self, configuration: PluginConfiguration) -> "OcrRuntime":
        """验证各模型身份；单个模型不可用保留其他已就绪引擎，刷新重新探测。"""
        self.validate(configuration)
        deployment = deployment_configuration(configuration)
        references = read_json_object(configuration.credential_refs_json)
        engines: dict[str, OcrEnginePort] = {}
        failures: dict[str, str] = {}
        async with AsyncExitStack() as resources:
            for model in deployment.models:
                access = (partial(self._service_headers, references.get(model.credential_key))
                          if model.credential_key is not None else None)
                try:
                    headers = access() if access is not None else None
                    client = self._client_factory()
                    resources.push_async_callback(client.aclose)
                    await client.astart()
                    if not model.uses_vision_transport:
                        assert access is not None
                        result = await client.post_json_object(
                            model.url("info"),
                            {},
                            policy=model.policy(),
                            sensitive_headers=headers,
                            limits=UpstreamJsonLimits(total_deadline_seconds=15),
                            diagnostic_context=UpstreamDiagnosticContext(
                                trace_id="ocr_startup", operation_id="ocr.info"
                            ),
                        )
                        identity = EngineIdentity.model_validate(dict(result.data))
                        if (identity.model_revision, identity.runtime_revision, identity.preprocessing_revision) != (
                            model.model_revision,
                            model.runtime_revision,
                            model.preprocessing_revision,
                        ):
                            raise ValueError("ocr_engine_revision_changed")
                        engines[model.model_ref] = UnlimitedOcrEngine(
                            client, model.url("recognize"), model.policy(), access, self._diagnostic_emitter,
                        )
                    else:
                        assert self._admission_factory is not None
                        admission = self._admission_factory(model_resource_ref(model.endpoint, model.resource_identity))
                        resources.push_async_callback(admission.aclose)
                        reply = await client.post_json_object(
                            model.url("tokenize"),
                            {"model": model.model_id, "prompt": "OCR"},
                            policy=model.policy(),
                            sensitive_headers=headers,
                            limits=UpstreamJsonLimits(total_deadline_seconds=15),
                            diagnostic_context=UpstreamDiagnosticContext(
                                trace_id="ocr_startup", operation_id="ocr.vision.info"
                            ),
                        )
                        count, ids = reply.data.get("count"), reply.data.get("tokens")
                        if not (type(count) is int and count > 0 or
                                count is None and isinstance(ids, list) and ids and
                                all(type(token) is int and token >= 0 for token in ids)):
                            raise ValueError("ocr_tokenizer_not_ready")
                        engines[model.model_ref] = VisionOcrEngine(
                            client, model, access, admission, self._diagnostic_emitter,
                        )
                except OcrEngineError as error:
                    failures[model.model_ref] = error.code
                except SafeUpstreamError as error:
                    failures[model.model_ref] = (
                        "ocr_service_access_denied" if error.http_status in (401, 403) else "ocr_engine_unavailable"
                    )
                except (ValueError, TimeoutError):
                    failures[model.model_ref] = "ocr_engine_unavailable"
            return OcrRuntime(deployment, engines, failures, resources.pop_all(), configuration.revision)


class OcrRuntime:
    """模型身份来自部署，策略和参数由每次宿主调用的执行快照提供。"""

    manifest = PluginManifest(
        "ocr",
        "2.0.0",
        IMPLEMENTATION_REF,
        configuration_schema_json=dumps_canonical_json(OcrDeploymentConfiguration.model_json_schema()),
        display_name="OCR 文档识别",
    )

    def __init__(
        self,
        deployment: OcrDeploymentConfiguration,
        engines: dict[str, OcrEnginePort],
        failures: dict[str, str],
        resources: AsyncExitStack,
        revision: str,
    ) -> None:
        availability = dict.fromkeys(engines, "ready") | failures
        self._engines, self._resources = engines, resources
        self._models = {model.model_ref: model for model in deployment.models}
        self._failures, self._closed = failures, False
        self.contributions = (
            PluginToolContribution(
                "ocr",
                ocr_tool_spec(),
                OCR_RESULT_CONTRACT,
                result_schema_json(),
                dumps_canonical_json(
                    {
                        "deployment_revision": revision,
                        "models": [model.identity().model_dump() for model in deployment.models],
                        "availability": availability,
                    }
                ),
                operation_presentations=(
                    PluginOperationPresentation("recognize", "图片 OCR", "识别单张图片中的文字和表格。"),
                ),
                model_callable=False,
            ),
        )

    @property
    def health_code(self) -> str | None:
        """资源关闭后报告不可用状态。"""
        return "ocr_resource_closed" if self._closed else None

    @property
    def refresh_required(self) -> bool:
        """启动不可用的模型需显式刷新，不能在识别失败后自动更换模型。"""
        return bool(self._failures)

    @property
    def catalog_notifications(self) -> Literal["not_applicable"]:
        """OCR 模型目录由部署声明提供，无外部目录变化通知。"""
        return "not_applicable"

    async def invoke(self, tool_ref: str, arguments_json: str, context: PluginCallContext) -> PluginResult:
        """每次调用核对模型部署身份和参数，不采用管理员后来修改的默认值。"""
        arguments = read_json_object(arguments_json)
        if (
            tool_ref != "ocr.recognize"
            or set(arguments) != {"resource_ref", "selection"}
            or len(context.resources) != 1
            or context.resources[0].resource_ref != arguments["resource_ref"]
            or context.resources[0].media_type not in {"image/png", "image/jpeg"}
        ):
            raise ValueError("ocr_resource_invalid")
        selection = OcrExecutionSelection.model_validate(arguments["selection"])
        model = self._models.get(selection.model.model_ref)
        engine = self._engines.get(selection.model.model_ref)
        if model is None or selection.model != model.identity():
            return PluginResult(
                "failed",
                "所选模型的部署身份已改变，请使用当前配置重新识别。",
                OCR_RESULT_CONTRACT,
                warnings=("ocr_engine_revision_changed",),
            )
        if engine is None:
            return PluginResult(
                "failed", "所选模型当前不可用。", OCR_RESULT_CONTRACT, warnings=(self._failures[model.model_ref],)
            )
        model.validate_parameters(selection.parameters)
        try:
            document = await engine.recognize(context.resources[0], context, selection)
        except OcrEngineError as error:
            return PluginResult(
                "failed", "识别未完成，请查看失败原因后重试。", OCR_RESULT_CONTRACT, warnings=(error.code,)
            )
        except SafeUpstreamError as error:
            if error.http_status in (401, 403):
                return PluginResult("failed", "OCR 服务拒绝本实例的调用凭据。", OCR_RESULT_CONTRACT,
                                    warnings=("ocr_service_access_denied",))
            code = (
                "ocr_deadline_exceeded"
                if error.reason == SafeUpstreamErrorReason.DEADLINE_EXCEEDED
                else "ocr_engine_failed"
            )
            return PluginResult(
                "failed", "识别服务未完成，请查看失败原因后重试。", OCR_RESULT_CONTRACT, warnings=(code,)
            )
        except TimeoutError:
            return PluginResult(
                "failed", "识别超过本次时限，请明确重试。", OCR_RESULT_CONTRACT, warnings=("ocr_deadline_exceeded",)
            )
        except ModelAdmissionUnavailable:
            return PluginResult(
                "failed", "模型共享资源暂不可用。", OCR_RESULT_CONTRACT, warnings=("ocr_engine_unavailable",)
            )
        except ValueError:
            return PluginResult(
                "failed", "识别服务未返回符合固定合同的结果。", OCR_RESULT_CONTRACT, warnings=("ocr_result_invalid",)
            )
        if selection.recognition != "auto" and not model.uses_vision_transport:
            # 专用引擎一次返回全部块。按请求筛选后由同一批块生成导出文本。
            blocks = tuple(block for block in document.blocks if block.kind == selection.recognition)
            document = replace(document, blocks=blocks, raw_output="\n\n".join(block.text for block in blocks))
        payload: dict[str, Any] = asdict(document)
        value_json = dumps_canonical_json(payload)
        if len(value_json.encode("utf-8")) > PLUGIN_RESULT_MAX_BYTES:
            # 原始输出与结构会重复承载正文；超限时保留可复核原文，明确省略结构而不裁剪数字。
            document = replace(document, blocks=(), positions=(), attributes=(),
                               warnings=(*document.warnings, "structure_omitted_result_limit"))
            value_json = dumps_canonical_json(asdict(document))
        return PluginResult(
            "degraded" if document.warnings else "success",
            "图片识别已完成。",
            OCR_RESULT_CONTRACT,
            value_json=value_json,
            preview_json=dumps_canonical_json(
                {
                    "block_count": len(document.blocks) + len(document.positions) + len(document.attributes),
                    "table_count": sum(block.table is not None for block in document.blocks),
                }
            ),
            warnings=document.warnings,
        )

    async def aclose(self) -> None:
        """管理器排空调用后释放本插件拥有的许可与连接池。"""
        try:
            await self._resources.aclose()
        finally:
            self._closed = True
