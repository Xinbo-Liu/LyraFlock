"""工程脚本控制台输出工具。

本模块集中输出项目自有脚本的状态提示。第三方工具输出由对应工具自行负责，
本模块只约束仓库内脚本产生的固定提示。
"""

from __future__ import annotations

import sys
from typing import Protocol, TextIO, runtime_checkable


@runtime_checkable
class _ReconfigurableTextStream(Protocol):
    """描述标准文本流可选的 ``reconfigure`` 能力，无需继承。"""

    def reconfigure(self, *, encoding: str, errors: str) -> None:
        """设置流编码及无法编码字符的处理策略。"""


def _configure_stream_utf8(stream: TextIO) -> None:
    """支持重配时设为 UTF-8 并替换无法编码字符；其他文本流保持原配置。"""

    if isinstance(stream, _ReconfigurableTextStream):
        stream.reconfigure(encoding="utf-8", errors="replace")


_configure_stream_utf8(sys.stdout)
_configure_stream_utf8(sys.stderr)


def _target_stream(output: TextIO | None) -> TextIO:
    """使用调用方提供的流，未提供时使用当前标准输出。"""

    return sys.stdout if output is None else output


def print_pass(message: str, output: TextIO | None = None) -> None:
    """输出一行带 ``[通过]`` 前缀的状态，默认写入标准输出。"""

    print(f"[通过] {message}", file=_target_stream(output))


def print_fail(message: str, output: TextIO | None = None) -> None:
    """输出一行带 ``[失败]`` 前缀的状态，默认写入标准输出。"""

    print(f"[失败] {message}", file=_target_stream(output))


def print_detail(message: str, output: TextIO | None = None) -> None:
    """输出一行缩进的补充说明，默认写入标准输出。"""

    print(f"  - {message}", file=_target_stream(output))
