"""OCR 两类管理操作共用权威修订，字段所有权在 HTTP 与 CLI 之外仍有效。"""

import asyncio
import json

import pytest
from pydantic import ValidationError

from agent_contracts.plugins.models import document_digest
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
    PluginConfigurationInvalid,
    PluginConfigurationNotFound,
    PluginConfigurationUnavailable,
)
from app.infrastructure.plugins.policies import _revision
from app.schemas.plugin_configuration import (
    OcrActivationPatch,
    OcrModelPolicyPatch,
    PluginActivationConfiguration,
    PluginConfigurationUpdate,
)
from internal_plugins.ocr.models import NativeOcrParameters, OcrModelPolicy, OcrPluginConfiguration
from scripts.operations.runtime.plugin_management import configuration_candidate
from tests.plugin_test_support import MemoryPluginPolicies


def _policy() -> OcrPluginConfiguration:
    """两个可区分的模型让启停后的模型选择与参数保留可以直接核对。"""
    return OcrPluginConfiguration(default_model="primary", models=(
        OcrModelPolicy(model_ref="primary", parameters=NativeOcrParameters(max_new_tokens=1024)),
        OcrModelPolicy(model_ref="secondary", parameters=NativeOcrParameters(max_new_tokens=2048)),
    ))


@pytest.mark.parametrize("activation_first", [True, False])
def test_ocr_edits_share_cas_and_preserve_the_other_field_group(activation_first: bool) -> None:
    """过期的启停和模型草稿都冲突；读取新修订后仅更新自己拥有的字段。"""
    async def scenario() -> None:
        original = _policy()
        memory = MemoryPluginPolicies({"ocr": original})
        validated: list[object] = []
        service = PluginConfigurationService(memory, validate=lambda _, policy: validated.append(policy))
        activation = OcrActivationPatch(enabled=False)
        models = OcrModelPolicyPatch(default_model="secondary", models=original.models)
        first, second = (activation, models) if activation_first else (models, activation)
        receipt = await service.update("ocr", first, expected_revision=1, modified_by="first")
        with pytest.raises(PluginConfigurationConflict):
            await service.update("ocr", second, expected_revision=1, modified_by="stale")
        assert len(memory.history) == 2 and len(validated) == 1
        final = await service.update("ocr", second, expected_revision=receipt.revision, modified_by="second")
        assert final.revision == 3 and isinstance(final.configuration, OcrPluginConfiguration)
        assert not final.configuration.enabled and final.configuration.default_model == "secondary"
        assert final.configuration.models == original.models
        assert memory.history[0].configuration == original
        draft = await service.validate_draft("ocr", activation, expected_revision=3)
        assert draft.configuration_digest == document_digest(final.configuration.model_dump(mode="json"))
        assert len(memory.history) == 3
    asyncio.run(scenario())


def test_ocr_patch_requires_an_existing_ocr_policy_and_valid_complete_models() -> None:
    """补丁不创建默认策略，不更换插件种类，也不绕过默认模型的完整策略约束。"""
    async def scenario() -> None:
        original = _policy()
        memory = MemoryPluginPolicies({"other": PluginActivationConfiguration(enabled=True)})
        service = PluginConfigurationService(memory)
        with pytest.raises(PluginConfigurationNotFound):
            await service.update("ocr", OcrActivationPatch(enabled=False), expected_revision=1, modified_by="fixture")
        with pytest.raises(PluginConfigurationInvalid):
            await service.update("other", OcrActivationPatch(enabled=False), expected_revision=1, modified_by="fixture")
        memory = MemoryPluginPolicies({"ocr": original})
        service = PluginConfigurationService(memory)
        invalid = OcrModelPolicyPatch(default_model="absent", models=original.models)
        with pytest.raises(PluginConfigurationInvalid):
            await service.update("ocr", invalid, expected_revision=1, modified_by="fixture")
        assert len(memory.history) == 1
        assert await service.current("ocr") == memory.history[0]
    asyncio.run(scenario())


def test_online_ocr_contract_excludes_full_policy_and_cross_owned_fields() -> None:
    """完整对象仍可持久化，在线及 CLI 请求只能提交受限字段组。"""
    original = _policy()
    activation = OcrActivationPatch(enabled=False)
    models = OcrModelPolicyPatch(default_model="secondary", models=original.models)
    for patch in (activation, models):
        body = PluginConfigurationUpdate(expected_revision=7, configuration=patch)
        assert configuration_candidate("configure", body.model_dump_json()) == body
        assert configuration_candidate("validate-draft", body.model_dump_json()) == body
    for invalid in (
        original.model_dump(mode="json"),
        {**activation.model_dump(mode="json"), "default_model": "primary"},
        {**models.model_dump(mode="json"), "enabled": True},
    ):
        with pytest.raises(ValidationError):
            PluginConfigurationUpdate.model_validate({"expected_revision": 7, "configuration": invalid})


@pytest.mark.parametrize(("adapter", "field"), [
    ("unlimited", "timeout_seconds"), ("vision_chat", "timeout_seconds"),
    ("vision_chat", "temperature"), ("vision_chat", "top_p"),
])
def test_ocr_numeric_parameters_reject_non_numeric_wire_values(adapter: str, field: str) -> None:
    """嵌套模型参数接受 JSON 整数和小数，拒绝把布尔值及字符串转换为调用预算或采样参数。"""
    def body(value: object) -> dict[str, object]:
        return {"expected_revision": 1, "configuration": {
            "kind": "ocr_models", "default_model": "primary",
            "models": [{"model_ref": "primary", "parameters": {"adapter": adapter, field: value}}],
        }}

    for value in (True, "0.5"):
        with pytest.raises(ValidationError):
            PluginConfigurationUpdate.model_validate(body(value))
    for number in (1, 0.5):
        candidate = PluginConfigurationUpdate.model_validate(body(number))
        assert isinstance(candidate.configuration, OcrModelPolicyPatch)
        assert candidate.configuration.models[0].parameters.model_dump()[field] == number


def test_ocr_fixed_page_limit_preserves_request_and_stored_integer_type() -> None:
    """固定零值在请求和完整策略读取中均保持整数，不能用布尔等价比较掩盖损坏快照。"""
    original = _policy()
    row = {"plugin_id": "ocr", "revision": 1, "configuration_json": original.model_dump_json(),
           "created_at": 0, "modified_by": "fixture"}
    assert _revision(row).configuration == original
    assert NativeOcrParameters.model_validate({"max_page_tokens": 0}) == NativeOcrParameters()
    for value in (False, 0.0, "0", 1):
        document = original.model_dump(mode="json")
        document["models"][0]["parameters"]["max_page_tokens"] = value
        with pytest.raises(PluginConfigurationUnavailable):
            _revision({**row, "configuration_json": json.dumps(document)})
        with pytest.raises(ValidationError):
            PluginConfigurationUpdate.model_validate({"expected_revision": 1, "configuration": {
                "kind": "ocr_models", "default_model": document["default_model"], "models": document["models"],
            }})
