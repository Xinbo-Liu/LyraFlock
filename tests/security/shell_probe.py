"""安全测试 shell 能力探测工具。"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ShellProbeResult:
    """Shell 探测结果。

    字段:
        executable（str | None）表示实际探测的 shell 可执行文件路径或命令名。
        returncode（int | None）表示探测命令退出码；未启动进程时为 `None`。
        stderr（str）表示探测命令标准错误摘要。
        error（str | None）表示进程无法启动或探测超时时的异常摘要。
    """

    executable: str | None
    returncode: int | None
    stderr: str
    error: str | None

    @property
    def usable(self) -> bool:
        """判断 shell 是否可用于运行当前安全测试。

        返回:
            bool: 已找到可执行文件、探测命令退出码为 `0` 且没有启动异常时返回 `True`。
        """

        return self.executable is not None and self.returncode == 0 and self.error is None

    def skip_reason(self, capability: str) -> str:
        """生成包含真实探测细节的 pytest skip 原因。

        参数:
            capability（str）表示调用方需要的 shell 能力名称。

        返回:
            str: 包含能力名称、可执行文件、退出码、异常和 stderr 摘要的跳过原因文本。
        """

        details = [
            f"executable={self.executable or '<not-found>'}",
            f"returncode={self.returncode if self.returncode is not None else '<not-run>'}",
        ]
        if self.error:
            details.append(f"error={self.error}")
        if self.stderr:
            details.append(f"stderr={self.stderr[:200]}")
        return f"当前环境缺少可用 {capability}: " + "; ".join(details)


def probe_bash() -> ShellProbeResult:
    """探测 Bash 是否能在 Python 子进程中执行。

    返回:
        ShellProbeResult: `LYRAFLOCK_AI_TEST_BASH` 或 PATH 中 `bash` 的 `-lc true` 探测结果。
    """

    executable = _configured_executable("LYRAFLOCK_AI_TEST_BASH") or _path_executable("bash")
    if not executable:
        return ShellProbeResult(None, None, "", "bash not found in Python subprocess PATH")
    return _probe_shell_command(executable, ("-lc", "true"))


def probe_posix_shell() -> ShellProbeResult:
    """探测可执行 POSIX shell。

    返回:
        ShellProbeResult: 优先返回 `sh -c true` 成功结果；`sh` 不可用时返回 Bash 探测结果。
    """

    sh_executable = _path_executable("sh")
    if sh_executable:
        sh_result = _probe_shell_command(sh_executable, ("-c", "true"))
        if sh_result.usable:
            return sh_result
    return probe_bash()


def require_usable_shell(result: ShellProbeResult, capability: str) -> str:
    """读取可用 shell 命令，不可用时跳过当前 pytest 用例。

    参数:
        result（ShellProbeResult）表示预先完成的 shell 探测结果。
        capability（str）表示调用方需要的 shell 能力名称。

    返回:
        str: 可用于 `subprocess.run` 的 shell 可执行文件。

    异常:
        pytest.skip.Exception: shell 不可用时由 pytest 跳过当前用例。
    """

    if result.executable is not None and result.returncode == 0 and result.error is None:
        return result.executable
    import pytest

    pytest.skip(result.skip_reason(capability))


def _probe_shell_command(executable: str, arguments: tuple[str, ...]) -> ShellProbeResult:
    """执行 shell 探测命令。

    参数:
        executable（str）表示待探测的 shell 可执行文件。
        arguments（tuple[str, ...]）表示传给 shell 的探测参数。

    返回:
        ShellProbeResult: 记录退出码、stderr 或启动异常的探测结果。
    """

    try:
        result = subprocess.run(
            [executable, *arguments],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ShellProbeResult(executable, None, "", f"{type(exc).__name__}: {exc}")
    return ShellProbeResult(executable, result.returncode, result.stderr.strip(), None)


def _configured_executable(env_name: str) -> str | None:
    """读取环境变量中的 shell 可执行文件路径。

    参数:
        env_name（str）表示保存 shell 路径的环境变量名。

    返回:
        str | None: 环境变量存在且去除首尾空白后非空时返回字符串路径，否则返回 `None`。
    """

    value = os.environ.get(env_name)
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        return None
    return normalized


def _path_executable(command_name: str) -> str | None:
    """从 PATH 中查找 shell 命令并保持返回类型为字符串。

    参数:
        command_name（str）表示待查找的命令名，调用方必须传入普通字符串而非路径对象。

    返回:
        str | None: PATH 中找到的可执行文件字符串；未找到时返回 `None`。
    """

    if not command_name or _contains_path_separator(command_name):
        return None
    for directory in os.get_exec_path():
        search_dir = Path(directory or os.curdir)
        for candidate_name in _path_candidate_names(command_name):
            candidate = search_dir / candidate_name
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
    return None


def _contains_path_separator(command_name: str) -> bool:
    """判断命令名是否包含路径分隔符。

    参数:
        command_name（str）表示待检查的 PATH 命令名。

    返回:
        bool: 命令名包含当前平台或备用路径分隔符时返回 `True`。
    """

    separators = [os.sep]
    if os.altsep is not None:
        separators.append(os.altsep)
    return any(separator in command_name for separator in separators)


def _path_candidate_names(command_name: str) -> tuple[str, ...]:
    """生成当前平台 PATH 查找候选命令名。

    参数:
        command_name（str）表示不含路径分隔符的命令名。

    返回:
        tuple[str, ...]: POSIX 返回原命令名；Windows 按 `PATHEXT` 补全可执行扩展名。
    """

    if os.name != "nt":
        return (command_name,)
    suffixes = tuple(
        suffix.lower()
        for suffix in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep)
        if suffix
    )
    if Path(command_name).suffix.lower() in suffixes:
        return (command_name,)
    return tuple(command_name + suffix.lower() for suffix in suffixes)
