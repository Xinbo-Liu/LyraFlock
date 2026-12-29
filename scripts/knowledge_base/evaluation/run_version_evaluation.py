"""知识校准与版本评测的隔离执行入口；宿主核实际 stdin 进程后交付固定用途和最小描述。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from agent_contracts.deployment.runtime_layout import APPLICATION_EVALUATION_POSTGRES_SECRET_PATH
from agent_contracts.observability.failure_location import write_failure_location_v1
from knowledge_base.adapters.evaluation.execution_identity import read_evaluation_execution_input_v1


def main() -> int:
    """只接受原管道，失败只记脱敏位置；成功退出仅表示观察已保存、进程工作结束。"""
    try:
        execution = read_evaluation_execution_input_v1()
        # 宿主首先确认 Python 正在读取 fd0，确认后才允许应用装配与模型调用。
        from app.composition.knowledge_evaluation_runtime import run_installed_evaluation_v1

        run = asyncio.run(run_installed_evaluation_v1(
            execution, postgres_secret_file=Path(APPLICATION_EVALUATION_POSTGRES_SECRET_PATH),
        ))
        return 0 if run is None or run.execution_finished_at is not None and run.failure_code is None else 1
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        write_failure_location_v1(error)
        sys.stderr.write("evaluation_execution_failed\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
