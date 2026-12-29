"""为运维脚本提供中文帮助和不回显输入值的参数错误提示。"""

import argparse
from typing import Any, NoReturn


class _OperationsHelpFormatter(argparse.HelpFormatter):
    """将运维命令的固定帮助标题显示为中文。"""

    def _format_usage(self, *args: Any, **kwargs: Any) -> str:
        return super()._format_usage(*args, **kwargs).replace("usage:", "用法:", 1)


class OperationsArgumentParser(argparse.ArgumentParser):
    """参数错误只显示登记选项，不回显可能含私有路径的原始输入。"""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(add_help=False, allow_abbrev=False, formatter_class=_OperationsHelpFormatter, **kwargs)
        self._positionals.title = "命令"
        self._optionals.title = "选项"
        self.add_argument("-h", "--help", action="help", help="显示帮助并退出")

    def error(self, message: str) -> NoReturn:
        """只列出缺失的登记参数，其他解析错误指向命令帮助。"""
        required = "the following arguments are required: "
        reason = (
            f"缺少必填参数：{message.removeprefix(required)}"
            if message.startswith(required)
            else "参数不符合要求，请用 --help 查看可用选项"
        )
        self.exit(2, f"{self.prog}: {reason}\n")
