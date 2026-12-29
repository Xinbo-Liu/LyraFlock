"""在 kbctl 容器内经唯一 one-shot broker 启动资料处理/索引构建父工作。"""

from __future__ import annotations

import asyncio
import hmac
import os
from collections.abc import Mapping
from contextlib import suppress
from typing import TYPE_CHECKING

if TYPE_CHECKING or os.name == "posix":
    import fcntl

from knowledge_base.adapters.execution.linux_launcher import (
    PosixLauncherContextReaderV1,
    PosixOneShotBrokerClientTransportV1,
)
from knowledge_base.adapters.execution.one_shot_runtime import (
    parse_one_shot_preflight_result_v1,
    validate_one_shot_launch_result_v1,
)
from knowledge_base.domain.build.build_broker import (
    ImportBuildIdentityContextBindingV1,
    ImportBuildOperationKindV1,
    ImportBuildWorkerInputV1,
    ImportPackageIdentityContextBindingV1,
    KnowledgeBuildIdentityContextBindingV1,
)
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherContractError,
    LocalLauncherFailure,
    OneShotBrokerActionV1,
    OneShotBrokerRequestV1,
    OneShotDirectTaskTypeV1,
    OneShotDispatchModeV1,
    parse_launcher_context_v1,
)
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1
from knowledge_base.domain.governance.control import KnowledgeVersionBuildProcessingRequestV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.ports.local_launcher import OneShotBrokerClientTransportPort

__all__ = ["PosixImportBuildDispatchV1", "PosixBuildControlBrokerV1"]


class PosixBuildControlBrokerV1:
    """身份复核与唤醒确认共用当前 invocation 的唯一连接和序号，由处理入口关闭。"""

    def __init__(
        self, *, reader: PosixLauncherContextReaderV1 | None = None,
        transport: OneShotBrokerClientTransportPort | None = None,
    ) -> None:
        self._reader = PosixLauncherContextReaderV1() if reader is None else reader
        self._transport = PosixOneShotBrokerClientTransportV1() if transport is None else transport
        self._sequence = 1

    async def resolve(self, *, operation_ref: str, request_digest: str) -> ManagementAccessContextV1 | None:
        """沿当前认证通道读取原主体的权限交集，交由共享核心核验原操作。"""
        result = await self._read_result(
            OneShotBrokerActionV1.RESOLVE_OPERATION_AUTHORITY,
            {"operation_ref": operation_ref, "request_digest": request_digest},
        )
        if set(result) != {"authority"}:
            raise LocalLauncherFailure("broker_operation_authority_response_invalid")
        try:
            return None if result["authority"] is None else ManagementAccessContextV1.from_object(result["authority"])
        except ValueError as error:
            raise LocalLauncherFailure("broker_operation_authority_response_invalid") from error

    def close(self) -> None:
        """成功、失权清理或暂时故障退出时均结束这次唯一连接。"""
        self._transport.close()

    async def acknowledge(self, *, operation_ref: str, operation_state: str) -> None:
        """ACK 无标记时幂等；在途状态无法构造合法请求。"""

        await self._exchange(
            OneShotBrokerActionV1.ACK_BUILD_WAKE,
            {"operation_ref": operation_ref, "operation_state": operation_state},
            {"acknowledged": True},
        )

    async def defer(self, *, operation_ref: str) -> None:
        """仅反馈本次构建处理已核对的在途结果。"""

        await self._exchange(
            OneShotBrokerActionV1.DEFER_BUILD_WAKE,
            {"operation_ref": operation_ref},
            {"deferred": True},
        )

    async def _exchange(
        self, action: OneShotBrokerActionV1, arguments: dict[str, str], expected: dict[str, bool],
    ) -> None:
        """已核验的反馈使用同一连接的下一个严格递增请求。"""

        result = await self._read_result(action, arguments)
        if result != expected:
            raise LocalLauncherFailure("broker_build_wake_feedback_invalid")

    async def _read_result(
        self, action: OneShotBrokerActionV1, arguments: dict[str, str],
    ) -> Mapping[str, object]:
        """无描述符的控制请求不重连；异常交由处理入口关闭整个连接。"""
        context = parse_launcher_context_v1(self._reader.read_context())
        request = OneShotBrokerRequestV1(
            launcher_invocation_ref=context.invocation_ref, sequence=self._sequence,
            action_code=action, arguments=arguments,
        )
        exchange = await asyncio.to_thread(self._transport.exchange, request)
        self._sequence += 1
        if exchange.response_descriptor_fd is not None:
            os.close(exchange.response_descriptor_fd)
            raise LocalLauncherFailure("broker_descriptor_count_invalid")
        return exchange.result


class PosixImportBuildDispatchV1:
    """复用标准 preflight/LAUNCH/FD 协议，只等待宿主确认容器已启动。"""

    def __init__(
        self,
        *,
        reader: PosixLauncherContextReaderV1 | None = None,
        transport: OneShotBrokerClientTransportPort | None = None,
    ) -> None:
        """装配 launcher 上下文读取器和单一宿主 broker 传输。

        参数:
            reader（PosixLauncherContextReaderV1 | None）表示读取当前 launcher 基线与调用身份的适配器；
                为空时创建生产 POSIX 实现。
            transport（OneShotBrokerClientTransportPort | None）表示连接唯一一次性 broker 的端口；
                为空时创建生产 seqpacket 实现。
        """

        self._reader = PosixLauncherContextReaderV1() if reader is None else reader
        self._transport = PosixOneShotBrokerClientTransportV1() if transport is None else transport

    async def launch(self, binding: ImportBuildIdentityContextBindingV1) -> None:
        """形成显式直接工作输入；启动成功后立即交还，后续生命周期归宿主监督。

        参数:
            binding（ImportBuildIdentityContextBindingV1）表示数据库已提交的资料处理或索引构建权限绑定。
        """

        if isinstance(binding, ImportPackageIdentityContextBindingV1):
            operation_kind = ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
            operation_runtime_seconds = None
        elif isinstance(binding, KnowledgeBuildIdentityContextBindingV1):
            operation_kind = ImportBuildOperationKindV1.KNOWLEDGE_VERSION_BUILD
            operation_runtime_seconds = KnowledgeVersionBuildProcessingRequestV1.MAXIMUM_RUNTIME_SECONDS
        else:
            raise TypeError("import_build_authority_binding_invalid")
        try:
            context = parse_launcher_context_v1(self._reader.read_context())
            baseline = self._reader.read_baseline()
            if not (
                hmac.compare_digest(context.candidate_lock_digest, baseline.candidate_lock_digest)
                and hmac.compare_digest(context.version_manifest_digest, baseline.version_manifest_digest)
            ):
                raise LocalLauncherFailure("import_build_broker_binding_unavailable")
            await asyncio.to_thread(
                self._preflight_and_launch_v1,
                binding,
                operation_kind,
                operation_runtime_seconds,
                context.invocation_ref,
                baseline.candidate_lock_digest,
                baseline.version_manifest_digest,
                context.storage_capacity_profile,
            )
        except LocalLauncherFailure:
            raise
        except (LocalLauncherContractError, OSError, TypeError, ValueError):
            raise LocalLauncherFailure("import_build_broker_unavailable") from None

    def _preflight_and_launch_v1(
        self,
        binding: ImportBuildIdentityContextBindingV1,
        operation_kind: ImportBuildOperationKindV1,
        operation_runtime_seconds: int | None,
        launcher_invocation_ref: str,
        candidate_lock_digest: str,
        version_manifest_digest: str,
        storage_capacity_profile: StorageCapacityProfileV1,
    ) -> None:
        """在同一已认证连接依次 preflight 和 LAUNCH，绝不同步轮询工作结束。"""

        preflight_request = OneShotBrokerRequestV1(
            launcher_invocation_ref=launcher_invocation_ref,
            sequence=1,
            action_code=OneShotBrokerActionV1.PREFLIGHT,
            arguments={
                "dispatch_mode": OneShotDispatchModeV1.LAUNCH_ONCE.value,
                "task_code": OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER.value,
            },
        )
        try:
            exchange = self._transport.exchange(preflight_request)
            if exchange.response_descriptor_fd is not None:
                os.close(exchange.response_descriptor_fd)
                raise LocalLauncherFailure("broker_descriptor_count_invalid")
            preflight = parse_one_shot_preflight_result_v1(exchange.result)
            if not (
                preflight.task_code == OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER.value
                and preflight.dispatch_mode is OneShotDispatchModeV1.LAUNCH_ONCE
                and preflight.next_sequence == 2
                and preflight.host_boot_id is not None
                and preflight.preclaim_boottime_ns is not None
                and preflight.profile_deadline_boottime_ns is not None
                and hmac.compare_digest(preflight.candidate_lock_digest, candidate_lock_digest)
                and hmac.compare_digest(preflight.version_manifest_digest, version_manifest_digest)
            ):
                raise LocalLauncherFailure("broker_preflight_identity_invalid")
            selected_runtime_seconds = (
                preflight.profile_runtime_seconds
                if operation_runtime_seconds is None
                else operation_runtime_seconds
            )
            if selected_runtime_seconds > preflight.profile_runtime_seconds:
                raise LocalLauncherFailure("broker_preflight_identity_invalid")
            operation_deadline = preflight.preclaim_boottime_ns + selected_runtime_seconds * 1_000_000_000
            task_input = ImportBuildWorkerInputV1(
                launcher_invocation_ref=launcher_invocation_ref,
                task_code=OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER,
                candidate_lock_digest=candidate_lock_digest,
                version_manifest_digest=version_manifest_digest,
                host_boot_id=preflight.host_boot_id,
                preclaim_boottime_ns=preflight.preclaim_boottime_ns,
                profile_deadline_boottime_ns=preflight.profile_deadline_boottime_ns,
                operation_deadline_boottime_ns=operation_deadline,
                operation_kind=operation_kind,
                storage_capacity_profile=storage_capacity_profile,
                authority_binding=binding,
            )
            descriptor = _sealed_input_descriptor_v1(task_input.canonical_bytes)
            try:
                launch_request = OneShotBrokerRequestV1(
                    launcher_invocation_ref=launcher_invocation_ref,
                    sequence=preflight.next_sequence,
                    action_code=OneShotBrokerActionV1.LAUNCH,
                    arguments={
                        "dispatch_ticket": preflight.dispatch_ticket,
                        "input_digest": task_input.input_digest,
                        "operation_ref": binding.operation_ref,
                    },
                )
                launched = self._transport.exchange(launch_request, input_fd=descriptor)
                if launched.response_descriptor_fd is not None:
                    os.close(launched.response_descriptor_fd)
                    raise LocalLauncherFailure("broker_descriptor_count_invalid")
                validate_one_shot_launch_result_v1(launched.result)
            finally:
                os.close(descriptor)
        finally:
            self._transport.close()


def _sealed_input_descriptor_v1(payload: bytes) -> int:
    """创建四 seal 的匿名输入 FD；失败时不退回命名文件或普通管道。"""

    if os.name != "posix" or not hasattr(os, "memfd_create"):
        raise LocalLauncherFailure("broker_task_input_unavailable")
    descriptor = os.memfd_create("lyraflock-kb-direct-task-v1", os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
    try:
        offset = 0
        while offset < len(payload):
            written = os.write(descriptor, payload[offset:])
            if written <= 0:
                raise OSError("direct task input short write")
            offset += written
        os.lseek(descriptor, 0, os.SEEK_SET)
        seals = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
        fcntl.fcntl(descriptor, fcntl.F_ADD_SEALS, seals)
        if fcntl.fcntl(descriptor, fcntl.F_GET_SEALS) != seals:
            raise OSError("direct task input seals")
        reader = os.open(f"/proc/self/fd/{descriptor}", os.O_RDONLY | os.O_CLOEXEC)
        if os.fstat(reader).st_ino != os.fstat(descriptor).st_ino:
            os.close(reader)
            raise OSError("direct task input identity")
        os.close(descriptor)
        return reader
    except BaseException:
        with suppress(OSError):
            os.close(descriptor)
        raise
