"""一次评测的本机控制通道：读取当前身份、保存单项观察；不给模型进程控制库凭据。"""

from __future__ import annotations

import asyncio
import os
import stat
import struct
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal, Protocol

from agent_contracts.deployment.runtime_layout import EVALUATION_EXECUTION_GID_V1, EVALUATION_EXECUTION_UID_V1
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)
from knowledge_base.adapters.execution._posix_unix_stream import (
    open_posix_unix_connection_v1,
    posix_unix_peer_credentials_v1,
    start_posix_unix_server_v1,
)
from knowledge_base.application.evaluation.dataset_context import EvaluationDatasetSessionV1
from knowledge_base.domain.evaluation.evaluation_policy import read_evaluation_policy_object_v1
from knowledge_base.domain.evaluation.evaluation_target import EvaluationExecutionPurposeV1, EvaluationTargetBindingV1
from knowledge_base.evaluation.calibration_execution import (
    CalibrationSampleObservationV1,
    calibration_observation_report_v1,
    verify_calibration_observations_v1,
)
from knowledge_base.evaluation.dataset import (
    EvaluationUserAccessScenarioV1,
    read_evaluation_manifest_v1,
    read_evaluation_user_access_scenarios_v1,
)
from knowledge_base.evaluation.dataset_assets import EvaluationDatasetDefinitionV1
from knowledge_base.evaluation.ending import EvaluationRunResourceObservationV1
from knowledge_base.evaluation.records import EVALUATION_AXIS_RECORD_MAXIMUM_BYTES_V1, EvaluationRecordedAxisV1
from knowledge_base.ports.evaluation_storage import EvaluationRunRecordV1, EvaluationRunWriterPortV1

EVALUATION_CONTROL_DIRECTORY_V1 = Path("/run/lyraflock-kb/evaluation-control")
_EVALUATION_OWNER = (EVALUATION_EXECUTION_UID_V1, EVALUATION_EXECUTION_GID_V1)
EVALUATION_CONTROL_SOCKET_V1 = "control.sock"
_MAXIMUM_FRAME = EVALUATION_AXIS_RECORD_MAXIMUM_BYTES_V1 + 1024
_IO_SECONDS = 30
type _AccessReader = Callable[[str, KnowledgeCallerDeadlineV1], Awaitable[CurrentUserAccessSnapshotV1]]


@dataclass(frozen=True, slots=True, repr=False)
class EvaluationControlContextV1:
    """宿主当前操作者与原任务截止；不由样本场景或浏览器请求构造。"""

    operator: CurrentUserAccessSnapshotV1
    caller_deadline: KnowledgeCallerDeadlineV1
    authority_source: Literal["application", "workbench"]


def _snapshot_object(value: CurrentUserAccessSnapshotV1) -> dict[str, object]:
    """仅在受验证的本机连接传递短期身份，不保存到运行记录、日志或浏览器。"""
    return {
        "identity_source": value.identity_source,
        "user_account_ref": value.user_account_ref, "organization_context_ref": value.organization_context_ref,
        "auth_session_ref": value.auth_session_ref, "department_refs": list(value.department_refs),
        "position_refs": list(value.position_refs), "effective_scope_refs": list(value.effective_scope_refs),
        "created_at": value.created_at.isoformat(), "expires_at": value.expires_at.isoformat(),
    }


def _read_snapshot(value: Mapping[str, object]) -> CurrentUserAccessSnapshotV1:
    """仍由共用不可变类型核对引用、排序及短期有效期，不接受额外身份字段。"""
    def text(key: str) -> str:
        item = value.get(key)
        if not isinstance(item, str):
            raise KnowledgeContractError("evaluation_control_access_invalid")
        return item

    def refs(key: str) -> tuple[str, ...]:
        item = value.get(key)
        if not isinstance(item, list) or not all(isinstance(ref, str) for ref in item):
            raise KnowledgeContractError("evaluation_control_access_invalid")
        return tuple(str(ref) for ref in item)

    identity_source = text("identity_source")
    verified_identity_source: Literal["workbench"]
    if identity_source == "workbench":
        verified_identity_source = "workbench"
    else:
        raise KnowledgeContractError("evaluation_control_access_invalid")
    result = CurrentUserAccessSnapshotV1(
        identity_source=verified_identity_source,
        user_account_ref=text("user_account_ref"), organization_context_ref=text("organization_context_ref"),
        auth_session_ref=text("auth_session_ref"), department_refs=refs("department_refs"),
        position_refs=refs("position_refs"), effective_scope_refs=refs("effective_scope_refs"),
        created_at=datetime.fromisoformat(text("created_at")), expires_at=datetime.fromisoformat(text("expires_at")),
    )
    if value != _snapshot_object(result):
        raise KnowledgeContractError("evaluation_control_access_invalid")
    result.verify_at(datetime.now(UTC))
    return result


async def _read_frame(reader: asyncio.StreamReader, *, prefix: bytes = b"") -> dict[str, object]:
    """先核长度再读取单项上限，关闭或损坏连接不能得到截断结果。"""
    size = struct.unpack("!I", prefix + await reader.readexactly(4 - len(prefix)))[0]
    if not 0 < size <= _MAXIMUM_FRAME:
        raise KnowledgeContractError("evaluation_control_frame_invalid")
    return dict(decode_canonical_json_object_v1(await reader.readexactly(size), field_name="evaluation_control"))


async def _write_frame(writer: asyncio.StreamWriter, value: Mapping[str, object]) -> None:
    """单项正文直接进入知识存储通道，不经过容器 stdout 或宿主临时内容文件。"""
    raw = canonical_json_bytes_v1(value)
    if not 0 < len(raw) <= _MAXIMUM_FRAME:
        raise KnowledgeContractError("evaluation_control_frame_invalid")
    writer.write(struct.pack("!I", len(raw)) + raw)
    await writer.drain()


async def _access_response(
    request: Mapping[str, object], *, operator: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]],
    access: _AccessReader, deadline: KnowledgeCallerDeadlineV1, authority_source: Literal["application", "workbench"],
    scenarios: tuple[EvaluationUserAccessScenarioV1, ...],
) -> dict[str, object] | None:
    """校准和版本评测共用真实身份读取；单项请求只能缩短宿主原截止。"""
    if request == {"action": "context"}:
        return {"operator": _snapshot_object(await operator()), "expires_at": deadline.expires_at.isoformat(),
                "deadline_boottime_ns": str(deadline.deadline_boottime_ns), "authority_source": authority_source}
    if request.get("action") == "access" and set(request) == {
        "action",
        "scenario_ref",
        "expires_at",
        "deadline_boottime_ns",
    }:
        scenario, expires, boot = request["scenario_ref"], request["expires_at"], request["deadline_boottime_ns"]
        if not isinstance(scenario, str) or not isinstance(expires, str) or not isinstance(boot, str):
            raise KnowledgeContractError("evaluation_control_access_invalid")
        caller = KnowledgeCallerDeadlineV1(datetime.fromisoformat(expires), int(boot))
        if caller.expires_at > deadline.expires_at or caller.deadline_boottime_ns > deadline.deadline_boottime_ns:
            raise KnowledgeContractError("evaluation_control_deadline_extended")
        bound = next((item for item in scenarios if item.user_access_scenario_ref == scenario), None)
        if bound is None:
            raise KnowledgeContractError("evaluation_control_scenario_unknown")
        snapshot = await access(scenario, caller)
        if (snapshot.identity_source, snapshot.user_account_ref, snapshot.organization_context_ref) != (
            bound.expected_identity_source, bound.expected_principal_ref, bound.org_context_ref,
        ):
            raise KnowledgeContractError("evaluation_control_subject_mismatch")
        return _snapshot_object(snapshot)
    return None


class CalibrationControlEndpointV1:
    """一次开发采集或重放的私有通道；仅保留本次内存观察，不写版本评测记录。"""

    def __init__(self, *, session: EvaluationDatasetSessionV1, purpose: EvaluationExecutionPurposeV1,
                 caller_deadline: KnowledgeCallerDeadlineV1, threshold_values: Mapping[str, object],
                 current_operator: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]], current_access: _AccessReader,
                 require_active: Callable[[], None]) -> None:
        """宿主提前按原账户加载冻结开发集；观察标签不能由生产者修改。"""
        if purpose is EvaluationExecutionPurposeV1.VERSION_EVALUATION:
            raise KnowledgeContractError("calibration_purpose_invalid")
        self._session, self._purpose, self._deadline = session, purpose, caller_deadline
        self._operator, self._access, self._active = current_operator, current_access, require_active
        self._observations: list[CalibrationSampleObservationV1] = []
        self._thresholds = threshold_values
        self.result: Mapping[str, object] | None = None
        self.report: Mapping[str, object] | None = None

    async def handle(self, request: Mapping[str, object]) -> dict[str, object]:
        """有界逐项核对与原样本对应关系；只有全部观察收齐且安全检查通过才允许结束。"""
        self._active()
        access = await _access_response(request, operator=self._operator, access=self._access,
            deadline=self._deadline, authority_source="workbench",
            scenarios=self._session.dataset.user_access_scenarios)
        if access is not None:
            return access
        if request.get("action") == "calibration_sample" and set(request) == {"action", "observation"}:
            if self.result is not None or len(self._observations) >= len(self._session.dataset.samples):
                raise KnowledgeContractError("calibration_observation_inventory_invalid")
            observed = CalibrationSampleObservationV1.from_object(request["observation"])
            sample = self._session.dataset.samples[len(self._observations)]
            if observed.result.sample_ref != sample.sample_ref:
                raise KnowledgeContractError("calibration_observation_inventory_invalid")
            await self._session.authorize_sample(sample)
            self._observations.append(observed)
            return {"content_digest": "sha256:" + sha256(canonical_json_bytes_v1(observed.to_object())).hexdigest()}
        if request == {"action": "calibration_finish"} and self.result is None:
            await self._operator()
            observations = tuple(self._observations)
            self.report = calibration_observation_report_v1(
                self._session.dataset, observations, self._thresholds, purpose=self._purpose)
            result = verify_calibration_observations_v1(self._session.dataset, self._purpose, observations)
            if self._purpose is EvaluationExecutionPurposeV1.CALIBRATION_COLLECT:
                self.report = calibration_observation_report_v1(self._session.dataset, observations, result)
            self.result = result
            return {"completed": True}
        raise KnowledgeContractError("calibration_control_action_invalid")


class EvaluationControlEndpointV1:
    """宿主绑定已领取运行、安装配置及实际访问读取者；请求不能选库、选路径或替换操作者。"""

    def __init__(self, *, run_ref: str, definition: EvaluationDatasetDefinitionV1,
                 target: EvaluationTargetBindingV1, policy_canonical_bytes: bytes,
                 authority_source: Literal["application", "workbench"], runs: EvaluationRunWriterPortV1,
                 organization_context_ref: str,
                 caller_deadline: KnowledgeCallerDeadlineV1,
                 current_operator: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]],
                 current_access: _AccessReader, require_active: Callable[[], None]) -> None:
        """调用方从已领取任务和原安装配置构造；require_active 核对原任务执行截止。"""
        require_uuidv7_v1(run_ref, field_name="run_ref")
        self._run, self._definition, self._target = run_ref, definition, target
        self._policy, self._authority, self._runs = policy_canonical_bytes, authority_source, runs
        self._policy_digest = read_evaluation_policy_object_v1(policy_canonical_bytes)["evaluation_policy_digest"]
        self._scenarios = read_evaluation_user_access_scenarios_v1(
            read_evaluation_manifest_v1(definition.manifest_canonical_bytes)["user_access_scenarios"])
        self._organization = organization_context_ref
        self._deadline = caller_deadline
        self._operator, self._access, self._active = current_operator, current_access, require_active
        self._prepared = False
        self._execution_started = False

    async def prepare_run(self) -> None:
        """宿主在启动容器前登记本次运行；原记录已存在时交回对账，绝不再次执行模型。"""
        self._active()
        if self._prepared or not await self._runs.begin(
            run_ref=self._run, definition=self._definition, target=self._target,
            policy_canonical_bytes=self._policy, authority_source=self._authority, actor=await self._operator(),
        ):
            raise KnowledgeContractError("evaluation_run_requires_reconciliation")
        self._prepared = True

    async def handle(self, request: Mapping[str, object]) -> dict[str, object]:
        """只读原运行身份或处理固定评测动作；后台任务结束和版本采纳仍由宿主原运行链负责。"""
        action = request.get("action")
        # 到期只允许登记失败；不延长读取、模型执行或成功提交的原预算。
        if action != "finish" or request.get("failure_code") is None:
            self._active()
        if not self._prepared:
            raise KnowledgeContractError("evaluation_run_not_prepared")
        access = await _access_response(request, operator=self._operator, access=self._access,
            deadline=self._deadline, authority_source=self._authority, scenarios=self._scenarios)
        if access is not None:
            return access
        if action == "begin" and set(request) == {"action", "definition_digest", "target_digest", "policy_digest",
                                                  "authority_source"}:
            if request != {
                "action": "begin", "definition_digest": self._definition.identity_digest,
                "target_digest": self._target.evaluation_target_identity_digest,
                "policy_digest": self._policy_digest, "authority_source": self._authority,
            }:
                raise KnowledgeContractError("evaluation_control_input_changed")
            await self._operator()
            created = not self._execution_started
            self._execution_started = True
            # begin 表示本次执行权；数据库记录已由同一宿主提前保存，以覆盖容器启动失败。
            return {"created": created}
        if action == "save_axis" and set(request) == {"action", "record"}:
            record = request["record"]
            if not isinstance(record, Mapping):
                raise KnowledgeContractError("evaluation_control_record_invalid")
            digest = await self._runs.save_axis(
                run_ref=self._run, space_ref=self._target.space_ref,
                record=EvaluationRecordedAxisV1.from_canonical_bytes(canonical_json_bytes_v1(record)),
                actor=await self._operator(),
            )
            return {"content_digest": digest}
        if action == "finish" and set(request) == {"action", "failure_code", "resources"}:
            reason = request["failure_code"]
            if reason not in (None, "evaluation_canceled", "evaluation_execution_failed"):
                raise KnowledgeContractError("evaluation_control_failure_invalid")
            measured = request["resources"]
            if measured is not None and not isinstance(measured, dict):
                raise KnowledgeContractError("evaluation_resource_measurement_invalid")
            resources = None if measured is None else EvaluationRunResourceObservationV1.from_object(measured)
            if (reason is None and resources is not None
                    and resources.finished_boottime_ns > self._deadline.deadline_boottime_ns):
                raise KnowledgeContractError("evaluation_resource_measurement_invalid")
            # 结束记录不依赖登录会话仍存活；它不撤销已受理的治理或永久删除义务。
            await self._runs.finish(run_ref=self._run, space_ref=self._target.space_ref,
                                    organization_context_ref=self._organization,
                                    failure_code=None if reason is None else str(reason), resources=resources)
            return {"saved": True}
        raise KnowledgeContractError("evaluation_control_action_invalid")


class EvaluationControlHandlerV1(Protocol):
    """本机传输只依赖已绑定运行的动作处理者，不加载具体账户或 PostgreSQL 实现。"""

    async def handle(self, request: Mapping[str, object]) -> dict[str, object]:
        """执行原运行的一项动作；业务装配不得扩大本机传输允许的进程身份。"""
        ...


@asynccontextmanager
async def serve_evaluation_control_v1(
    directory: Path, endpoint: EvaluationControlHandlerV1, *, require_peer: Callable[[int], None],
) -> AsyncIterator[None]:
    """固定宿主在原任务临时目录监听一条连接；每次连接核对内核 UID/GID 及原生产者 PID。"""
    if os.name != "posix" or os.geteuid() != 0:
        raise KnowledgeContractError("evaluation_control_host_required")
    entry = directory.lstat()
    if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid != 0 or entry.st_gid != 0
            or stat.S_IMODE(entry.st_mode) != 0o755 or directory.resolve(strict=True) != directory):
        raise KnowledgeContractError("evaluation_control_directory_invalid")
    path = directory / EVALUATION_CONTROL_SOCKET_V1
    if path.exists() or path.is_symlink():
        raise KnowledgeContractError("evaluation_control_socket_already_exists")
    clients: set[asyncio.Task[None]] = set()

    async def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """连接只属于原 Python 进程；拒绝第二条并发连接，不输出请求或异常正文。"""
        current = asyncio.current_task()
        assert current is not None
        try:
            peer = posix_unix_peer_credentials_v1(writer)
            if clients or (peer.uid, peer.gid) != _EVALUATION_OWNER:
                raise KnowledgeContractError("evaluation_control_peer_invalid")
            require_peer(peer.pid)
            clients.add(current)
            while True:
                # 两个动作之间允许模型工作超过传输超时；原任务生命周期负责总预算和关闭。
                prefix = await reader.readexactly(1)
                async with asyncio.timeout(_IO_SECONDS):
                    request = await _read_frame(reader, prefix=prefix)
                try:
                    response: dict[str, object] = {"result": await endpoint.handle(request)}
                except Exception:
                    response = {"error": "evaluation_control_action_failed"}
                async with asyncio.timeout(_IO_SECONDS):
                    await _write_frame(writer, response)
        except (OSError, ValueError, asyncio.IncompleteReadError):
            pass
        finally:
            clients.discard(current)
            writer.close()
            await writer.wait_closed()

    server = await start_posix_unix_server_v1(connected, path=path)
    try:
        path.chmod(0o600)
        os.chown(path, *_EVALUATION_OWNER)
        async with server:
            yield
    finally:
        server.close()
        await server.wait_closed()
        pending = tuple(clients)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        path.unlink(missing_ok=True)


class EvaluationExecutionChannelV1:
    """原进程共用同一有界连接；串行传输单项，拒绝把结果未知自动改成新请求。"""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, run_ref: str,
                 target: EvaluationTargetBindingV1, read_run: Callable[..., Awaitable[EvaluationRunRecordV1]],
                 resource_observation: Callable[[], EvaluationRunResourceObservationV1] | None = None) -> None:
        """绑定同一连接、运行与只读结果读取者，不接受新的存储位置。"""
        self._reader, self._writer, self._run, self._target = reader, writer, run_ref, target
        self._read_run, self._lock = read_run, asyncio.Lock()
        self._resources = resource_observation

    async def _call(self, request: Mapping[str, object]) -> dict[str, object]:
        """每个动作等到自身应答；传输中断后封闭连接，避免错配下一动作。"""
        async with self._lock, asyncio.timeout(_IO_SECONDS):
            try:
                await _write_frame(self._writer, request)
                response = await _read_frame(self._reader)
            except BaseException:
                # 取消或响应丢失后不能在同一流上把旧响应认作新动作的结果。
                self._writer.close()
                raise
        value = response.get("result")
        if set(response) != {"result"} or not isinstance(value, dict):
            raise KnowledgeContractError("evaluation_control_action_failed")
        return value

    def _scope(self, run_ref: str, space_ref: str) -> None:
        """存储调用只能属于建立连接时选定的运行。"""
        if (run_ref, space_ref) != (self._run, self._target.space_ref):
            raise KnowledgeContractError("evaluation_control_input_changed")

    async def context(self) -> EvaluationControlContextV1:
        """回读原任务实际身份与固定截止；新的读取不能延长任务预算。"""
        value = await self._call({"action": "context"})
        operator, expires, boot, source = (value.get(key) for key in (
            "operator", "expires_at", "deadline_boottime_ns", "authority_source"))
        if (set(value) != {"operator", "expires_at", "deadline_boottime_ns", "authority_source"}
                or not isinstance(operator, dict) or not isinstance(expires, str) or not isinstance(boot, str)
                or source not in ("application", "workbench")):
            raise KnowledgeContractError("evaluation_control_context_invalid")
        return EvaluationControlContextV1(
            _read_snapshot(operator), KnowledgeCallerDeadlineV1(datetime.fromisoformat(expires), int(boot)),
            "workbench" if source == "workbench" else "application",
        )

    async def calibration_sample(self, observation: CalibrationSampleObservationV1) -> None:
        """按原顺序传回单项真实观察；摘要核对不构成校准通过结论。"""
        value = observation.to_object()
        if await self._call({"action": "calibration_sample", "observation": value}) != {
            "content_digest": "sha256:" + sha256(canonical_json_bytes_v1(value)).hexdigest(),
        }:
            raise KnowledgeContractError("calibration_control_result_invalid")

    async def calibration_finish(self) -> None:
        """资源退出后结束本次采集；宿主仍须独立核容器退出及清理。"""
        if await self._call({"action": "calibration_finish"}) != {"completed": True}:
            raise KnowledgeContractError("calibration_control_result_invalid")

    async def current_snapshot(self, scenario_ref: str, *,
                               caller_deadline: KnowledgeCallerDeadlineV1) -> CurrentUserAccessSnapshotV1:
        """场景选择已绑定的实际访问读取者；当前快照不持久化。"""
        return _read_snapshot(await self._call({
            "action": "access", "scenario_ref": scenario_ref, "expires_at": caller_deadline.expires_at.isoformat(),
            "deadline_boottime_ns": str(caller_deadline.deadline_boottime_ns),
        }))

    async def begin(self, *, run_ref: str, definition: EvaluationDatasetDefinitionV1,
                    target: EvaluationTargetBindingV1, policy_canonical_bytes: bytes,
                    authority_source: Literal["application", "workbench"], actor: CurrentUserAccessSnapshotV1) -> bool:
        """原宿主核对完整输入身份并登记，不把子进程身份当作操作者。"""
        self._scope(run_ref, definition.space_ref)
        actor.verify_at(datetime.now(UTC))
        result = await self._call({"action": "begin", "definition_digest": definition.identity_digest,
                                   "target_digest": target.evaluation_target_identity_digest,
                                   "policy_digest": read_evaluation_policy_object_v1(
                                       policy_canonical_bytes)["evaluation_policy_digest"],
                                   "authority_source": authority_source})
        if set(result) != {"created"} or type(result["created"]) is not bool:
            raise KnowledgeContractError("evaluation_control_result_invalid")
        return result["created"]

    async def save_axis(self, *, run_ref: str, space_ref: str, record: EvaluationRecordedAxisV1,
                        actor: CurrentUserAccessSnapshotV1) -> str:
        """只发送单项原观察，收到的摘要必须与原字节相同。"""
        self._scope(run_ref, space_ref)
        actor.verify_at(datetime.now(UTC))
        value = decode_canonical_json_object_v1(record.canonical_bytes(), field_name="evaluation_record")
        result = await self._call({"action": "save_axis", "record": value})
        digest = "sha256:" + sha256(record.canonical_bytes()).hexdigest()
        if result != {"content_digest": digest}:
            raise KnowledgeContractError("evaluation_control_result_invalid")
        return digest

    async def finish(self, *, run_ref: str, space_ref: str, organization_context_ref: str,
                     failure_code: str | None, resources: EvaluationRunResourceObservationV1 | None = None) -> None:
        """保存模型与查询资源退出后的事实；本应答不表示容器清理或质量采纳完成。"""
        self._scope(run_ref, space_ref)
        measured = self._resources() if self._resources is not None else resources
        if await self._call({"action": "finish", "failure_code": failure_code,
                             "resources": None if measured is None else measured.to_object()}) != {"saved": True}:
            raise KnowledgeContractError("evaluation_control_result_invalid")

    async def read_run(self, *, run_ref: str, space_ref: str,
                       organization_context_ref: str) -> EvaluationRunRecordV1:
        """重传沿原运行只读对账，不向控制通道扩展读取任意对象的能力。"""
        self._scope(run_ref, space_ref)
        return await self._read_run(run_ref=run_ref, space_ref=space_ref,
                                    organization_context_ref=organization_context_ref)


@asynccontextmanager
async def open_evaluation_execution_channel_v1(
    *, run_ref: str, target: EvaluationTargetBindingV1,
    read_run: Callable[..., Awaitable[EvaluationRunRecordV1]],
    resource_observation: Callable[[], EvaluationRunResourceObservationV1] | None = None,
) -> AsyncIterator[EvaluationExecutionChannelV1]:
    """只连接安装挂载的固定 socket；内核核对对端 root，正文和凭据不离开本机。"""
    if os.name != "posix" or (os.getuid(), os.getgid()) != _EVALUATION_OWNER:
        raise KnowledgeContractError("evaluation_control_producer_required")
    path = EVALUATION_CONTROL_DIRECTORY_V1 / EVALUATION_CONTROL_SOCKET_V1
    entry = path.lstat()
    if (not stat.S_ISSOCK(entry.st_mode)
            or (entry.st_uid, entry.st_gid, stat.S_IMODE(entry.st_mode)) != (*_EVALUATION_OWNER, 0o600)):
        raise KnowledgeContractError("evaluation_control_socket_invalid")
    reader, writer = await open_posix_unix_connection_v1(path)
    try:
        peer = posix_unix_peer_credentials_v1(writer)
        if (peer.uid, peer.gid) != (0, 0):
            raise KnowledgeContractError("evaluation_control_host_required")
        yield EvaluationExecutionChannelV1(reader, writer, run_ref=run_ref, target=target, read_run=read_run,
                                            resource_observation=resource_observation)
    finally:
        writer.close()
        await writer.wait_closed()
