"""实例级单图识别，共用现有部署、策略修订和模型容量。"""

from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from time import monotonic
from uuid import uuid4

from pydantic import TypeAdapter

from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json
from agent_contracts.foundation.visual_index import (
    VISUAL_BLOCK_MAX_CHARACTERS,
    VISUAL_FRAME_BYTES,
    VISUAL_MAX_BLOCKS,
    VisualAttribute,
    VisualPosition,
    VisualReading,
    VisualText,
)
from agent_contracts.plugins.models import PluginBinaryResource, PluginCallContext, PluginToolContribution
from agent_contracts.plugins.ocr import OCR_RESULT_CONTRACT, OcrDocument
from agent_contracts.runtime.native_model import read_json_object
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationUnavailable,
)
from app.application.plugins.manager import PluginManager, PluginUnavailable
from app.schemas.plugin_configuration import PluginConfigurationRevision
from internal_plugins.ocr.models import OcrExecutionSelection, OcrPluginConfiguration, OcrRuntimeCatalog

_OCR_DOCUMENT = TypeAdapter(OcrDocument)
_EVIDENCE_MAX_BYTES = VISUAL_FRAME_BYTES - 4608


@dataclass(frozen=True, slots=True)
class ImageRecognition:
    """单次识别结果。视觉能力缺失与派发后的识别失败分开记录。"""

    blocks: tuple[VisualText, ...] = ()
    limitations: tuple[str, ...] = ()
    completed: bool = False
    vision_unavailable: bool = False
    positions: tuple[VisualPosition, ...] = ()
    attributes: tuple[VisualAttribute, ...] = ()


def _temporarily_offline(bindings: tuple[PluginToolContribution, ...]) -> bool:
    """只有全部引擎暂不可达时才允许自动重探，保留部分可用的引擎和凭据拒绝状态。"""
    if len(bindings) != 1:
        return False
    binding, = bindings
    if (binding.spec.tool_ref != "ocr.recognize" or binding.model_callable
            or binding.result_contract_ref != OCR_RESULT_CONTRACT):
        return False
    catalog = OcrRuntimeCatalog.model_validate(read_json_object(binding.binding_identity))
    return set(catalog.availability.values()) == {"ocr_engine_unavailable"}


async def current_ocr_configuration(
    plugins: PluginManager, policies: PluginConfigurationService, *,
    authorize: Callable[[], Awaitable[bool]] | None = None,
) -> PluginConfigurationRevision:
    """从已启用的当前策略选择图片能力，重探后再次核对策略修订。"""
    current = await policies.current("ocr")
    policy = current.configuration
    if (isinstance(policy, OcrPluginConfiguration) and policy.enabled and any(p.enabled for p in policy.models)
            and await plugins.retry_idle_runtime("ocr", _temporarily_offline, authorize=authorize)):
        return await policies.current("ocr")
    return current


class InstanceImageReader:
    """按实例部署与当前配置选择 OCR 或视觉模型，并沿用调用期限和授权检查。"""

    def __init__(self, plugins: PluginManager | None, policy: PluginConfigurationService | None) -> None:
        self._plugins, self._policy = plugins, policy

    async def library(
        self, content: bytes, describe: bool, deadline: datetime, authorize: Callable[[], Awaitable[bool]]
    ) -> VisualReading:
        """逐字识别扫描页，独立图片和图表另外提取可见内容用于检索。"""
        ref = "library_" + uuid4().hex
        ocr = await self.read(ref, "image/png", content, None, deadline, authorize)
        if not describe or (len(ocr.blocks) == VISUAL_MAX_BLOCKS and not ocr.completed):
            return VisualReading(complete=bool(ocr.blocks) and ocr.completed, blocks=ocr.blocks)
        visual = await self.read(
            ref,
            "image/png",
            content,
            "只描述画面中能核对的主体、图表标题、轴、图例和趋势。无法辨认的内容留空，不推测事实。",
            deadline,
            authorize,
        )
        complete = ocr.completed and visual.completed
        if not visual.blocks:
            return VisualReading(complete=bool(ocr.blocks) and complete, blocks=ocr.blocks)
        blocks = list(ocr.blocks)
        size = sum(len(canonical_json_bytes(asdict(block))) + 1 for block in blocks)
        for block in visual.blocks:
            size += len(canonical_json_bytes(asdict(block))) + 1
            if len(blocks) == VISUAL_MAX_BLOCKS or size > _EVIDENCE_MAX_BYTES:
                return VisualReading(blocks=tuple(blocks))
            blocks.append(block)
        return VisualReading(complete=complete, blocks=tuple(blocks))

    async def read(
        self,
        ref: str,
        media_type: str,
        content: bytes,
        question: str | None,
        deadline: datetime,
        authorize: Callable[[], Awaitable[bool]],
    ) -> ImageRecognition:
        """按当前策略选择识别模型，在权限与期限内取得有界证据，并说明不可用或未完整读取的原因。"""
        if self._plugins is None or self._policy is None:
            return ImageRecognition(limitations=("当前实例没有可用的图片识别服务。",),
                                    vision_unavailable=bool(question))
        try:
            current = await current_ocr_configuration(self._plugins, self._policy, authorize=authorize)
        except (PluginConfigurationUnavailable, PluginUnavailable):
            return ImageRecognition(limitations=("图片识别配置暂不可用，已读取的正文仍可核对。",))
        policy = current.configuration
        if not isinstance(policy, OcrPluginConfiguration) or not policy.enabled:
            return ImageRecognition(limitations=("实例尚未启用图片识别。",), vision_unavailable=bool(question))
        binding = next(
            (
                item
                for item in self._plugins.snapshot()
                if item.spec.tool_ref == "ocr.recognize"
                and not item.model_callable
                and item.result_contract_ref == OCR_RESULT_CONTRACT
            ),
            None,
        )
        if binding is None:
            return ImageRecognition(limitations=("OCR 服务未就绪，原图仍可回看。",),
                                    vision_unavailable=bool(question))
        catalog = OcrRuntimeCatalog.model_validate(read_json_object(binding.binding_identity))
        deployed = {m.model_ref: m for m in catalog.models if catalog.availability[m.model_ref] == "ready"}
        choices = [
            p
            for p in policy.models
            if p.enabled and p.model_ref in deployed
            and deployed[p.model_ref].capabilities.supports("auto", question=bool(question))
        ]
        if not choices:
            return ImageRecognition(
                limitations=("当前没有可用的视觉模型。" if question else "当前没有可用的 OCR 模型。",),
                vision_unavailable=bool(question),
            )
        selected = min(
            choices,
            key=lambda p: (
                not question and not deployed[p.model_ref].capabilities.text,
                policy.default_model != p.model_ref,
            ),
        )
        choice = OcrExecutionSelection(
            configuration_revision=current.revision,
            model=deployed[selected.model_ref],
            mode=selected.default_mode,
            parameters=selected.parameters,
            visual_question=question,
        )
        seconds = min((deadline - datetime.now(UTC)).total_seconds(), choice.parameters.timeout_seconds)
        if seconds <= 0 or not await authorize():
            return ImageRecognition(limitations=("图片读取期限或权限已变化。",))
        call = "visual_" + uuid4().hex
        context = PluginCallContext(
            call, call, monotonic() + seconds, (PluginBinaryResource(ref, media_type, content),)
        )
        try:
            result = await self._plugins.invoke(
                binding,
                dumps_canonical_json({"resource_ref": ref, "selection": choice.model_dump(mode="json")}),
                context,
                authorize=authorize,
            )
        except PluginUnavailable:
            return ImageRecognition(limitations=("识别服务暂不可用，可以重试当前图片。",))
        if result.value_json is None or result.status not in {"success", "degraded"}:
            return ImageRecognition(limitations=("未取得可核验的识别结果。",))
        document = _OCR_DOCUMENT.validate_json(result.value_json)
        blocks: list[VisualText] = []
        size = 0
        characters = 0
        fields = document.attributes if question else ()
        for block in fields if question else document.blocks:
            if not block.text.strip():
                continue
            characters += len(block.text)
            if characters > 24_000 or len(block.text) > VISUAL_BLOCK_MAX_CHARACTERS or len(blocks) == VISUAL_MAX_BLOCKS:
                return ImageRecognition(tuple(blocks), ("本页证据容量不足，部分内容未读。",),
                                        attributes=fields[:len(blocks)])
            evidence = VisualText(
                method="visual" if question else "ocr",
                model_ref=selected.model_ref,
                revision=current.revision,
                deployment=choice.model.deployment_revision,
                text=block.text,
                bbox=block.bbox,
            )
            size += len(canonical_json_bytes(asdict(evidence)))
            if size > _EVIDENCE_MAX_BYTES:
                return ImageRecognition(tuple(blocks), ("本页证据容量不足，部分内容未读。",),
                                        attributes=fields[:len(blocks)])
            blocks.append(evidence)
        positions = document.positions if question else ()
        if size + sum(len(canonical_json_bytes(asdict(p))) for p in positions) > _EVIDENCE_MAX_BYTES:
            return ImageRecognition(tuple(blocks), ("本页证据容量不足，位置关系未核实。",),
                                    attributes=fields)
        notes = []
        if "visual_position_unavailable" in document.warnings:
            notes.append("对象的定位缺失、冲突或相互重叠，部分位置关系无法核实。")
        if "visual_text_unverified" in document.warnings:
            notes.append("标签文字未经原文识别，不能据此判断位置。需要核对文字时请读取 OCR 原文。")
        if (set(document.warnings) - {"visual_position_unavailable", "visual_text_unverified"}
                or not (blocks or positions) and not notes):
            notes.append("原图部分区域未可靠识别。")
        return ImageRecognition(tuple(blocks), tuple(notes), completed=result.status == "success" and not notes,
                                positions=positions, attributes=fields)
