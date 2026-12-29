"""部署控制面的有界命令、稳定 JSON、受保护文件与原子写入原语。"""

from __future__ import annotations

import contextlib
import hashlib
import math
import os
import re
import secrets
import shutil
import stat
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from agent_contracts.deployment.layout import (
    DeploymentLayout,
)
from agent_contracts.deployment.python_runtime import (
    PythonRuntimeContractError,
    PythonRuntimeVersion,
    isolated_python_environment,
    require_current_python_runtime,
)
from agent_contracts.deployment.release import (
    DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.observability.diagnostics import sanitize_diagnostic_text
from deploy.bounded_subprocess import (
    BoundedProcessExecutable,
    BoundedProcessProgress,
    BoundedProcessTimeoutKind,
    RegisteredPythonExecutable,
    run_bounded_process,
)
from deploy.buildx_client import project_buildx_arguments
from deploy.control_plane.contracts import (
    CommandExecutionPolicy,
    CommandProgress,
    CommandRunner,
    CompletedCommand,
    DeploymentControlError,
    Diagnostic,
)
from deploy.control_plane.diagnostics import (
    control_error,
)
from deploy.host_file_security import (
    canonical_directory_metadata as _canonical_directory_metadata,
)
from deploy.host_file_security import (
    is_root_exclusive_entry as _is_root_exclusive_entry,
)
from deploy.host_file_security import (
    read_stable_bytes as _read_stable_bytes,
)
from deploy.host_file_security import (
    same_stable_file_identity as _same_stable_file_identity,
)
from deploy.host_file_security import (
    validate_root_exclusive_directory_chain as _validate_root_exclusive_directory_chain,
)
from deploy.json_contract import canonical_json_bytes
from host_filesystem.durability import fsync_directory as _fsync_directory
from host_filesystem.file_identity import chmod_directory_nofollow, rename_noreplace_at_v1
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.operations.edge_security.runtime import (
    DEPLOYMENT_ENV_MAX_BYTES,
    DeploymentEnvironmentSyntaxError,
    EdgeSecurityError,
    parse_deployment_environment_text,
    validate_host_control_environment,
)

PLAN_ID_HEX_LENGTH: Final[int] = 32
PLAN_ID_PATTERN: Final[re.Pattern[str]] = re.compile(rf"[0-9a-f]{{{PLAN_ID_HEX_LENGTH}}}")
SHA256_HEX_PATTERN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_MAX_FAILURE_SUMMARY_LINES: Final[int] = 200
_MAX_FAILURE_SUMMARY_BYTES: Final[int] = 256 * 1024
_MAX_FAILURE_SOURCE_LINE_BYTES: Final[int] = 64 * 1024
_OVERSIZED_FAILURE_LINE: Final[str] = "[REDACTED_OVERSIZED_LINE]"
_MAX_COMMAND_OUTPUT_BYTES: Final[int] = 16 * 1024 * 1024
_MAX_JSON_BYTES: Final[int] = 3 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _ExternalFailureEvidence:
    """不含 argv、环境或原始输出的最近一次外部命令失败摘要。"""

    exit_code: int
    summary: tuple[str, ...]
    truncated: bool
    timeout_kind: str | None = None


def _external_failure_summary(*streams: str) -> tuple[tuple[str, ...], bool]:
    """生成最多 200 行/256 KiB 的脱敏外部失败摘要。

    参数:
        streams（str）表示一个或多个外部命令输出流，不包含 argv 或环境。

    返回:
        tuple[tuple[str, ...], bool]: 脱敏后的有界行元组及是否发生行数/字节截断的标记。
    """

    result: list[str] = []
    consumed = 0
    truncated = False
    stop = False
    for stream in streams:
        offset = 0
        while offset < len(stream):
            if len(result) >= _MAX_FAILURE_SUMMARY_LINES:
                truncated = True
                stop = True
                break
            separator = stream.find("\n", offset)
            line_end = len(stream) if separator < 0 else separator
            content_end = line_end - 1 if line_end > offset and stream[line_end - 1] == "\r" else line_end
            raw_character_count = content_end - offset
            if raw_character_count > _MAX_FAILURE_SOURCE_LINE_BYTES:
                line = _OVERSIZED_FAILURE_LINE
                truncated = True
            else:
                raw_line = stream[offset:content_end]
                if len(raw_line.encode("utf-8", errors="replace")) > _MAX_FAILURE_SOURCE_LINE_BYTES:
                    line = _OVERSIZED_FAILURE_LINE
                    truncated = True
                else:
                    line = sanitize_diagnostic_text(raw_line)
            encoded = line.encode("utf-8", errors="replace")
            remaining = _MAX_FAILURE_SUMMARY_BYTES - consumed
            if remaining <= 0:
                truncated = True
                stop = True
                break
            if len(encoded) > remaining:
                line = encoded[:remaining].decode("utf-8", errors="ignore")
                encoded = line.encode("utf-8")
                truncated = True
                stop = True
            result.append(line)
            consumed += len(encoded)
            if stop:
                break
            offset = len(stream) if separator < 0 else separator + 1
        if stop:
            break
    while result and len(canonical_json_bytes(result)) > _MAX_FAILURE_SUMMARY_BYTES:
        result.pop()
        truncated = True
    return tuple(result), truncated


class SubprocessCommandRunner:
    """使用标准库 subprocess 实现的生产命令执行器。"""

    def __init__(
        self,
        *,
        control_environment: Mapping[str, str],
        command_timeout_seconds: int = DEPLOYMENT_TRANSACTION_EXTERNAL_COMMAND_TIMEOUT_SECONDS,
        progress_reporter: Callable[[CommandProgress], None] | None = None,
    ) -> None:
        """冻结规范宿主命令环境并设置默认有界执行时间。

        参数:
            control_environment（Mapping[str, str]）表示策略登记的最小 PATH、UTF-8 locale 与本地
                Docker context 闭集。
            command_timeout_seconds（int）表示未被事务阶段缩短时的正整数超时秒数。
            progress_reporter（Callable[[CommandProgress], None] | None）表示可选的脱敏人工进度出口。

        异常:
            DeploymentControlError: 环境键值或 PATH 文本不是唯一策略生成器的规范结果时抛出。
            ValueError: 默认超时不是正整数时抛出。
        """

        try:
            environment = validate_host_control_environment(control_environment)
        except EdgeSecurityError as exc:
            raise DeploymentControlError(
                Diagnostic(
                    "CONTROL_EXECUTABLE_UNTRUSTED",
                    "runtime-policy.systemd.control_path",
                    "宿主控制环境不能形成规范的最小执行闭集",
                    "重新从已校验 runtime-policy 生成宿主控制环境",
                ),
                human_locations=exc.diagnostic_paths,
            ) from exc
        if type(command_timeout_seconds) is not int or command_timeout_seconds <= 0:
            raise ValueError("外部命令默认超时必须为正整数")
        self._control_environment = MappingProxyType(environment)
        self.command_timeout_seconds = command_timeout_seconds
        self._progress_reporter = progress_reporter
        self._command_timeout_limit: Callable[[], float | None] | None = None
        self._last_failure_evidence: _ExternalFailureEvidence | None = None

    @property
    def control_environment(self) -> Mapping[str, str]:
        """返回构造时冻结的只读最小宿主命令环境。

        返回:
            Mapping[str, str]: 只含策略 PATH、固定 UTF-8 locale 与本地 Docker context 的不可变映射。
        """

        return self._control_environment

    @contextlib.contextmanager
    def limit_command_timeout(
        self,
        timeout_provider: Callable[[], float | None],
    ) -> Iterator[None]:
        """在事务作用域内按每条命令启动时的剩余预算收窄超时。

        参数:
            timeout_provider（Callable[[], float | None]）表示每次命令启动前重新计算的剩余秒数；
            ``None`` 表示只使用执行器默认上限。

        返回:
            Iterator[None]: 进入作用域后启用动态上限，退出时恢复此前的上限提供器。
        """

        previous = self._command_timeout_limit
        self._command_timeout_limit = timeout_provider
        try:
            yield
        finally:
            self._command_timeout_limit = previous

    def clear_failure_evidence(self) -> None:
        """在进入新事务阶段前清除上一阶段的外部失败摘要。"""

        self._last_failure_evidence = None

    @contextlib.contextmanager
    def preserve_failure_evidence(self) -> Iterator[None]:
        """清理成功时恢复原始失败证据；清理抛错时保留该清理失败的证据。"""

        previous = self._last_failure_evidence
        yield
        self._last_failure_evidence = previous

    @property
    def last_failure_evidence(self) -> _ExternalFailureEvidence | None:
        """读取当前阶段最近一次外部命令失败的脱敏摘要。

        返回:
            _ExternalFailureEvidence | None: 启动、回收、超时、管道、编码、容量或退出码失败已经记录时返回
            有界证据，否则返回 ``None``。
        """

        return self._last_failure_evidence

    def _record_external_failure(
        self,
        *,
        exit_code: int,
        stdout: str,
        stderr: str,
        output_truncated: bool = False,
        timeout_kind: BoundedProcessTimeoutKind | None = None,
    ) -> None:
        """记录一次不包含命令参数和环境的有界失败摘要。

        参数:
            exit_code（int）表示实际进程退出码，或执行器为启动/回收、超时、管道、编码、容量失败
                合成的状态码；合成值不证明子进程已经退出。
            stdout（str）表示外部命令标准输出文本。
            stderr（str）表示外部命令标准错误文本。
            output_truncated（bool）表示失败输出是否仅保留部分内容或未完整取得。
            timeout_kind（BoundedProcessTimeoutKind | None）表示总时长或无活动超时原因。
        """

        summary, truncated = _external_failure_summary(stdout, stderr)
        self._last_failure_evidence = _ExternalFailureEvidence(
            exit_code=exit_code,
            summary=summary,
            truncated=truncated or output_truncated,
            timeout_kind=timeout_kind.value if timeout_kind is not None else None,
        )

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
        execution_policy: CommandExecutionPolicy | None = None,
    ) -> CompletedCommand:
        """以无 shell、无标准输入方式执行一条受控外部命令。

        参数:
            args（Sequence[str]）表示已经按参数边界拆分且不含 NUL 的命令。
            cwd（Path | None）表示可选工作目录；``None`` 时继承当前进程目录。
            env（Mapping[str, str] | None）表示当前 Python 原语专用的可选完整隔离环境；``None`` 时使用
                构造执行器时冻结的策略环境，其他外部原语不得覆盖。
            check（bool）表示非零退出码是否立即转换为稳定部署诊断。
            execution_policy（CommandExecutionPolicy | None）表示该命令专用的硬上限、无活动上限和心跳。

        返回:
            CompletedCommand: 命令参数、退出码以及受控标准输出和错误输出；完整未截断结果保证为
            严格 UTF-8，截断失败结果仅供有界失败证据使用。

        异常:
            DeploymentControlError: 参数结构非法、宿主 executable 不受信或要求成功的命令返回非零时抛出。
        """

        if not args or any(not isinstance(item, str) or "\x00" in item for item in args):
            raise DeploymentControlError(
                Diagnostic(
                    "COMMAND_ARGUMENT_INVALID",
                    "command",
                    "外部命令参数结构非法",
                    "只通过部署阶段注册表传入无 NUL 的独立参数",
                )
            )
        executable = args[0]
        trailing_arguments = args[1:]
        try:
            executable_primitive = (
                executable if isinstance(executable, RegisteredPythonExecutable) else
                BoundedProcessExecutable.CURRENT_PYTHON if executable == sys.executable else
                BoundedProcessExecutable(executable)
            )
        except ValueError as exc:
            raise DeploymentControlError(
                Diagnostic(
                    "COMMAND_EXECUTABLE_UNREGISTERED",
                    "command",
                    "外部命令不属于部署控制面的闭合执行原语",
                    "从受控 Docker、Git、路由、systemd 或登记的 Python 解释器原语调用",
                )
            ) from exc
        if env is not None and not (executable_primitive is BoundedProcessExecutable.CURRENT_PYTHON
                                    or isinstance(executable_primitive, RegisteredPythonExecutable)):
            raise DeploymentControlError(
                Diagnostic(
                    "COMMAND_ENVIRONMENT_OVERRIDE_INVALID",
                    "command",
                    "只有登记的 Python 解释器原语可以使用专用隔离环境",
                    "其他宿主命令使用策略登记的最小控制环境",
                )
            )
        if env is not None and (
            not env
            or any(
                not isinstance(key, str)
                or not isinstance(value, str)
                or not key
                or "=" in key
                or any(character in key or character in value for character in "\x00\r\n")
                for key, value in env.items()
            )
        ):
            raise DeploymentControlError(
                Diagnostic(
                    "COMMAND_ENVIRONMENT_INVALID",
                    "command",
                    "Python 隔离环境包含非法键值",
                    "只使用控制面生成的完整隔离环境",
                )
            )
        if (executable_primitive is BoundedProcessExecutable.DOCKER
                and trailing_arguments and trailing_arguments[0] == "buildx"):
            try:
                trailing_arguments = project_buildx_arguments(REPOSITORY_ROOT, tuple(trailing_arguments))
            except (OSError, ValueError, RuntimeError) as exc:
                raise DeploymentControlError(Diagnostic(
                    "PROJECT_BUILDX_CLIENT_INVALID", "project Buildx",
                    "项目 Buildx 原件或执行身份的客户端未通过完整性与权限核验",
                    "通过 scripts.operations.container.install_buildx 安装当前离线锁定工具；先定位既有漂移",
                )) from exc
        command_timeout = float(
            execution_policy.hard_timeout_seconds if execution_policy is not None else self.command_timeout_seconds
        )
        if self._command_timeout_limit is not None:
            current_limit = self._command_timeout_limit()
            if current_limit is not None:
                if (
                    isinstance(current_limit, bool)
                    or not isinstance(current_limit, int | float)
                    or not math.isfinite(current_limit)
                    or current_limit <= 0
                ):
                    raise AssertionError("事务命令剩余预算必须为有限正数")
                command_timeout = min(command_timeout, float(current_limit))
        heartbeat_callback: Callable[[BoundedProcessProgress], None] | None = None
        if (
            execution_policy is not None
            and execution_policy.heartbeat_interval_seconds is not None
            and execution_policy.progress_label is not None
            and self._progress_reporter is not None
        ):
            progress_label = execution_policy.progress_label
            progress_reporter = self._progress_reporter

            def heartbeat_callback(progress: BoundedProcessProgress) -> None:
                """把底层计时投影为不含 argv 与输出内容的登记任务进度。

                参数:
                    progress（BoundedProcessProgress）表示有界执行器生成的单调计时快照。
                """

                progress_reporter(
                    CommandProgress(
                        operation=progress_label,
                        elapsed_seconds=int(progress.elapsed_seconds),
                        idle_seconds=int(progress.idle_seconds),
                    )
                )

        try:
            completed = run_bounded_process(
                executable_primitive,
                trailing_arguments,
                cwd=cwd,
                env=self._control_environment if env is None else env,
                timeout_seconds=command_timeout,
                maximum_stdout_bytes=_MAX_COMMAND_OUTPUT_BYTES,
                maximum_stderr_bytes=_MAX_COMMAND_OUTPUT_BYTES,
                inactivity_timeout_seconds=(
                    execution_policy.inactivity_timeout_seconds if execution_policy is not None else None
                ),
                failure_tail_bytes=_MAX_FAILURE_SUMMARY_BYTES,
                heartbeat_interval_seconds=(
                    execution_policy.heartbeat_interval_seconds
                    if heartbeat_callback is not None and execution_policy is not None
                    else None
                ),
                heartbeat_callback=heartbeat_callback,
            )
        except EdgeSecurityError as exc:
            raise DeploymentControlError(
                Diagnostic(
                    "CONTROL_EXECUTABLE_UNTRUSTED",
                    executable,
                    "宿主控制命令不能证明来自 root 独占的登记 PATH",
                    "恢复 runtime-policy 登记目录和可执行文件的 root 所有权与不可写权限",
                ),
                human_locations=exc.diagnostic_paths,
            ) from exc
        except ValueError as exc:
            if not isinstance(executable_primitive, RegisteredPythonExecutable):
                raise
            raise DeploymentControlError(
                Diagnostic(
                    "CONTROL_EXECUTABLE_UNTRUSTED", "registered Python",
                    "实例登记的 Python 解释器不符合受控执行文件要求",
                    "核对实例登记、解释器目标及其受保护目录",
                )
            ) from exc
        except OSError as exc:
            exit_code = 127 if isinstance(exc, FileNotFoundError) else 126
            self._record_external_failure(
                exit_code=exit_code,
                stdout="",
                stderr="",
            )
            raise DeploymentControlError(
                Diagnostic(
                    "EXTERNAL_COMMAND_PROCESS_FAILED",
                    args[0],
                    "受控外部命令的启动或回收失败",
                    "保留阶段证据，核对宿主工具、工作目录及进程状态；确认阶段结果后再恢复原事务",
                )
            ) from exc
        evidence_stdout = (completed.stdout_tail or completed.stdout).decode("utf-8", errors="replace")
        evidence_stderr = (completed.stderr_tail or completed.stderr).decode("utf-8", errors="replace")
        output_truncated = completed.stdout_truncated or completed.stderr_truncated
        failure_evidence_truncated = output_truncated or any(
            tail and len(complete) > len(tail)
            for complete, tail in (
                (completed.stdout, completed.stdout_tail),
                (completed.stderr, completed.stderr_tail),
            )
        )
        if completed.timed_out:
            self._record_external_failure(
                exit_code=124,
                stdout=evidence_stdout,
                stderr=evidence_stderr,
                output_truncated=True,
                timeout_kind=completed.timeout_kind,
            )
            raise DeploymentControlError(
                Diagnostic(
                    "EXTERNAL_COMMAND_TIMEOUT",
                    args[0],
                    (
                        "受控外部命令持续无进展并超过活动期限"
                        if completed.timeout_kind is BoundedProcessTimeoutKind.INACTIVITY
                        else "受控外部命令超过当前阶段期限"
                    ),
                    "保留阶段证据并核对宿主工具、命令进展与当前执行期限",
                )
            )
        if not completed.capture_complete:
            self._record_external_failure(
                exit_code=125,
                stdout=evidence_stdout,
                stderr=evidence_stderr,
                output_truncated=True,
            )
            raise DeploymentControlError(
                Diagnostic(
                    "EXTERNAL_COMMAND_OUTPUT_INCOMPLETE",
                    args[0],
                    "受控外部命令的输出管道未能完整收口",
                    "保留阶段证据并核对宿主进程及其继承管道",
                )
            )
        if output_truncated:
            stdout = evidence_stdout
            stderr = evidence_stderr
        else:
            try:
                stdout = completed.stdout.decode("utf-8", errors="strict")
                stderr = completed.stderr.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                self._record_external_failure(
                    exit_code=completed.returncode if completed.returncode != 0 else 65,
                    stdout=evidence_stdout,
                    stderr=evidence_stderr,
                    output_truncated=failure_evidence_truncated,
                )
                raise DeploymentControlError(
                    Diagnostic(
                        "EXTERNAL_COMMAND_OUTPUT_ENCODING_INVALID",
                        args[0],
                        "受控外部命令返回了非 UTF-8 输出",
                        "保留脱敏阶段证据并修复宿主工具的输出编码；不得消费替换后的结构化结果",
                    )
                ) from exc
        result = CompletedCommand(
            tuple(args),
            completed.returncode,
            stdout,
            stderr,
            completed.stdout_truncated,
            completed.stderr_truncated,
        )
        if result.returncode != 0:
            self._record_external_failure(
                exit_code=result.returncode,
                stdout=evidence_stdout,
                stderr=evidence_stderr,
                output_truncated=failure_evidence_truncated,
            )
        if check and result.returncode != 0:
            raise DeploymentControlError(
                Diagnostic(
                    "EXTERNAL_COMMAND_FAILED",
                    args[0],
                    "受控外部命令未成功完成",
                    "根据阶段证据检查宿主能力或输入漂移；不要改用 shell 绕过",
                )
            )
        if result.returncode == 0 and output_truncated:
            self._record_external_failure(
                exit_code=75,
                stdout=result.stdout,
                stderr=result.stderr,
                output_truncated=True,
            )
            raise DeploymentControlError(
                Diagnostic(
                    "EXTERNAL_COMMAND_OUTPUT_LIMIT_EXCEEDED",
                    args[0],
                    "受控外部命令成功，但输出超过控制面固定内存上限",
                    "先核对已执行动作与阶段证据，修复输出后按当前事务状态接续；不得消费不完整结果",
                )
            )
        return result


def sha256_bytes(value: bytes) -> str:
    """计算稳定字节序列的 SHA-256 摘要。

    参数:
        value（bytes）表示需要绑定到 plan 或证据的原始字节。

    返回:
        str: 64 位小写十六进制 SHA-256 摘要。
    """

    return hashlib.sha256(value).hexdigest()


def single_inspect_document(payload: str) -> dict[str, object]:
    """严格解析 Docker inspect 输出，要求顶层数组只有一个对象。

    参数:
        payload（str）表示 Docker image/container inspect 的 JSON 输出。

    返回:
        dict[str, object]: 顶层数组中唯一的对象。

    异常:
        ValueError: JSON 非法、含重复键或非有限数、结构过深、顶层不是单对象数组时抛出。
    """

    value = loads_strict_json(payload)
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
        raise ValueError("Docker inspect 必须返回唯一对象")
    return value[0]


def output_identifiers(payload: str) -> tuple[str, ...]:
    """从 ``*-q`` 输出取得全部非空对象标识，不把多行合并成一个标识。

    参数:
        payload（str）表示 Docker 查询逐行返回的对象标识文本。

    返回:
        tuple[str, ...]: 保持输出顺序、去除行外围空白的非空对象标识。
    """

    return tuple(identifier for line in payload.splitlines() if (identifier := line.strip()))


def path_entry_exists(path: Path) -> bool:
    """按目录项本身判断路径是否存在，断链也视为存在。

    参数:
        path（Path）表示不得通过 ``Path.exists`` 跟随链接的受控路径。

    返回:
        bool: 目录项缺失时为假；普通文件、目录、链接或其他对象均为真。

    异常:
        DeploymentControlError: 除目录项缺失外的元数据读取失败时抛出稳定诊断。
    """

    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise control_error(
            "CONTROL_PATH_UNAVAILABLE",
            path.name,
            "受控路径目录项状态不可读取",
            "修复父目录权限或文件系统状态后重试",
        ) from exc
    return True


def _is_executor_exclusive_entry(metadata: os.stat_result) -> bool:
    """判断一个对象是否只能由当前受信控制进程身份改写。

    参数:
        metadata（os.stat_result）表示通过 no-follow 查询取得的对象元数据。

    返回:
        bool: 非 POSIX 宿主不声明 Unix 所有权语义；POSIX 上所有者等于有效用户且无组/其他写权限时为真。
    """

    effective_user_id = getattr(os, "geteuid", None)
    return os.name != "posix" or (
        callable(effective_user_id)
        and metadata.st_uid == effective_user_id()
        and not metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    )


def validate_source_parent_chain(
    source_root: Path,
    source_file: Path,
    validated_directories: set[Path],
) -> None:
    """复核跟踪文件从源码根到直接父目录的不可替换目录链。

    参数:
        source_root（Path）表示已经规范化的待发布源码根。
        source_file（Path）表示位于源码根内的跟踪文件。
        validated_directories（set[Path]）表示本次快照中已经复核的目录缓存。

    异常:
        OSError: 文件越界，或任一级目录存在链接、别名、非目录、非 root 所有或可被其他用户改写时抛出。
    """

    try:
        relative_parent = source_file.parent.relative_to(source_root)
    except ValueError as exc:
        raise OSError from exc
    current = source_root
    if current not in validated_directories:
        metadata = _canonical_directory_metadata(current)
        if not _is_root_exclusive_entry(metadata):
            raise OSError
        validated_directories.add(current)
    for component in relative_parent.parts:
        current /= component
        if current in validated_directories:
            continue
        metadata = _canonical_directory_metadata(current)
        if not _is_root_exclusive_entry(metadata):
            raise OSError
        validated_directories.add(current)


def read_entire_stable_file(path: Path) -> bytes:
    """稳定读取当前普通文件的完整内容。

    参数:
        path（Path）表示必须在读取期间保持身份不变的文件。

    返回:
        bytes: 以读取前文件大小为边界取得的全部字节。
    """

    return _read_stable_bytes(path, maximum_bytes=path.lstat().st_size)


def load_json_file(path: Path, *, label: str) -> dict[str, Any]:
    """稳定读取一个有界、无链接 JSON object。

    参数:
        path（Path）表示待解析机器真源的绝对或仓库相对路径。
        label（str）表示错误输出使用且不包含真实路径值的定位名称。

    返回:
        dict[str, Any]: 拒绝重复键和非有限数后的 JSON 顶层对象。

    异常:
        DeploymentControlError: 文件身份、大小、编码、JSON 结构或顶层类型不合规时抛出。
    """

    try:
        raw = _read_stable_bytes(path, maximum_bytes=_MAX_JSON_BYTES)
        value = loads_strict_json(raw.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise control_error(
            "JSON_INPUT_INVALID",
            label,
            "机器配置不是稳定、无重复键的有界 UTF-8 JSON object",
            "恢复本次读取的原始文件，核对文件身份及有界、无重复键的 UTF-8 JSON 对象格式后重试",
            human_locations=(path.as_posix(),),
        ) from exc
    if not isinstance(value, dict):
        raise control_error(
            "JSON_INPUT_INVALID",
            label,
            "机器配置顶层不是 object",
            "恢复本次读取的原始文件，核对文件身份及有界、无重复键的 UTF-8 JSON 对象格式后重试",
            human_locations=(path.as_posix(),),
        )
    return value


def parse_env_file(path: Path, *, label: str) -> dict[str, str]:
    """解析不执行展开、替换或命令求值的受限 env 文本。

    参数:
        path（Path）表示必须稳定、无链接且有界的 UTF-8 env 文件。
        label（str）表示诊断中使用的脱敏输入名称。

    返回:
        dict[str, str]: 保持文件顺序、键唯一且仅剥离成对外层引号的环境映射。

    异常:
        DeploymentControlError: 文件、行、键或值违反受限 env 语法时抛出。
    """

    try:
        raw = _read_stable_bytes(path, maximum_bytes=DEPLOYMENT_ENV_MAX_BYTES)
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise control_error(
            "ENV_FILE_INVALID",
            label,
            "env 文件必须是无链接、有界、稳定的 UTF-8 普通文件",
            "修复文件身份、编码或大小后重试",
            human_locations=(path.as_posix(),),
        ) from exc
    return parse_env_text(text, label=label, path=path)


def parse_env_text(text: str, *, label: str, path: Path | None = None) -> dict[str, str]:
    """解析已由所属读取边界取得的 env 文本，不执行展开、替换或命令求值。"""

    try:
        return parse_deployment_environment_text(text)
    except DeploymentEnvironmentSyntaxError as exc:
        raise control_error(
            exc.code, exc.key or label, str(exc), exc.remediation,
            human_locations=(path.as_posix(),) if path is not None else (),
        ) from exc


def render_env(values: Mapping[str, str]) -> bytes:
    """以稳定键顺序渲染 Docker Compose env 文件。

    参数:
        values（Mapping[str, str]）表示已经通过 Profile 和 Settings 契约解析的完整环境。

    返回:
        bytes: 使用 UTF-8、稳定键顺序和受限单引号规则生成的 env 内容。

    异常:
        DeploymentControlError: 值含 ASCII 控制字符、单引号、美元符号，或需引号且以奇数个反斜杠结尾时
            抛出。
    """

    lines: list[str] = []
    for key in sorted(values):
        value = values[key]
        quoted = value.startswith('"') or any(character.isspace() or character == "#" for character in value)
        if any(ord(character) < 32 or ord(character) == 127 or character in "'$" for character in value) or (
            quoted and (len(value) - len(value.rstrip("\\"))) % 2
        ):
            raise control_error(
                "ENV_VALUE_NOT_RENDERABLE",
                key,
                "配置值不符合部署与 Compose 共用的受限 env 规则",
                "移除 ASCII 控制字符、单引号或美元符号；需引号的值不能以奇数个反斜杠结尾",
            )
        rendered = f"'{value}'" if quoted else value
        lines.append(f"{key}={rendered}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def file_state_digest(path: Path) -> str:
    """摘要一个可缺失但不得链接的活动状态文件。

    参数:
        path（Path）表示 release 指针或同类单文件状态。

    返回:
        str: 文件内容 SHA-256；文件缺失时返回固定缺失摘要。

    异常:
        DeploymentControlError: 路径存在但不是稳定单链接普通文件时抛出。
    """

    if not path_entry_exists(path):
        return sha256_bytes(b"absent")
    try:
        metadata = path.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
            raise OSError
        return sha256_bytes(read_entire_stable_file(path))
    except OSError as exc:
        raise control_error(
            "ACTIVE_RELEASE_POINTER_INVALID",
            "current release",
            "活动 release 指针不是稳定普通文件",
            "由 edge install 事务恢复规范指针",
            human_locations=(path.as_posix(),),
        ) from exc


def ensure_private_directory_chain(
    trusted_root: Path,
    target: Path,
) -> None:
    """在受信根内逐级建立并持久化当前控制身份独占的目录链。

    参数:
        trusted_root（Path）表示已存在且不得由其他身份改写的边界目录。
        target（Path）表示等于该根或位于其下的目标目录。

    异常:
        DeploymentControlError: 根、目标、父链、owner、mode 或目录持久化不满足契约时抛出。
    """

    root = Path(os.path.abspath(trusted_root))
    destination = Path(os.path.abspath(target))
    try:
        relative = destination.relative_to(root)
        root_metadata = _canonical_directory_metadata(root)
        if not _is_executor_exclusive_entry(root_metadata):
            raise OSError
        current = root
        for component in relative.parts:
            current /= component
            try:
                current.lstat()
            except FileNotFoundError:
                current.mkdir(mode=0o700)
                if os.name == "posix":
                    chmod_directory_nofollow(current, 0o700)
                _fsync_directory(current.parent)
            metadata = _canonical_directory_metadata(current)
            if not _is_executor_exclusive_entry(metadata) or (
                os.name == "posix" and stat.S_IMODE(metadata.st_mode) != 0o700
            ):
                raise OSError
    except (OSError, ValueError) as exc:
        raise control_error(
            "PRIVATE_DIRECTORY_INVALID",
            target.name,
            "受控目录不在登记根内或无法保持控制进程独占",
            "恢复规范无链接目录及当前控制身份的独占权限后重试",
        ) from exc


def atomic_write_temporary_path(path: Path) -> Path:
    """派生同目录、固定长度随机名；写入和路径预检共用这份动态文件名规则。"""

    return path.with_name(f".{path.name}.{secrets.token_hex(16)}.partial")


def atomic_write(
    path: Path, content: bytes, *, mode: int, owner: tuple[int, int] | None = None,
    replace_existing: bool = True,
) -> None:
    """nofollow、同目录原子写入并 fsync 文件及目录。

    参数:
        path（Path）表示需要创建或替换且父目录已由对应布局阶段建立的受控文件。
        content（bytes）表示写入临时文件并一次替换的完整内容。
        mode（int）表示目标文件的精确权限位。
        owner（tuple[int, int] | None）表示可选运行叶子的 UID/GID，在发布临时文件前设置。
        replace_existing（bool）表示是否替换既有目标；为假时由内核原子拒绝名称碰撞。

    异常:
        DeploymentControlError: 父链、目标身份、权限设置、写入、同步或替换失败时抛出。
    """

    target = Path(os.path.abspath(path))
    parent = target.parent
    try:
        parent_metadata = parent.lstat()
        if (
            stat.S_ISLNK(parent_metadata.st_mode)
            or not stat.S_ISDIR(parent_metadata.st_mode)
            or parent.resolve(strict=True) != parent
            or not _is_executor_exclusive_entry(parent_metadata)
        ):
            raise OSError
        try:
            target_metadata = target.lstat()
        except FileNotFoundError:
            target_metadata = None
        if target_metadata is not None and (
            stat.S_ISLNK(target_metadata.st_mode)
            or not stat.S_ISREG(target_metadata.st_mode)
            or target_metadata.st_nlink != 1
        ):
            raise OSError
        temporary = atomic_write_temporary_path(target)
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            with os.fdopen(descriptor, "wb", closefd=True) as stream:
                if owner is not None:
                    os.fchown(stream.fileno(), *owner)
                file_chmod = getattr(os, "fchmod", None)
                if callable(file_chmod):
                    file_chmod(stream.fileno(), mode)
                else:
                    os.chmod(temporary, mode)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            if replace_existing:
                os.replace(temporary, target)
            elif os.name == "nt":
                os.rename(temporary, target)
            else:
                parent_descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    rename_noreplace_at_v1(parent_descriptor, temporary.name, parent_descriptor, target.name)
                finally:
                    os.close(parent_descriptor)
            _fsync_directory(parent)
        finally:
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()
    except OSError as exc:
        raise control_error(
            "ATOMIC_WRITE_FAILED",
            path.name,
            "受控文件无法原子持久化",
            "核对目录 owner、mode、磁盘空间及文件身份；创建新文件时使用未被占用的目标名称",
        ) from exc


def ensure_control_layout(layout: DeploymentLayout) -> None:
    """创建并复核 root-only 部署控制目录闭集。

    参数:
        layout（DeploymentLayout）表示由唯一部署根派生的全部受控目录。

    异常:
        DeploymentControlError: 目录是链接、类型错误、父链有别名或 POSIX owner 不是 root 时抛出。
    """

    try:
        _validate_root_exclusive_directory_chain(
            layout.root.parent,
            set(),
        )
    except OSError as exc:
        raise control_error(
            "DEPLOYMENT_LAYOUT_PARENT_INVALID",
            layout.root.name,
            "部署根的外部父链可被非 root 身份替换",
            "将部署根完整父链恢复为 root 持有且禁止组和其他用户写入",
        ) from exc
    for path in layout.managed_directories():
        try:
            parent_metadata = _canonical_directory_metadata(path.parent)
            if not _is_root_exclusive_entry(parent_metadata):
                raise control_error(
                    "DEPLOYMENT_LAYOUT_PARENT_INVALID",
                    path.name,
                    "部署控制目录父级可被非 root 身份改写",
                    "将部署根完整父链恢复为 root 持有且禁止组和其他用户写入",
                )
            try:
                path.lstat()
            except FileNotFoundError:
                path.mkdir(mode=0o700)
                _fsync_directory(path.parent)
            metadata = _canonical_directory_metadata(path)
            if os.name == "posix":
                if not _is_root_exclusive_entry(metadata):
                    raise control_error(
                        "DEPLOYMENT_LAYOUT_OWNERSHIP_INVALID",
                        path.name,
                        "部署控制目录不是 root 独占写入",
                        "将部署控制目录恢复为 root:root 且禁止组和其他用户写入",
                    )
                if stat.S_IMODE(metadata.st_mode) != 0o700:
                    chmod_directory_nofollow(path, 0o700)
                    _fsync_directory(path)
        except DeploymentControlError:
            raise
        except OSError as exc:
            raise control_error(
                "DEPLOYMENT_LAYOUT_INVALID",
                path.name,
                "部署控制目录无法建立或稳定复核",
                "修复目录身份、父链、权限或文件系统状态后重试",
            ) from exc


def require_linux_root_host() -> None:
    """核验当前命令要求的 Linux root 宿主权限。"""

    effective_user_id = getattr(os, "geteuid", None)
    if sys.platform != "linux" or not callable(effective_user_id):
        raise control_error(
            "DEPLOYMENT_HOST_UNSUPPORTED",
            "deployment host",
            "该命令要求在 Linux 目标宿主执行",
            "在目标 Linux 宿主以 root 运行同一登记命令",
        )
    if effective_user_id() != 0:
        raise control_error(
            "DEPLOYMENT_ROOT_REQUIRED",
            "deployment host",
            "该命令必须由 root 执行",
            "以 root 登录目标机后重新运行同一登记命令",
        )


@contextlib.contextmanager
def deployment_lock(layout: DeploymentLayout) -> Iterator[None]:
    """取得部署根非阻塞排他锁。

    参数:
        layout（DeploymentLayout）表示提供唯一锁文件路径的控制目录布局。

    产出:
        持锁期间产出一次控制权；离开上下文后关闭锁描述符。

    异常:
        DeploymentControlError: 同一部署根已有控制事务持锁时抛出。
    """

    if os.name != "posix":
        yield
        return
    import fcntl

    lock_path = layout.deployment_lock_file
    descriptor: int | None = None
    try:
        existed = path_entry_exists(lock_path)
        descriptor = os.open(
            lock_path,
            os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        opened = os.fstat(descriptor)
        path_metadata = lock_path.lstat()
        if not _same_stable_file_identity(opened, path_metadata) or not _is_root_exclusive_entry(opened):
            raise OSError
        if stat.S_IMODE(opened.st_mode) != 0o600:
            file_chmod = getattr(os, "fchmod", None)
            if not callable(file_chmod):
                raise OSError
            file_chmod(descriptor, 0o600)
            os.fsync(descriptor)
        elif not existed:
            os.fsync(descriptor)
        if not existed:
            _fsync_directory(lock_path.parent)
    except DeploymentControlError:
        if descriptor is not None:
            os.close(descriptor)
        raise
    except OSError as exc:
        if descriptor is not None:
            os.close(descriptor)
        raise control_error(
            "DEPLOYMENT_LOCK_INVALID",
            "deployment lock",
            "部署锁不是 root 独占的单链接普通文件",
            "修复该部署根的锁文件身份和权限后重试",
        ) from exc
    if descriptor is None:
        raise RuntimeError("部署锁描述符未建立")
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise control_error(
                "DEPLOYMENT_LOCK_BUSY",
                "deployment lock",
                "同一部署根已有控制事务",
                "等待现有事务完成并运行 status",
            ) from exc
        except OSError as exc:
            raise control_error(
                "DEPLOYMENT_LOCK_FAILED",
                "deployment lock",
                "部署排他锁无法取得",
                "修复宿主文件系统锁能力后重试",
            ) from exc
        yield
    finally:
        os.close(descriptor)


def validated_remove_tree_target(path: Path, allowed_parent: Path) -> Path:
    """只读校验一个登记目录树可由安全递归删除原语消费。

    参数:
        path（Path）表示 plan 或 journal 精确登记的候选清理目录。
        allowed_parent（Path）表示清理目标必须严格位于其中的受控父目录。

    返回:
        Path: 已绝对化、未重定向且可由抗链接竞态原语删除的目标目录。
    """

    normalized = Path(os.path.abspath(path))
    parent = Path(os.path.abspath(allowed_parent))
    if normalized == parent or not normalized.is_relative_to(parent):
        raise control_error(
            "CLEANUP_TARGET_OUT_OF_SCOPE",
            "candidate cleanup",
            "候选清理目标越过登记目录",
            "停止并人工核对 plan 登记对象",
        )
    try:
        _canonical_directory_metadata(parent)
        _canonical_directory_metadata(normalized)
    except OSError as exc:
        raise control_error(
            "CLEANUP_TARGET_INVALID",
            "candidate cleanup",
            "候选清理边界或目标不可读取",
            "停止并人工核对候选对象及其完整父链",
        ) from exc
    if os.name == "posix" and not shutil.rmtree.avoids_symlink_attacks:
        raise control_error(
            "CLEANUP_PRIMITIVE_UNSAFE",
            "candidate cleanup",
            "当前 Python 运行时不支持抗符号链接竞态的递归删除",
            "使用 release/current.json 声明的 Python 运行时重新执行",
        )
    return normalized


def safe_remove_tree(path: Path, allowed_parent: Path) -> None:
    """删除一个明确登记且位于允许父目录内的真实目录树。

    参数:
        path（Path）表示 plan 或 journal 登记的精确清理目标。
        allowed_parent（Path）表示删除操作不得越过的受控目录。

    异常:
        DeploymentControlError: 目标等于父目录、越界、是链接或不是目录时抛出。
    """

    normalized = validated_remove_tree_target(path, allowed_parent)
    try:
        shutil.rmtree(normalized)
    except OSError as exc:
        raise control_error(
            "CLEANUP_FAILED",
            "candidate cleanup",
            "登记目录树未能完整删除",
            "停止并只按该 plan 登记对象恢复清理",
        ) from exc


def require_confirmation_prefix(
    value: object,
    *,
    expected: str,
) -> None:
    """在格式化确认词前拒绝非纯字符串或错误职责前缀。

    参数:
        value（object）表示公开入口尚未信任的确认职责前缀。
        expected（str）表示由控制面内部冻结的唯一允许前缀。

    异常:
        DeploymentControlError: 值不是 exact ``str`` 或与固定职责前缀不同时抛出。
    """

    if type(expected) is not str or not expected:
        raise control_error(
            "CONFIRMATION_CONTRACT_INVALID",
            "confirmation prefix contract",
            "控制面内部的确认职责前缀不是非空纯字符串",
            "停止操作并修复确认职责真源",
        )
    if type(value) is not str or value != expected:
        raise control_error(
            "CONFIRMATION_CONTRACT_INVALID",
            "confirmation prefix",
            "部署入口的确认职责前缀不属于固定字符串合同",
            "使用命令合同投影的原始确认职责",
        )


def require_confirmation_text(value: object) -> None:
    """在布尔判断或相等比较前把确认输入收窄为 exact ``str | None``。

    参数:
        value（object）表示交互读取前由公开入口传入的未信任值。

    异常:
        DeploymentControlError: 值既不是 ``None`` 也不是 exact ``str`` 时抛出。
    """

    if value is not None and type(value) is not str:
        raise control_error(
            "CONFIRMATION_INPUT_INVALID",
            "confirmation",
            "部署确认输入必须是纯字符串或缺省",
            "仅通过交互终端或登记的非交互确认变量提供文本",
        )


def confirmation_word(
    *,
    prefix: str,
    plan_id: object,
) -> str:
    """只从已验证固定前缀和规范 plan ID 组合完整确认词。

    参数:
        prefix（str）表示已通过职责合同验证的 exact 字符串前缀。
        plan_id（object）表示尚未信任的登记计划身份。

    返回:
        str: 由两个纯字符串直接连接的完整确认词。

    异常:
        DeploymentControlError: 前缀或 plan ID 不是规范纯字符串时抛出。
    """

    if type(prefix) is not str or type(plan_id) is not str or PLAN_ID_PATTERN.fullmatch(plan_id) is None:
        raise control_error(
            "CONFIRMATION_CONTRACT_INVALID",
            "confirmation word",
            "部署确认词缺少固定字符串前缀或规范 plan ID",
            "从已验证的登记 plan 重新生成确认词",
        )
    return prefix + plan_id


def verify_confirmation(expected: str, provided: str | None) -> None:
    """要求交互或显式输入与计划绑定确认词精确相等。

    参数:
        expected（str）表示由命令职责和 plan ID 生成的完整确认词。
        provided（str | None）表示调用方通过交互端口或受控环境显式提供的确认词。

    异常:
        DeploymentControlError: 无法取得确认词或文本与预期不完全一致时抛出。
    """

    if type(expected) is not str or not expected:
        raise control_error(
            "CONFIRMATION_CONTRACT_INVALID",
            "confirmation word",
            "控制面生成的部署确认词不是非空纯字符串",
            "停止操作并修复确认词真源",
        )
    require_confirmation_text(provided)
    actual = "" if provided is None else provided
    if actual != expected:
        raise control_error(
            "CONFIRMATION_MISMATCH",
            "confirmation",
            "部署确认词不匹配",
            f"交互输入或通过登记的非交互确认变量提供 {expected}",
        )


def isolated_host_python_environment(
    *,
    import_root: Path | None = None,
) -> dict[str, str]:
    """构造部署控制面启动宿主 Python 子进程时使用的隔离环境。

    参数:
        import_root（Path | None）表示需要以模块方式启动 release 代码时唯一受信的 release 根；函数
            按正式 ``src`` 布局优先、仓库级控制模块随后派生子进程导入根。直接执行独立标准库入口时为空。

    返回:
        dict[str, str]: 禁止用户 site、隐式路径和字节码写入的最小环境；仅模块入口额外包含
            release 的正式包根和仓库级控制模块根。
    """

    environment = isolated_python_environment()
    if import_root is not None:
        environment["PYTHONPATH"] = os.pathsep.join(
            (
                (import_root / "src").as_posix(),
                import_root.as_posix(),
            )
        )
    return environment


def docker_container_absent(runner: CommandRunner, reference: str, *, by_name: bool = False) -> bool:
    """以成功的空列表证明完整 ID 或登记探针名称对应的容器缺失。"""

    object_filter = f"name=^/{re.escape(reference)}$" if by_name else f"id={reference}"
    result = runner.run(
        ("docker", "container", "ls", "--all", "--quiet", "--no-trunc", "--filter", object_filter),
        check=False,
    )
    return result.returncode == 0 and not result.stdout.strip()


def docker_image_tag_absent(runner: CommandRunner, tag: str) -> bool:
    """以精确 tag 的成功空列表证明镜像引用缺失；查询失败保留未知状态。"""

    result = runner.run(
        ("docker", "image", "ls", "--all", "--no-trunc", "--quiet", "--filter", f"reference={tag}"),
        check=False,
    )
    return result.returncode == 0 and not result.stdout.strip()


def validate_control_python_runtime(release_root: Path) -> PythonRuntimeVersion:
    """校验控制面解释器与待执行 release 的版本真源精确一致。

    参数:
        release_root（Path）表示包含发布身份的源码或 release 根。

    返回:
        PythonRuntimeVersion: 已匹配的精确版本。

    异常:
        DeploymentControlError: 发布身份不可读取或解释器版本漂移时抛出稳定诊断。
    """

    try:
        return require_current_python_runtime(release_root)
    except (OSError, PythonRuntimeContractError) as exc:
        raise control_error(
            "PYTHON_RUNTIME_IDENTITY_MISMATCH",
            "release.toolchain_versions.python",
            "当前解释器与发布身份声明的精确 Python 版本不一致",
            "使用发布身份同步出的解释器版本重新执行唯一部署入口",
        ) from exc
