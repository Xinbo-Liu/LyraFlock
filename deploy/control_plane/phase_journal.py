"""候选和首装的线性阶段记录。操作方负责锁、提交点策略、持久化和实际副作用。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from deploy.control_plane.contracts import DeploymentControlError, DeploymentPhaseSpec
from deploy.control_plane.diagnostics import control_error


def _empty_promotion() -> dict[str, Any]:
    return {
        "promotion_completed_phases": [],
        "promotion_inflight_phase": None,
        "promotion_rollback_inflight_phase": None,
        "promotion_phase_evidence": {},
        "promotion_stage_deadlines_seconds": {},
    }


PROMOTION_FIELDS: Final = tuple(_empty_promotion())


def promotion_untouched(run: Mapping[str, Any]) -> bool:
    """尝试登记前没有阶段记录，登记后必须完整且为空，包括曾经尝试的阶段时限。"""
    if run.get("promotion_attempt") is None and not any(key in run for key in PROMOTION_FIELDS):
        return True
    return all(key in run and run[key] == expected for key, expected in _empty_promotion().items())


def initialize_promotion(run: dict[str, Any]) -> None:
    """只在首次登记尝试时建立完整空记录，禁止用默认值填补损坏的续跑记录。"""
    if not promotion_untouched(run):
        raise _drift("promotion journal")
    run.update(_empty_promotion())


def _drift(field: str) -> DeploymentControlError:
    return control_error("PROMOTION_JOURNAL_DRIFT", field, "正式阶段、逆序游标、证据或时限与登记阶段不一致",
                         "保持当前服务状态并核对原子 run journal")


@dataclass(frozen=True, slots=True)
class PhaseProgress:
    """完成前缀和唯一后继。回滚后尝试过的前缀可长于当前完成前缀。"""

    completed: tuple[str, ...]
    inflight: str | None
    evidence: Mapping[str, Any]
    rollback: str | None = None
    attempted: tuple[str, ...] = ()

    @property
    def inverse_target(self) -> str | None:
        """中断正向阶段优先撤回，其次是最后一个完成的阶段。"""
        return self.inflight or (self.completed[-1] if self.completed else None)

    @property
    def transition_started(self) -> bool:
        """仅完成生产预检还允许重新处理资格回执。"""
        return self.inflight is not None or self.rollback is not None or any(
            name != "production_preflight_passed" for name in self.completed
        )


def phase_progress(
    run: Mapping[str, Any], phases: tuple[DeploymentPhaseSpec[Any], ...], *, promotion: bool,
) -> PhaseProgress:
    """按登记顺序解析，不允许空缺、越过或额外证据，也不允许逆序游标越过在途阶段。"""
    prefix = "promotion_" if promotion else ""
    names = tuple(phase.name for phase in phases)
    completed = run.get(prefix + "completed_phases")
    evidence = run.get(prefix + "phase_evidence")
    inflight = run.get(prefix + "inflight_phase")
    if (
        not isinstance(completed, list) or tuple(completed) != names[:len(completed)]
        or not isinstance(evidence, dict)
        or (inflight is not None and (len(completed) == len(names) or inflight != names[len(completed)]))
        or not set(completed) <= evidence.keys() <= set(completed + ([] if inflight is None else [inflight]))
        or any(not isinstance(value, dict) for value in evidence.values())
    ):
        if promotion:
            raise _drift("promotion journal")
        raise control_error("RUN_JOURNAL_DRIFT", "candidate journal", "候选阶段、在途游标和证据不闭合",
                            "停止续跑并核对原始 run journal")
    progress = PhaseProgress(tuple(completed), inflight, MappingProxyType(evidence.copy()))
    if not promotion:
        return progress
    rollback = run.get("promotion_rollback_inflight_phase")
    deadlines = run.get("promotion_stage_deadlines_seconds")
    if rollback is not None and rollback != progress.inverse_target:
        raise _drift("promotion rollback inflight phase")
    if not isinstance(deadlines, dict) or not all(key in run for key in PROMOTION_FIELDS):
        raise _drift("promotion journal")
    count = len(deadlines)
    if (
        count < len(completed) + int(inflight is not None)
        or set(deadlines) != set(names[:count])
        or any(type(deadlines[p.name]) is not type(p.timeout_seconds)
               or deadlines[p.name] != p.timeout_seconds for p in phases[:count])
    ):
        raise _drift("promotion stage deadlines")
    return PhaseProgress(progress.completed, inflight, progress.evidence, rollback, names[:count])


class PromotionJournal:
    """唯一写入正式阶段的入口，每次转换都从同一份 run 读取当前事实。"""

    def __init__(self, run: dict[str, Any], phases: tuple[DeploymentPhaseSpec[Any], ...]) -> None:
        self._run = run
        self._phases = phases
        self.read()

    def read(self) -> PhaseProgress:
        return phase_progress(self._run, self._phases, promotion=True)

    def begin(self, phase: DeploymentPhaseSpec[Any]) -> str | None:
        """先登记截止时间和在途身份，再由执行器耐久写入，重放只允许原后继。"""
        state = self.read()
        index = len(state.completed)
        if state.rollback is not None or index >= len(self._phases) or self._phases[index] != phase:
            raise _drift("promotion inflight phase")
        self._run["promotion_stage_deadlines_seconds"][phase.name] = phase.timeout_seconds
        self._run["promotion_inflight_phase"] = phase.name
        return state.inflight

    def cancel_unpersisted_start(self, previous: str | None) -> None:
        """写入失败且尚未执行 action 时恢复原游标，保留已登记时限供失败恢复检查。"""
        state = self.read()
        if state.inflight is None or state.rollback is not None or previous not in (None, state.inflight):
            raise _drift("promotion inflight phase")
        self._run["promotion_inflight_phase"] = previous

    def record(self, evidence: Mapping[str, Any]) -> None:
        state = self.read()
        if state.inflight is None or state.rollback is not None:
            raise _drift("promotion phase evidence")
        self._run["promotion_phase_evidence"][state.inflight] = dict(evidence)

    def complete(self, name: str) -> None:
        state = self.read()
        if state.inflight != name or state.rollback is not None or name not in state.evidence:
            raise _drift("promotion phase evidence")
        self._run["promotion_completed_phases"].append(name)
        self._run["promotion_inflight_phase"] = None

    def begin_inverse(self, name: str) -> None:
        if name != self.read().inverse_target:
            raise _drift("promotion rollback inflight phase")
        self._run["promotion_rollback_inflight_phase"] = name

    def finish_inverse(self, name: str) -> None:
        state = self.read()
        if state.rollback != name:
            raise _drift("promotion rollback inflight phase")
        if state.inflight is None:
            self._run["promotion_completed_phases"].pop()
        else:
            self._run["promotion_inflight_phase"] = None
        self._run["promotion_phase_evidence"].pop(name, None)
        self._run["promotion_rollback_inflight_phase"] = None
