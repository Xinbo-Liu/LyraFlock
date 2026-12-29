"""核对工作台原生服务的进程身份，按已认证的维护动作加载实际执行器。"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1
from agent_contracts.observability.failure_location import write_failure_location_v1
from app.composition.workbench.installation import knowledge_host, load_bound_installation
from deploy.workbench_host.native_services import inspect_services_v1
from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
from knowledge_base.adapters.governance.application_binding import (
    open_application_runtime_binding_v1,
)


def main(*, installation_file: Path) -> int:
    """固定 root 助手不接收配置路径，不授权普通账户自行停止服务或提交维护证据。"""
    if sys.platform != "linux" or os.geteuid() != 0 or len(sys.argv) != 2:
        return 2
    try:
        request = decode_canonical_json_object_v1(
            sys.stdin.buffer.read(65_537), field_name="native maintenance request"
        )
        if (
            set(request) != {"installation_digest", "seconds", "payload"}
            or type(request["seconds"]) is not int
            or not 1 <= request["seconds"] <= 300
        ):
            raise ValueError("workbench_maintenance_request_invalid")
        deadline = time.clock_gettime(time.CLOCK_BOOTTIME) + max(0.5, request["seconds"] - 1)
        if sys.argv[1] in {"inventory", "purge-uploads", "purge-core", "observe-core"}:
            from deploy.workbench_host import native_erasure
            from knowledge_base.domain.governance.governed_deletion import ApplicationMaintenanceWindowV1
            task, _ = native_erasure.application_task_v1(request["payload"])
            sampled_boot = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
            remaining = ApplicationMaintenanceWindowV1.from_task_input(task).remaining_seconds_at(
                datetime.now(UTC),
                sampled_boot,
                Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip(),
            )
            deadline = min(deadline, sampled_boot / 1_000_000_000 + remaining)

        def budget() -> float:
            """原进程全流程共享剩余时间，不能在循环或外部命令上重新计时。"""
            remaining = deadline - time.clock_gettime(time.CLOCK_BOOTTIME)
            if remaining <= 0:
                raise TimeoutError("workbench_maintenance_deadline_exhausted")
            return remaining

        def expired(_signal: int, _frame: object) -> None:
            """中断阻塞读取，使子进程与锁沿原上下文释放。"""
            raise TimeoutError("workbench_maintenance_deadline_exhausted")

        signal.signal(signal.SIGALRM, expired)
        signal.signal(signal.SIGTERM, expired)
        signal.setitimer(signal.ITIMER_REAL, budget())
        installation = load_bound_installation(installation_file)
        with (
            bind_isolated_deployment_paths_v1(**knowledge_host(installation)) as paths,
            open_application_runtime_binding_v1(paths) as binding,
        ):
            if request["installation_digest"] != binding.installation_digest:
                raise ValueError("workbench_maintenance_installation_changed")
            action = sys.argv[1]
            if action == "inspect":
                if request["payload"] is not None:
                    raise ValueError("workbench_maintenance_payload_forbidden")
                result = inspect_services_v1(binding, installation=installation, budget=budget)
            elif action in {"inventory", "purge-uploads"}:
                result = asyncio.run(
                    native_erasure.inventory_v1(
                        binding,
                        installation,
                        paths,
                        payload=request["payload"],
                        purge=action == "purge-uploads",
                        budget=budget,
                    )
                )
            elif action in {"purge-core", "observe-core"}:
                result = asyncio.run(
                    native_erasure.core_inventory_v1(
                        binding,
                        installation,
                        paths,
                        payload=request["payload"],
                        observe=action == "observe-core",
                        budget=budget,
                    )
                )
            else:
                raise ValueError("workbench_maintenance_action_invalid")
            budget()
        sys.stdout.buffer.write(canonical_json_bytes_v1(result))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        write_failure_location_v1(error)
        return 1
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


if __name__ == "__main__":
    raise SystemExit(2)
