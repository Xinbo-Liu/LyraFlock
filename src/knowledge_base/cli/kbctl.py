"""kbctl 控制台入口；解析与执行合同由应用层唯一实现。"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Sequence

from agent_contracts.observability.failure_location import write_failure_location_v1
from knowledge_base.application.control import kbctl_runtime as _runtime
from knowledge_base.application.control.kbctl_runtime import (
    KBCTL_SOFTWARE_ERROR_EXIT_CODE_V1,
    KbctlExecutionError,
)


def main(arguments: Sequence[str] | None = None) -> int:
    """装配生产依赖并执行一条固定 kbctl 命令。

    参数:
        arguments（Sequence[str] | None）表示显式命令参数；为空时读取进程 argv。

    返回:
        int: 成功返回 ``0``；合同、连接或操作失败返回稳定 CLI 退出码。
    """

    from knowledge_base.composition import (
        build_container_launcher_runtime_provider_v1,
        run_kbctl_v1,
    )

    selected_arguments = tuple(sys.argv[1:] if arguments is None else arguments)
    try:
        output = asyncio.run(
            run_kbctl_v1(
                selected_arguments,
                launcher_factory=build_container_launcher_runtime_provider_v1,
                execution_envelope=True,
            )
        )
    except KbctlExecutionError as error:
        sys.stderr.write(_runtime.render_kbctl_failure_v1(error.failure_code))
        if error.diagnostic_error is not None:
            write_failure_location_v1(error.diagnostic_error)
        return error.exit_code
    except Exception as error:
        sys.stderr.write(_runtime.render_kbctl_failure_v1("control_operation_failed"))
        write_failure_location_v1(error)
        return KBCTL_SOFTWARE_ERROR_EXIT_CODE_V1
    sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
