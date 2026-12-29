"""按顺序注册部署阶段，向运行记录追加有界脱敏的失败证据。"""

from __future__ import annotations

import dataclasses
from typing import Any

from deploy.control_plane.attempts import (
    utc_now,
)
from deploy.control_plane.contracts import (
    CommandRunner,
    DeploymentControlError,
    DeploymentPhaseSpec,
)
from deploy.control_plane.local_io import (
    SubprocessCommandRunner,
)


def linear_phase_registry[PhaseExecutorT](
    *phases: DeploymentPhaseSpec[PhaseExecutorT],
) -> tuple[DeploymentPhaseSpec[PhaseExecutorT], ...]:
    """从单一登记顺序派生每个阶段的唯一直接前置阶段。

    参数:
        phases（DeploymentPhaseSpec[PhaseExecutorT]）表示按执行顺序登记且尚未派生前置关系的阶段。

    返回:
        tuple[DeploymentPhaseSpec[PhaseExecutorT], ...]: 已把相邻关系写入 ``predecessor`` 的不可变阶段链。
    """

    return tuple(
        dataclasses.replace(
            phase,
            predecessor=phases[index - 1].name if index else None,
        )
        for index, phase in enumerate(phases)
    )


def append_failure_evidence(
    run: dict[str, Any],
    *,
    phase_name: str,
    error: BaseException,
    runner: CommandRunner,
) -> None:
    """向 journal 追加有界脱敏失败摘要，且不保存 argv、环境或原始 stderr。

    参数:
        run（dict[str, Any]）表示当前候选或正式事务的可变 journal。
        phase_name（str）表示发生失败的登记阶段身份。
        error（BaseException）表示阶段抛出的控制错误或未归类异常。
        runner（CommandRunner）表示可能持有最近外部命令脱敏证据的执行器。
    """

    codes = (
        [item.code for item in error.diagnostics]
        if isinstance(error, DeploymentControlError)
        else ["UNCLASSIFIED_PHASE_FAILURE"]
    )
    external = runner.last_failure_evidence if isinstance(runner, SubprocessCommandRunner) else None
    failures = run.setdefault("failure_evidence", [])
    if not isinstance(failures, list):
        failures = []
        run["failure_evidence"] = failures
    failures.append(
        {
            "phase": phase_name,
            "recorded_at": utc_now(),
            "error_codes": codes[:20],
            "exit_code": external.exit_code if external is not None else None,
            "summary": list(external.summary) if external is not None else [],
            "summary_line_count": len(external.summary) if external is not None else 0,
            "summary_truncated": external.truncated if external is not None else False,
            "timeout_kind": external.timeout_kind if external is not None else None,
        }
    )
    del failures[:-20]
