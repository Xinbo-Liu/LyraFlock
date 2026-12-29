"""宿主监督期间流式转发精确任务容器的安全事件；沿用容器缓冲，不建立第二份日志库。"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from agent_contracts.deployment.runtime_layout import HOST_DOCKER_EXECUTABLE_PATH
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.observability.failure_location import is_failure_location_record_v1, is_task_failure_receipt_v1
from agent_contracts.observability.phases import is_runtime_phase_record_v1, write_runtime_phase_v1


@contextmanager
def forward_task_logs_v1(docker: Path, container_id: str, operation_ref: str) -> Iterator[threading.Thread | None]:
    """一个跟随进程读取已核 full ID；非登记原文不出容器缓冲，关闭监督时终止并回收进程。"""
    if docker != Path(HOST_DOCKER_EXECUTABLE_PATH):
        write_runtime_phase_v1("service", "unknown", operation_ref=operation_ref, reason="log_forward_unavailable")
        yield None
        return
    process = None
    worker = None
    if re.fullmatch(r"[0-9a-f]{64}", container_id):
        try:
            process = subprocess.Popen((str(HOST_DOCKER_EXECUTABLE_PATH), "logs", "--follow", container_id),
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
        except OSError:
            write_runtime_phase_v1("service", "unknown", operation_ref=operation_ref, reason="log_forward_unavailable")
    if process is not None:
        worker = threading.Thread(target=_forward, args=(process, operation_ref), daemon=True,
                                  name="lyraflock-kb-safe-log-forwarder")
        try:
            worker.start()
        except (RuntimeError, OSError):
            worker = None
            write_runtime_phase_v1("service", "unknown", operation_ref=operation_ref, reason="log_forward_unavailable")
    try:
        yield worker
    finally:
        if process is not None:
            # 正常退出给缓冲中的最后一条事件一个有界排空机会；不增加业务等待期限。
            unavailable = False
            terminated = False
            try:
                if worker is not None:
                    worker.join(timeout=0.2)
                if process.poll() is None:
                    process.kill()
                    terminated = True
                code = process.wait(timeout=1)
                # kill 与自然退出可能竞争；只有实际 SIGKILL 退出才归为本 Owner 的主动终止。
                unavailable = code != 0 and not (terminated and code == -9)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                unavailable = True
            try:
                if worker is not None:
                    worker.join(timeout=1)
            except RuntimeError:
                unavailable = True
            try:
                if process.stdout is not None:
                    process.stdout.close()
            except (OSError, ValueError):
                unavailable = True
            if unavailable:
                write_runtime_phase_v1(
                    "service", "unknown", operation_ref=operation_ref, reason="log_forward_unavailable",
                )


def _forward(process: subprocess.Popen[bytes], operation_ref: str) -> None:
    """逐行闭集核验，最多 10000 条元数据；拒绝伪造为另一操作的阶段引用。"""
    assert process.stdout is not None
    unknown = False
    try:
        for index in range(10001):
            line = process.stdout.readline(262145)
            if not line:
                break
            if len(line) > 262144 or index == 10000:
                write_runtime_phase_v1(
                    "service", "unknown", operation_ref=operation_ref, reason="log_forward_truncated",
                )
                return
            try:
                value = loads_strict_json(line.decode("utf-8"))
            except ValueError:
                unknown = True
                continue
            if (is_failure_location_record_v1(value) or is_task_failure_receipt_v1(value) or
                    (is_runtime_phase_record_v1(value) and value.get("operation_ref") == operation_ref)):
                sys.stderr.write(json.dumps(value, separators=(",", ":")) + "\n")
                sys.stderr.flush()
            else:
                # 正常工作器结果回执属于业务协议，由原监督者核对，不当成未登记正文告警。
                if not (isinstance(value, dict) and set(value) == {"schema_version", "operation_ref", "result"}):
                    unknown = True
    except Exception:
        write_runtime_phase_v1("service", "unknown", operation_ref=operation_ref, reason="log_forward_unavailable")
    finally:
        if unknown:
            write_runtime_phase_v1("service", "unknown", operation_ref=operation_ref, reason="log_format_unregistered")
