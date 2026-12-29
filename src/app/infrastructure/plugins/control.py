"""实例私有 AF_UNIX 插件管理协议；只接受类型明确的非敏感策略，不允许修改部署绑定。"""

from __future__ import annotations

import asyncio
import os
import socket
import stat
import struct
import sys
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from agent_contracts.foundation.image import IMAGE_MAX_PIXELS, image_dimensions
from agent_contracts.foundation.strict_json import canonical_json_bytes, loads_strict_json
from agent_contracts.foundation.visual_index import VISUAL_PIXEL_BYTES, VisualReading
from agent_contracts.plugins.management import (
    PLUGIN_CONTROL_MUTATING_ACTIONS,
    PLUGIN_CONTROL_RESPONSE_MAX_BYTES,
    PLUGIN_MANAGEMENT_SCHEMA,
    PluginControlError,
    PluginProbeOperation,
    PluginTransitionOperation,
    encode_plugin_control_success,
    parse_plugin_operation_id,
)
from agent_contracts.plugins.management import PluginControlRequestAction as ControlAction
from agent_contracts.plugins.models import PluginConfiguration, PluginFailure
from agent_contracts.plugins.runtime_catalog import PluginRuntimeCatalogSnapshot
from app.application.auth.catalog import AuthorizationCatalogProvider
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
    PluginConfigurationInvalid,
    PluginConfigurationUnavailable,
)
from app.application.plugins.manager import PluginManager, PluginOperation, PluginUnavailable
from app.infrastructure.plugins.configuration import (
    PluginConfigurationError,
    PluginDeploymentStore,
    PluginOperationStore,
    atomic_private_json,
    exclusive_private_lock,
    read_private_json,
)
from app.schemas.plugin_configuration import (
    OcrActivationPatch,
    PluginConfigurationRevision,
    PluginConfigurationUpdate,
    PluginProbeDraft,
)
from host_filesystem.path_safety import has_redirect_path_component, normalize_absolute_path
from internal_plugins.ocr.models import OcrPluginConfiguration

# 64 KiB 策略另留 2 KiB 有界身份、修订及 JSON 转义的封装空间。
_MAX_FRAME = 64 * 1024 + 2 * 1024
_SOCKET_NAME = "plugins.sock"
_BINDING_NAME = "plugins-control.json"

__all__ = ["PluginControlServer", "PluginControlClient", "PluginOperationStore",
           "prepare_control_root"]


class _Request(BaseModel):
    """实例身份、管理动作及有界使用策略；路径、凭证和其他字段全部拒绝。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    schema_id: Literal["lyraflockPluginManagement/v3"] = Field(alias="schema")
    instance_id: str = Field(min_length=1, max_length=128)
    action: ControlAction
    plugin_id: str | None = Field(default=None, min_length=1, max_length=96)
    operation_id: Annotated[str, AfterValidator(parse_plugin_operation_id)] | None = None
    expected_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    configuration: PluginConfigurationUpdate | PluginProbeDraft | None = None


class _VisualInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_id: Literal["document-pixels/v1"]
    instance_id: str
    size: int = Field(gt=0, le=VISUAL_PIXEL_BYTES)
    describe: bool
    deadline_ns: str = Field(pattern=r"^[0-9]{1,20}$")


type LibraryReader = Callable[
    [bytes, bool, datetime, Callable[[], Awaitable[bool]]], Coroutine[Any, Any, VisualReading]
]


class PluginControlServer:
    """在实例私有目录绑定一个 Linux socket，操作执行所有权始终留在 manager。"""

    def __init__(self, manager: PluginManager, store: PluginDeploymentStore, *,
                 runtime_root: Path, instance_id: str, operations: PluginOperationStore | None = None,
                 authorization_catalog: AuthorizationCatalogProvider | None = None,
                 storage_generation: str = "", policies: PluginConfigurationService | None = None,
                 runtime_configuration: Callable[[PluginConfigurationRevision], PluginConfiguration] | None = None,
                 visual_reader: LibraryReader | None = None,
                 ) -> None:
        """冻结实例绑定，不在构造阶段创建 socket。"""
        self._manager, self._store, self._instance_id = manager, store, instance_id
        self._authorization_catalog, self._storage_generation = authorization_catalog, storage_generation
        self._root = normalize_absolute_path(runtime_root, field_name="plugin_control_root")
        self._operations = operations or PluginOperationStore(self._root / "plugin-operations")
        self._server: asyncio.AbstractServer | None = None
        self._lock: AbstractContextManager[None] | None = None
        self._socket_identity: os.stat_result | None = None
        self._connections: set[asyncio.Task[None]] = set()
        self._policies, self._runtime_configuration = policies, runtime_configuration
        self._visual_reader = visual_reader

    async def astart(self) -> None:
        """验证私有目录并持锁绑定端点及实例元数据；启动失败后清理资源，清理也失败时保留两个异常。"""
        _require_linux()
        if self._server is not None or self._lock is not None:
            raise PluginControlError("plugin_control_already_started")
        prepare_control_root(self._root)
        lock = exclusive_private_lock(self._root / "plugins-control.lock")
        lock.__enter__()
        self._lock = lock
        path = self._root / _SOCKET_NAME
        try:
            if path.exists():
                metadata = path.stat(follow_symlinks=False)
                if not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != os.geteuid():
                    raise PluginControlError("plugin_control_socket_unsafe")
                # 持有实例内核锁后，残留 socket 不可能属于仍在运行的同一控制服务。
                path.unlink()
            with _socket_address(path) as address:
                self._server = await asyncio.start_unix_server(self._connected, path=address, limit=_MAX_FRAME)
            path.chmod(0o600)
            self._socket_identity = path.stat(follow_symlinks=False)
            atomic_private_json(self._root / _BINDING_NAME, {
                "schema": 1, "instance_id": self._instance_id,
                "configuration_path": str(self._store.path), "owner_uid": os.geteuid(),
            })
        except BaseException as start_error:
            try:
                await self.aclose()
            except BaseException as close_error:
                raise BaseExceptionGroup(
                    "PLUGIN_CONTROL_STARTUP_CLEANUP_FAILED", [start_error, close_error],
                ) from None
            raise

    async def aclose(self) -> None:
        """停止接收并清理连接，已经提交的后台操作不会因客户端断线被撤销。"""
        if self._server is not None:
            self._server.close()
        for task in tuple(self._connections):
            task.cancel()
        if self._connections:
            await asyncio.gather(*tuple(self._connections), return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None
        path = self._root / _SOCKET_NAME
        if self._socket_identity is not None:
            with suppress(FileNotFoundError):
                if os.path.samestat(self._socket_identity, path.stat(follow_symlinks=False)):
                    path.unlink()
            self._socket_identity = None
        if self._lock is not None:
            self._lock.__exit__(None, None, None)
            self._lock = None

    async def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """核验内核 UID 后处理单帧；读写与正常关闭共用截止，取消中止未完成传输。"""
        task = asyncio.current_task()
        if task is not None:
            self._connections.add(task)
        deadline = asyncio.get_running_loop().time() + 10
        closed = False
        try:
            if self._server is None or not self._server.is_serving():
                return
            async with asyncio.timeout_at(deadline) as timer:
                try:
                    if _peer_uid(writer) not in {0, os.geteuid()}:
                        raise PluginControlError("plugin_control_peer_denied")
                    raw = await reader.readline()
                    if not raw.endswith(b"\n") or len(raw) > _MAX_FRAME:
                        raise PluginControlError("plugin_control_frame_invalid")
                    document = loads_strict_json(raw.decode("utf-8"))
                    result: object
                    if isinstance(document, dict) and document.get("schema_id") == "document-pixels/v1":
                        if _peer_uid(writer) != 0 or self._visual_reader is None:
                            raise PluginControlError("plugin_control_peer_denied")
                        frame = _VisualInput.model_validate(document)
                        if frame.instance_id != self._instance_id:
                            raise PluginControlError("plugin_control_instance_mismatch")
                        seconds = min(
                            600.0, (int(frame.deadline_ns) - time.clock_gettime_ns(time.CLOCK_BOOTTIME)) / 1e9
                        )
                        if seconds <= 0:
                            raise TimeoutError
                        timer.reschedule(asyncio.get_running_loop().time() + seconds)
                        pixels = await reader.readexactly(frame.size)
                        image_dimensions(pixels, "image/png", IMAGE_MAX_PIXELS)

                        async def connected() -> bool:
                            return not reader.at_eof() and not writer.is_closing()

                        async with asyncio.TaskGroup() as group:
                            inference = group.create_task(self._visual_reader(
                                pixels, frame.describe, datetime.now(UTC) + timedelta(seconds=seconds), connected))
                            disconnected = group.create_task(reader.read(1))
                            await asyncio.wait((inference, disconnected), return_when=asyncio.FIRST_COMPLETED)
                            if disconnected.done():
                                inference.cancel()
                                return
                            disconnected.cancel()
                        result = asdict(inference.result())
                    else:
                        result = await self.dispatch(document)
                    payload = encode_plugin_control_success(result)
                except Exception as exc:
                    code = (
                        exc.code if isinstance(exc, PluginControlError | PluginConfigurationError | PluginFailure)
                        else "plugin_control_request_failed"
                    )
                    if isinstance(exc, PluginConfigurationConflict):
                        code = "plugin_configuration_conflict"
                    elif isinstance(exc, PluginConfigurationInvalid):
                        code = "plugin_configuration_invalid"
                    elif isinstance(exc, PluginConfigurationUnavailable):
                        code = "plugin_configuration_unavailable"
                    payload = canonical_json_bytes({"ok": False, "error_code": code}) + b"\n"
                writer.write(payload)
                await writer.drain()
                writer.close()
                await writer.wait_closed()
                closed = True
        except OSError:
            pass
        finally:
            try:
                if not closed:
                    writer.transport.abort()
            finally:
                if task is not None:
                    self._connections.discard(task)

    async def dispatch(self, document: object) -> object:
        """内核身份核验后处理请求；持久策略与网页管理共用应用服务。"""
        request = _Request.model_validate(document)
        if request.instance_id != self._instance_id:
            raise PluginControlError("plugin_control_instance_mismatch")
        if request.configuration is not None and request.action not in {"configure", "validate-draft", "probe"}:
            raise PluginControlError("plugin_control_arguments_invalid")
        if request.action == "catalog":
            if any(value is not None for value in (request.plugin_id, request.operation_id, request.expected_revision)):
                raise PluginControlError("plugin_control_arguments_invalid")
            return self._catalog().document()
        if request.action == "operation":
            if request.operation_id is None or request.plugin_id is not None or request.expected_revision is not None:
                raise PluginControlError("plugin_control_arguments_invalid")
            return asdict(self._operation(request.operation_id))
        if request.action == "status":
            if request.operation_id is not None or request.expected_revision is not None:
                raise PluginControlError("plugin_control_arguments_invalid")
            return self._manager.status(request.plugin_id)
        if self._policies is None or self._runtime_configuration is None:
            raise PluginControlError("plugin_configuration_unavailable")
        if request.action in {"validate-draft", "probe"}:
            if request.plugin_id is None or request.configuration is None or request.expected_revision is not None:
                raise PluginControlError("plugin_control_arguments_invalid")
            if request.action == "validate-draft":
                if request.operation_id is not None or not isinstance(request.configuration, PluginConfigurationUpdate):
                    raise PluginControlError("plugin_control_arguments_invalid")
                return (await self._policies.validate_draft(request.plugin_id, request.configuration.configuration,
                    expected_revision=request.configuration.expected_revision)).model_dump(mode="json")
            if request.operation_id is None or not isinstance(request.configuration, PluginProbeDraft):
                raise PluginControlError("plugin_control_arguments_invalid")
            return asdict(await self._policies.submit_probe(request.plugin_id, request.configuration.configuration,
                expected_revision=request.configuration.expected_revision, operation_id=request.operation_id,
                requested_by="operator_cli"))
        if request.action in {"configuration", "configure"}:
            if request.plugin_id is None or request.expected_revision is not None:
                raise PluginControlError("plugin_control_arguments_invalid")
            if request.action == "configuration":
                if request.operation_id is not None:
                    raise PluginControlError("plugin_control_arguments_invalid")
                return (await self._policies.current(request.plugin_id)).model_dump(mode="json")
            if not isinstance(request.configuration, PluginConfigurationUpdate):
                raise PluginControlError("plugin_control_arguments_invalid")
            return (await self._policies.update(request.plugin_id, request.configuration.configuration,
                expected_revision=request.configuration.expected_revision, modified_by="operator_cli",
                operation_id=request.operation_id)).model_dump(mode="json")
        if request.action in {"list", "validate"}:
            if request.operation_id is not None or request.expected_revision is not None:
                raise PluginControlError("plugin_control_arguments_invalid")
            bindings = self._store.load() if request.plugin_id is None else (self._store.get(request.plugin_id),)
            result = []
            for binding in bindings:
                policy = await self._policies.current(binding.plugin_id)
                configuration = self._runtime_configuration(policy)
                if request.action == "validate":
                    self._manager.validate(configuration)
                result.append({"plugin_id": binding.plugin_id, "implementation_ref": binding.implementation_ref,
                               "enabled": policy.configuration.enabled, "policy_revision": policy.revision,
                               "desired_revision": configuration.revision})
            return result
        if request.plugin_id is None or request.operation_id is None or request.expected_revision is None:
            raise PluginControlError("plugin_control_arguments_invalid")
        if request.action == "refresh":
            return await self._policies.refresh_current(request.plugin_id,
                refresh=lambda current: self._dispatch_current_action(request, current))
        return await self._dispatch_current_action(request, await self._policies.current(request.plugin_id))

    async def _dispatch_current_action(self, request: _Request, current: PluginConfigurationRevision) -> object:
        """按已核参数和同一次策略读取判定回执、修订与期望状态，再提交对应动作。"""
        assert self._runtime_configuration is not None and self._policies is not None
        assert request.plugin_id is not None and request.operation_id is not None
        configuration = self._runtime_configuration(current)
        try:
            previous = self._operation(request.operation_id)
        except PluginControlError as error:
            if error.code != "plugin_operation_unknown":
                raise
        else:
            if (previous.plugin_id, previous.action) != (
                request.plugin_id,
                request.action,
            ) or previous.desired_revision != replace(configuration, enabled=request.action != "disable").revision:
                raise PluginControlError("plugin_operation_conflict")
            return asdict(previous)
        if configuration.revision != request.expected_revision:
            raise PluginControlError("plugin_configuration_conflict")
        if request.action == "refresh":
            if not configuration.enabled:
                raise PluginControlError("plugin_desired_state_mismatch")
            return asdict(self._manager.submit("refresh", configuration, operation_id=request.operation_id))
        if request.action not in {"enable", "disable"}:
            raise PluginControlError("plugin_control_arguments_invalid")
        saved = await self._policies.update(request.plugin_id,
            OcrActivationPatch(enabled=request.action == "enable")
            if isinstance(current.configuration, OcrPluginConfiguration)
            else current.configuration.model_copy(update={"enabled": request.action == "enable"}),
            expected_revision=current.revision, modified_by="operator_cli", operation_id=request.operation_id)
        if saved.application_status == "not_requested":
            saved = await self._policies.apply_current(request.plugin_id,
                expected_revision=saved.revision, operation_id=request.operation_id)
        if saved.application_status != "submitted":
            return saved.model_dump(mode="json")
        return asdict(self._operation(request.operation_id))

    def _catalog(self) -> PluginRuntimeCatalogSnapshot:
        """在同一同步派发中冻结实际目录与授权；资源转换期间拒绝生成诊断证明。"""
        if self._authorization_catalog is None:
            raise PluginControlError("plugin_catalog_unavailable")
        states = self._manager.status()
        if any(item["state"] in {"starting", "draining"} or item["cleanup_pending"] or item["management_pending"]
               for item in states):
            raise PluginControlError("plugin_catalog_changing")
        authorization = self._authorization_catalog()
        return PluginRuntimeCatalogSnapshot(self._instance_id, self._storage_generation,
            authorization.tool_catalog_version, authorization.tool_catalog_hash,
            authorization.supported_tool_refs, authorization.required_scope_refs,
            tuple(sorted(self._manager.snapshot(), key=lambda item: item.spec.tool_ref)),
            self._manager.configuration_revisions())

    def _operation(self, operation_id: str) -> PluginOperation | PluginTransitionOperation | PluginProbeOperation:
        """优先返回本进程实时回执，再只读查询持久的在线或维护操作。"""
        try:
            return self._manager.operation(operation_id)
        except PluginUnavailable:
            operation = self._operations.load(operation_id)
            if not isinstance(operation, (PluginOperation, PluginTransitionOperation, PluginProbeOperation)):
                raise PluginControlError("plugin_operation_unknown") from None
            return operation


class PluginControlClient:
    """仅通过选中实例的既有绑定文件连接控制服务，不接受配置路径或网络 URL。"""

    def __init__(self, runtime_root: Path, expected_instance_id: str, configuration_path: Path) -> None:
        """保存 CLI 已绑定实例的精确私有目录。"""
        self.runtime_root = normalize_absolute_path(runtime_root, field_name="plugin_control_root")
        self.instance_id = expected_instance_id
        self.configuration_path = normalize_absolute_path(configuration_path, field_name="plugin_configuration_path")

    def _binding(self) -> dict[str, object]:
        """验证本地元数据的类型、实例身份与所有者，不猜测其他实例。"""
        _require_linux()
        _validate_control_directory(self.runtime_root)
        binding = read_private_json(self.runtime_root / _BINDING_NAME)
        if not isinstance(binding, dict) or set(binding) != {
            "schema", "instance_id", "configuration_path", "owner_uid",
        } or type(binding["schema"]) is not int or binding["schema"] != 1:
            raise PluginControlError("plugin_control_binding_invalid")
        if binding["instance_id"] != self.instance_id or type(binding["owner_uid"]) is not int:
            raise PluginControlError("plugin_control_instance_mismatch")
        if binding["configuration_path"] != str(self.configuration_path):
            raise PluginControlError("plugin_control_configuration_mismatch")
        if binding["owner_uid"] != self.runtime_root.stat(follow_symlinks=False).st_uid:
            raise PluginControlError("plugin_control_binding_invalid")
        return binding

    async def request(self, action: ControlAction, *, plugin_id: str | None = None,
                      operation_id: str | None = None, expected_revision: str | None = None,
                      configuration: PluginConfigurationUpdate | PluginProbeDraft | None = None) -> object:
        """一帧提交或查询；发送后失联保持未知，配置核对当前修订，资源操作按原 ID 查询。"""
        binding = self._binding()
        request = _Request(schema=PLUGIN_MANAGEMENT_SCHEMA, instance_id=self.instance_id,
                           action=action, plugin_id=plugin_id,
                           operation_id=operation_id, expected_revision=expected_revision, configuration=configuration)
        payload = request.model_dump_json(exclude_none=True, by_alias=True).encode("utf-8") + b"\n"
        if len(payload) > _MAX_FRAME:
            raise PluginControlError("plugin_control_frame_invalid")
        return await self._exchange(binding, payload, None, 10, action in PLUGIN_CONTROL_MUTATING_ACTIONS)

    async def recognize(self, pixels: bytes, *, describe: bool, deadline_ns: int) -> VisualReading:
        """以调用方截止时间约束私有图片识别请求，并按视觉结果合同解析响应。"""
        binding = self._binding()
        header = _VisualInput(schema_id="document-pixels/v1", instance_id=self.instance_id, size=len(pixels),
                              describe=describe, deadline_ns=str(deadline_ns))
        seconds = min(600.0, (deadline_ns - time.clock_gettime_ns(time.CLOCK_BOOTTIME)) / 1e9)
        if seconds <= 0:
            raise TimeoutError
        value = await self._exchange(binding, header.model_dump_json().encode() + b"\n", pixels, seconds, False)
        return VisualReading.from_object(value)

    async def _exchange(self, binding: dict[str, object], payload: bytes, pixels: bytes | None,
                        seconds: float, mutating: bool) -> object:
        path = self.runtime_root / _SOCKET_NAME
        metadata = path.stat(follow_symlinks=False)
        if (not stat.S_ISSOCK(metadata.st_mode) or metadata.st_mode & 0o077
                or metadata.st_uid != binding["owner_uid"]):
            raise PluginControlError("plugin_control_socket_unsafe")
        deadline = asyncio.get_running_loop().time() + seconds
        writer: asyncio.StreamWriter | None = None
        dispatched = False
        cancelled = False
        try:
            async with asyncio.timeout_at(deadline):
                with _socket_address(path) as address:
                    reader, writer = await asyncio.open_unix_connection(
                        address, limit=PLUGIN_CONTROL_RESPONSE_MAX_BYTES)
                if _peer_uid(writer) != binding["owner_uid"]:
                    raise PluginControlError("plugin_control_peer_denied")
                try:
                    dispatched = True
                    writer.write(payload)
                    if pixels is not None:
                        writer.write(pixels)
                    await writer.drain()
                    raw = await reader.readline()
                    if not raw.endswith(b"\n") or len(raw) > PLUGIN_CONTROL_RESPONSE_MAX_BYTES:
                        raise PluginControlError("plugin_control_frame_invalid")
                    response = loads_strict_json(raw.decode("utf-8"))
                    if not isinstance(response, dict) or type(response.get("ok")) is not bool:
                        raise PluginControlError("plugin_control_response_invalid")
                except (OSError, ValueError, PluginControlError) as exc:
                    if mutating:
                        raise PluginControlError("plugin_control_outcome_unknown") from exc
                    raise
                if response["ok"] is not True:
                    code = response.get("error_code")
                    raise PluginControlError(code if isinstance(code, str) else "plugin_control_request_failed")
                return response.get("result")
        except asyncio.CancelledError:
            cancelled = True
            raise
        except TimeoutError as error:
            code = ("plugin_control_outcome_unknown" if dispatched and mutating
                    else "plugin_control_unavailable")
            raise PluginControlError(code) from error
        finally:
            if writer is not None:
                with suppress(OSError):
                    writer.close()
                    if not cancelled:
                        async with asyncio.timeout_at(deadline):
                            await writer.wait_closed()


def _require_linux() -> None:
    """当前实例管理支持 Linux SO_PEERCRED，不降级到不验证身份的端点。"""
    if sys.platform != "linux":
        raise PluginControlError("plugin_control_platform_unsupported")


def _validate_control_directory(path: Path) -> None:
    """控制目录必须为真实私有目录；root 只能操作已经绑定的受管属主目录。"""
    if has_redirect_path_component(path):
        raise PluginControlError("plugin_control_path_unsafe")
    metadata = path.stat(follow_symlinks=False)
    if (not stat.S_ISDIR(metadata.st_mode) or metadata.st_mode & 0o077
            or os.geteuid() not in {0, metadata.st_uid}):
        raise PluginControlError("plugin_control_directory_unsafe")


def _peer_uid(writer: asyncio.StreamWriter) -> int:
    """从内核读取对端 UID，绝不使用请求自报身份。"""
    connection = writer.get_extra_info("socket")
    if connection is None:
        raise PluginControlError("plugin_control_peer_unavailable")
    _pid, uid, _gid = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    return int(uid)


def prepare_control_root(path: Path) -> None:
    """在 manager 首次持久化操作前创建私有叶目录，不提前绑定管理 socket。"""
    _require_linux()
    if has_redirect_path_component(path):
        raise PluginControlError("plugin_control_path_unsafe")
    path.mkdir(mode=0o700, parents=False, exist_ok=True)
    _validate_control_directory(path)


@contextmanager
def _socket_address(path: Path) -> Iterator[str]:
    """持有父目录 FD 直到连接或绑定完成，避免完整实例路径超过 AF_UNIX 地址上限。"""
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        yield f"/proc/self/fd/{descriptor}/{path.name}"
    finally:
        os.close(descriptor)
