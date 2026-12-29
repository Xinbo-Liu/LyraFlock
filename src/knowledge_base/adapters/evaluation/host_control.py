"""原一次性宿主通过私有管道调用已安装的评测控制适配器，避免向宿主 zipapp 引入应用依赖。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_EVALUATION_CONTROL_HELPER_PATH
from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task, preserve_boundary_control_flow
from agent_contracts.knowledge.primitives import KnowledgeContractError, decode_canonical_json_object_v1
from agent_contracts.observability.failure_location import is_failure_location_record_v1
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from knowledge_base.adapters.evaluation.control_channel import (
    _read_frame,
    _write_frame,
)
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.evaluation.evidence import require_evaluation_digest_v1
from knowledge_base.evaluation.execution_input import CalibrationSelectionV1, EvaluationRunDescriptorV1


def require_installed_evaluation_control_v1(paths: DeploymentPathsV1) -> str:
    """校验并返回实例绑定的 root 入口；业务参数不能指定可执行文件、解释器或配置路径。"""
    if os.name != "posix" or os.geteuid() != 0:
        raise KnowledgeContractError("evaluation_control_host_required")
    paths.require_unchanged()
    helper = paths.host_path(Path(KNOWLEDGE_EVALUATION_CONTROL_HELPER_PATH))
    read_trusted_root_regular_v1(helper, mode=0o750, maximum_bytes=65_536)
    return str(helper)


def require_original_evaluation_descriptor_v1(
    descriptor: EvaluationRunDescriptorV1, task: OneShotTaskInputV1, artifact_digest: str,
) -> None:
    """准备与失败收尾核对同一原载荷；空间由控制库解析，不复制到任务载荷。"""
    payload = task.task_input_object()
    if (descriptor.model_binding is None or descriptor.run_ref != task.outbox_ref
            or descriptor.target.knowledge_version_ref != payload.get("knowledge_version_ref")
            or descriptor.target.built_access_revision != payload.get("built_access_revision")
            or descriptor.model_binding.to_canonical_object() != payload.get("model_binding")
            or descriptor.dataset_ref != payload.get("evaluation_dataset_ref")
            or descriptor.definition_digest != payload.get("evaluation_definition_digest")
            or descriptor.target.implementation_artifact_digest != artifact_digest
            or descriptor.target.implementation_lock_digest != task.candidate_lock_digest):
        raise KnowledgeContractError("evaluation_control_input_changed")


class EvaluationHostControlV1:
    """一个原运行共用一个适配器进程和串行管道；中断后不把旧应答用于后续动作。"""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        assert process.stdin is not None and process.stdout is not None
        self.process, self._writer, self._reader = process, process.stdin, process.stdout
        self._lock, self._closed = asyncio.Lock(), False
        self.descriptor: EvaluationRunDescriptorV1 | None = None
        self.dataset_identity_digest: str | None = None
        self.policy_digest: str | None = None

    async def handle(self, request: Mapping[str, object]) -> dict[str, object]:
        """stdout 仅接此原管道，最多传一个有界对象，不将正文交给普通诊断。"""
        async with self._lock:
            if self._closed:
                raise KnowledgeContractError("evaluation_control_connection_closed")

            async def exchange() -> dict[str, object]:
                """同一动作只发送一次；原消费者退出时排空该应答，供宿主继续读取结束状态。"""
                async with asyncio.timeout(30):
                    await _write_frame(self._writer, request)
                    return await _read_frame(self._reader)

            pending = create_boundary_task(exchange())
            try:
                response = await await_owned_task(pending)
            except BaseException as interruption:
                failure = None if pending.cancelled() else pending.exception()
                if pending.cancelled() or failure is not None:
                    self._closed = True
                    self._writer.close()
                if failure is not None:
                    if isinstance(interruption, asyncio.CancelledError):
                        raise BaseExceptionGroup(
                            "evaluation_control_exchange_failed", [interruption, failure],
                        ) from None
                    raise failure from None
                raise
        result = response.get("result")
        if set(response) != {"result"} or not isinstance(result, dict):
            if (set(response) == {"error", "diagnostic"} and response["error"] == "evaluation_control_action_failed"
                    and is_failure_location_record_v1(response["diagnostic"])):
                with suppress(Exception):
                    sys.stderr.write(json.dumps(response["diagnostic"]) + "\n")
            raise KnowledgeContractError("evaluation_control_action_failed")
        return result

    async def prepare(self, task: OneShotTaskInputV1, *, paths: DeploymentPathsV1,
                      implementation_artifact_digest: str) -> EvaluationRunDescriptorV1:
        """核实际安装、原任务、冻结定义与制品；适配器应答不能把本次运行换成另一目标。"""
        require_evaluation_digest_v1(implementation_artifact_digest)
        result = await self.handle({"action": "prepare", "task_input": decode_canonical_json_object_v1(
            task.canonical_bytes, field_name="evaluation_original_task"),
            "implementation_artifact_digest": implementation_artifact_digest,
            "deployment_identity": paths.input_identity()})
        if (set(result) != {"descriptor", "deployment_identity", "dataset_identity_digest", "policy_digest"}
                or result["deployment_identity"] != paths.input_identity()
                or not isinstance(result["descriptor"], dict)):
            raise KnowledgeContractError("evaluation_control_prepare_invalid")
        descriptor = EvaluationRunDescriptorV1.from_object(result["descriptor"])
        require_original_evaluation_descriptor_v1(descriptor, task, implementation_artifact_digest)
        dataset, policy = result["dataset_identity_digest"], result["policy_digest"]
        if not isinstance(dataset, str) or not isinstance(policy, str):
            raise KnowledgeContractError("evaluation_control_prepare_invalid")
        require_evaluation_digest_v1(dataset)
        require_evaluation_digest_v1(policy)
        self.descriptor, self.dataset_identity_digest, self.policy_digest = descriptor, dataset, policy
        return descriptor

    async def prepare_calibration(self, selection: CalibrationSelectionV1, *, paths: DeploymentPathsV1,
                                  purpose: EvaluationExecutionPurposeV1, policy: bytes, artifact_digest: str,
                                  deadline_boottime_ns: int) -> EvaluationRunDescriptorV1:
        """校准入口只转交冻结选择，由安装适配器读取运行配置。"""
        result = await self.handle({"action": "prepare_calibration", "selection": selection.to_object(),
            "purpose": purpose.value, "implementation_artifact_digest": artifact_digest,
            "deployment_identity": paths.input_identity(), "deadline_boottime_ns": str(deadline_boottime_ns),
            "policy": decode_canonical_json_object_v1(policy, field_name="calibration_policy")})
        if (
            set(result) != {"descriptor", "deployment_identity", "dataset_identity_digest", "policy_digest"}
            or result["deployment_identity"] != paths.input_identity()
            or not isinstance(result["descriptor"], dict)
        ):
            raise KnowledgeContractError("calibration_control_prepare_invalid")
        descriptor = EvaluationRunDescriptorV1.from_object(result["descriptor"])
        if (
            descriptor.target.space_ref != selection.space_ref
            or descriptor.target.knowledge_version_ref != selection.knowledge_version_ref
            or descriptor.dataset_ref != selection.dataset_ref
            or descriptor.definition_digest != selection.definition_digest
            or descriptor.target.implementation_artifact_digest != artifact_digest
            or descriptor.purpose is not purpose
        ):
            raise KnowledgeContractError("calibration_control_input_changed")
        dataset, policy_digest = result["dataset_identity_digest"], result["policy_digest"]
        if not isinstance(dataset, str) or not isinstance(policy_digest, str):
            raise KnowledgeContractError("calibration_control_prepare_invalid")
        require_evaluation_digest_v1(dataset)
        require_evaluation_digest_v1(policy_digest)
        expected = decode_canonical_json_object_v1(policy, field_name="calibration_policy")
        if policy_digest != expected["evaluation_policy_digest"]:
            raise KnowledgeContractError("calibration_control_policy_changed")
        self.descriptor, self.dataset_identity_digest, self.policy_digest = descriptor, dataset, policy_digest
        return descriptor


async def observe_installed_evaluation_run_v1(
    task: OneShotTaskInputV1, paths: DeploymentPathsV1, implementation_artifact_digest: str,
) -> dict[str, object]:
    """独立新建只读适配器进程核原运行；不载入评测正文，也不要求原账户会话仍存在。"""
    async with open_evaluation_host_control_v1(paths) as control:
        return await control.handle({"action": "observe", "task_input": decode_canonical_json_object_v1(
            task.canonical_bytes, field_name="evaluation_original_task"),
            "implementation_artifact_digest": implementation_artifact_digest,
            "deployment_identity": paths.input_identity()})


async def finish_unstarted_evaluation_run_v1(
    task: OneShotTaskInputV1, paths: DeploymentPathsV1, implementation_artifact_digest: str,
) -> dict[str, object]:
    """宿主核定从未启动后关闭原空运行；固定适配器独立核对原任务、制品和观察库存。"""
    async with open_evaluation_host_control_v1(paths) as control:
        return await control.handle({"action": "finish_unstarted", "task_input": decode_canonical_json_object_v1(
            task.canonical_bytes, field_name="evaluation_original_task"),
            "implementation_artifact_digest": implementation_artifact_digest,
            "deployment_identity": paths.input_identity()})


async def read_finished_evaluation_run_v1(
    task: OneShotTaskInputV1, paths: DeploymentPathsV1, implementation_artifact_digest: str,
) -> dict[str, object]:
    """只读原结束记录和定义摘要，供原宿主回执丢失后的独立恢复；不取得再次执行权限。"""
    async with open_evaluation_host_control_v1(paths) as control:
        return await control.handle({"action": "read_finished", "task_input": decode_canonical_json_object_v1(
            task.canonical_bytes, field_name="evaluation_original_task"),
            "implementation_artifact_digest": implementation_artifact_digest,
            "deployment_identity": paths.input_identity()})


@asynccontextmanager
async def open_evaluation_host_control_v1(paths: DeploymentPathsV1) -> AsyncIterator[EvaluationHostControlV1]:
    """持有固定进程的创建和回收；关闭输入后分块丢弃剩余输出，五秒未退出则终止并再等五秒。"""
    executable = require_installed_evaluation_control_v1(paths)
    creation = create_boundary_task(asyncio.create_subprocess_exec(executable,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, close_fds=True))
    failure: BaseException | None = None
    try:
        process = await await_owned_task(creation)
        yield EvaluationHostControlV1(process)
    except BaseException as error:
        failure = error
        raise
    finally:
        if not creation.cancelled() and creation.exception() is None:
            process = creation.result()

            async def drain_and_wait(*, confirm_on_read_error: bool = False) -> None:
                """在同一退出预算内解除 stdout 背压并确认直属进程结束，不累积丢弃内容。"""
                async with asyncio.timeout(5):
                    try:
                        assert process.stdout is not None
                        while await process.stdout.read(65536):
                            pass
                    except asyncio.CancelledError:
                        raise
                    except BaseException:
                        if confirm_on_read_error:
                            await process.wait()
                        raise
                    await process.wait()

            async def reap() -> None:
                """正常关闭与强制终止均复用有界排空和退出确认。"""
                assert process.stdin is not None
                process.stdin.close()
                try:
                    await drain_and_wait()
                except BaseException as close_failure:
                    with suppress(ProcessLookupError):
                        process.kill()
                    try:
                        await drain_and_wait(confirm_on_read_error=True)
                    except BaseException as kill_failure:
                        if kill_failure is close_failure:
                            raise
                        raise kill_failure from close_failure
                    if not isinstance(close_failure, TimeoutError):
                        raise

            cleanup = create_boundary_task(reap())
            try:
                await await_owned_task(cleanup)
            except BaseException as cleanup_error:
                cleanup_failure = cleanup_error if cleanup.cancelled() else cleanup.exception()
                if failure is not None and preserve_boundary_control_flow(failure) is not None:
                    raise failure from cleanup_failure
                if cleanup_failure is not cleanup_error:
                    raise cleanup_error from cleanup_failure
                raise
