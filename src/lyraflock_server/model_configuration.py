"""在已选实例内执行模型配置用例；不启动模型客户端或重新加载应用服务。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.model_configuration import (
    MODEL_CONFIGURATION_ACTIONS,
    MODEL_CONFIGURATION_MAX_REQUEST_BYTES,
    MODEL_CONFIGURATION_MAX_REVISION,
    MODEL_CONFIGURATION_SCHEMA,
)
from app.application.model_configuration.service import (
    ModelConfigurationConflict,
    ModelConfigurationInvalid,
    ModelConfigurationService,
    ModelConfigurationUnavailable,
)
from app.application.storage_errors import StorageCommitOutcomeUnknown, StorageUnavailableError
from app.composition.model_profiles import open_instance_model_configuration
from app.composition.paths import freeze_runtime_local_paths
from app.schemas.model_configuration import ModelActivation, ModelConfigurationRestore, ModelConfigurationUpdate
from app.settings.loader import load_runtime_settings
from app.settings.models import Settings


async def manage_model_configuration(
    action: str, runtime_root: Path, payload: str = "{}", *,
    open_models: Callable[[Settings], AbstractAsyncContextManager[ModelConfigurationService]]
    | None = None,
) -> dict[str, object]:
    """在选定实例执行模型管理请求，保存和恢复修订时记录 operator_cli。"""
    if action not in MODEL_CONFIGURATION_ACTIONS:
        raise ValueError("模型管理请求无效")
    document: dict[str, object] = {"schema": MODEL_CONFIGURATION_SCHEMA, "action": action}
    request: ModelConfigurationUpdate | ModelConfigurationRestore | ModelActivation | int | None
    try:
        if len(payload.encode()) > MODEL_CONFIGURATION_MAX_REQUEST_BYTES:
            raise ValueError("模型管理请求过大")
        value = loads_strict_json(payload)
        if not isinstance(value, dict):
            raise ValueError("模型请求须为对象")
        ref: str | None = None
        if action not in {"list", "prepare"}:
            target = value.pop("model_ref", None)
            if not isinstance(target, str) or not target:
                raise ValueError("缺少模型引用")
            ref = target
        if action == "activate":
            request = ModelActivation.model_validate(value)
        elif action == "update":
            request = ModelConfigurationUpdate.model_validate(value)
        elif action == "restore":
            request = ModelConfigurationRestore.model_validate(value)
        else:
            if value.keys() - ({"before"} if action == "history" else set()):
                raise ValueError("模型查询参数无效")
            before = value.get("before")
            if before is not None and (type(before) is not int or not 1 <= before <= MODEL_CONFIGURATION_MAX_REVISION):
                raise ValueError("模型历史修订无效")
            request = before
    except ValueError:
        return {**document, "exit_code": 1, "error_code": "model_configuration_invalid"}
    settings = freeze_runtime_local_paths(
        load_runtime_settings(application_root=runtime_root),
        application_root=runtime_root,
    )
    try:
        async with (open_models or open_instance_model_configuration)(settings) as service:
            result: object
            if ref is None:
                directory = await service.prepare() if action == "prepare" else await service.directory()
                result = directory.model_dump(mode="json")
            elif isinstance(request, ModelActivation):
                result = (await service.activate(ref, request.expected_model_ref)).model_dump(mode="json")
            elif isinstance(request, ModelConfigurationUpdate):
                result = (await service.update(
                    ref, request.configuration, expected_revision=request.expected_revision, modified_by="operator_cli",
                )).model_dump(mode="json")
            elif isinstance(request, ModelConfigurationRestore):
                result = (
                    await service.restore(
                        ref,
                        request.target_revision,
                        expected_revision=request.expected_revision,
                        modified_by="operator_cli",
                    )
                ).model_dump(mode="json")
            elif action == "history":
                result = [item.model_dump(mode="json") for item in await service.history(ref, before=request)]
            else:
                result = (await service.current(ref)).model_dump(mode="json")
            return {**document, "exit_code": 0, "result": result}
    except ModelConfigurationConflict:
        return {**document, "exit_code": 1, "error_code": "model_configuration_conflict"}
    except StorageCommitOutcomeUnknown:
        return {**document, "exit_code": 2, "error_code": "model_configuration_outcome_unknown"}
    except (ModelConfigurationUnavailable, StorageUnavailableError):
        return {**document, "exit_code": 2, "error_code": "model_configuration_unavailable"}
    except ModelConfigurationInvalid:
        return {**document, "exit_code": 1, "error_code": "model_configuration_invalid"}
