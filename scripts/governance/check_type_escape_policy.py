"""阻断生产类型逃逸与检查关闭，并要求测试 ignore 标明精确错误码。

生产业务边界必须用运行时校验、明确控制流、DTO、``TypeGuard``、``Protocol`` 或 overload
表达真实约束。测试中的非法输入和故障替身可用 ``cast`` 或带精确错误码的 ignore 表达，
具体意图由用例、断言和必要注释共同说明。mypy 的文件级错误屏蔽同样禁止，选项由 mypy 自身解析。
本检查只识别直接语法和导入，不模拟任意反射或运行时名称传播。
"""

from __future__ import annotations

import ast
import io
import re
import tokenize
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from scripts.common.console import print_fail, print_pass
from scripts.common.repository_files import (
    classify_governed_text_file,
    git_candidate_batch,
    validated_candidate_batch,
)
from scripts.common.repository_layout import REPOSITORY_ROOT

_TYPING_MODULES: Final[frozenset[str]] = frozenset({"typing", "typing_extensions"})
_PYTHON_SUFFIXES: Final[frozenset[str]] = frozenset({".py", ".pyi"})
_TEST_IGNORE_TAG_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^\[[a-z][a-z0-9-]*(?:,\s*[a-z][a-z0-9-]*)*\]$"
)
_TYPING_STAR_IMPORT_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"\bfrom\s+typing(?:_extensions)?\s+import\s+\*"
)


@dataclass(frozen=True, slots=True, order=True)
class TypeEscapeViolation:
    """保存一项不回显源码正文且可稳定排序的类型逃逸违规。"""

    path: Path
    line: int
    code: str
    message: str

    def render(self) -> str:
        """生成本地验证与 CI 共用的单行诊断。

        返回:
            str: 包含 POSIX 路径、行号、稳定代码和治理提示的诊断文本。
        """

        return f"{self.path.as_posix()}:{self.line} [{self.code}] {self.message}"


def _audit_test_type_ignores(
    relative_path: Path,
    type_ignores: list[ast.TypeIgnore],
) -> tuple[TypeEscapeViolation, ...]:
    """审核测试源码中的 ignore 是否只列出非空精确错误码。

    参数:
        relative_path（Path）表示诊断使用的仓库相对测试路径。
        type_ignores（list[ast.TypeIgnore]）表示 Python AST 收集的全部类型忽略指令。

    返回:
        tuple[TypeEscapeViolation, ...]: 缺少精确错误码的稳定排序诊断。
    """

    violations: list[TypeEscapeViolation] = []
    for type_ignore in type_ignores:
        if _TEST_IGNORE_TAG_PATTERN.fullmatch(type_ignore.tag) is None:
            violations.append(
                TypeEscapeViolation(
                    relative_path,
                    type_ignore.lineno,
                    "TYP003",
                    "测试 type: ignore 必须声明非空精确错误码，例如 [arg-type]",
                )
            )
    return tuple(sorted(violations))


def _audit_mypy_suppression_comments(
    relative_path: Path,
    source: str,
) -> tuple[TypeEscapeViolation, ...]:
    """按真实注释的最终 mypy 选项检查文件级错误屏蔽，诊断定位到首条指令。

    选项语法错误由 mypy 类型检查报告。

    参数:
        relative_path（Path）表示诊断使用的仓库相对 Python 路径。
        source（str）表示需要 token 化的完整 Python 源码。

    返回:
        tuple[TypeEscapeViolation, ...]: 文件级 mypy 错误屏蔽诊断；字符串样本和重新启用检查不报告。
    """

    from mypy.config_parser import parse_mypy_comments
    from mypy.options import Options
    from mypy.util import get_mypy_comments

    candidates = dict(get_mypy_comments(source))
    if not candidates:
        return ()
    comments = [
        (token.start[0], candidates[token.start[0]])
        for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type == tokenize.COMMENT and token.start[0] in candidates
    ]
    if not comments:
        return ()
    options = Options()
    changes, _ = parse_mypy_comments(comments, options)
    effective = options.apply_changes(changes)
    if not effective.ignore_errors and not effective.disabled_error_codes:
        return ()
    return (TypeEscapeViolation(
        relative_path,
        comments[0][0],
        "TYP006",
        "文件级 mypy 选项屏蔽了错误；请修复规则命中的真实原因",
    ),)


def _audit_no_type_check(
    relative_path: Path,
    nodes: Iterable[ast.AST],
) -> tuple[TypeEscapeViolation, ...]:
    """阻断可关闭函数或类类型检查的 ``typing.no_type_check`` 能力。

    参数:
        relative_path（Path）表示诊断使用的仓库相对 Python 路径。
        nodes（Iterable[ast.AST]）表示待检查的模块语法节点集合。

    返回:
        tuple[TypeEscapeViolation, ...]: 导入或属性访问 ``no_type_check`` 的去重稳定诊断。
    """

    violations: set[TypeEscapeViolation] = set()
    typing_aliases: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for imported in node.names:
                if imported.name in _TYPING_MODULES:
                    typing_aliases.add(imported.asname or imported.name)
        elif isinstance(node, ast.ImportFrom) and node.module in _TYPING_MODULES:
            for imported in node.names:
                if imported.name == "no_type_check":
                    violations.add(
                        TypeEscapeViolation(
                            relative_path,
                            node.lineno,
                            "TYP007",
                            "不得导入 typing.no_type_check；被装饰定义必须接受严格类型检查",
                        )
                    )
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "no_type_check"
            and isinstance(node.value, ast.Name)
            and node.value.id in typing_aliases
        ):
            violations.add(
                TypeEscapeViolation(
                    relative_path,
                    node.lineno,
                    "TYP007",
                    "不得引用 typing.no_type_check；被装饰定义必须接受严格类型检查",
                )
            )
    return tuple(sorted(violations))


def audit_python_source(relative_path: Path, source: str) -> tuple[TypeEscapeViolation, ...]:
    """审计一个 Python 模块中的静态类型逃逸或测试窄化例外。

    参数:
        relative_path（Path）表示相对仓库根的诊断路径。
        source（str）表示待解析的完整 Python 源码。

    返回:
        tuple[TypeEscapeViolation, ...]: 按路径、行号和代码稳定排序的全部违规。
    """

    try:
        tree = ast.parse(source, filename=relative_path.as_posix(), type_comments=True)
    except SyntaxError as error:
        return (
            TypeEscapeViolation(
                relative_path,
                error.lineno or 1,
                "TYP000",
                "源码无法解析，必须先修复 Python 语法",
            ),
        )

    is_test = bool(relative_path.parts and relative_path.parts[0] == "tests")
    needs_cast_audit = not is_test and (
        "cast" in source
        or _TYPING_STAR_IMPORT_PATTERN.search(source) is not None
    )
    needs_no_type_check_audit = "no_type_check" in source
    nodes = (
        tuple(ast.walk(tree))
        if needs_cast_audit or needs_no_type_check_audit
        else ()
    )
    common_violations = (
        *_audit_mypy_suppression_comments(relative_path, source),
        *(
            _audit_no_type_check(relative_path, nodes)
            if needs_no_type_check_audit
            else ()
        ),
    )
    if is_test:
        return tuple(
            sorted(
                (
                    *common_violations,
                    *_audit_test_type_ignores(
                        relative_path,
                        tree.type_ignores,
                    ),
                )
            )
        )

    violations: list[TypeEscapeViolation] = list(common_violations)
    if needs_cast_audit:
        typing_aliases: set[str] = set()
        for node in nodes:
            if isinstance(node, ast.Import):
                for imported in node.names:
                    if imported.name in _TYPING_MODULES:
                        typing_aliases.add(imported.asname or imported.name)
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module in _TYPING_MODULES
            ):
                for imported in node.names:
                    if imported.name in {"cast", "*"}:
                        violations.append(
                            TypeEscapeViolation(
                                relative_path,
                                node.lineno,
                                "TYP001",
                                "生产代码不得导入 typing.cast；请用可验证的收窄结构表达约束",
                            )
                        )

        for node in nodes:
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "cast"
                and isinstance(node.value, ast.Name)
                and node.value.id in typing_aliases
            ):
                violations.append(
                    TypeEscapeViolation(
                        relative_path,
                        node.lineno,
                        "TYP001",
                        "生产代码不得调用 typing.cast；请用可验证的收窄结构表达约束",
                    )
                )

    for type_ignore in tree.type_ignores:
        detail = type_ignore.tag
        violations.append(
            TypeEscapeViolation(
                relative_path,
                type_ignore.lineno,
                "TYP002",
                f"生产代码不得使用 type: ignore{detail}；请修复接口或控制流类型",
            )
        )
    return tuple(sorted(set(violations)))


def audit_repository(
    root: Path = REPOSITORY_ROOT,
    *,
    candidate_files: Iterable[Path] | None = None,
) -> tuple[TypeEscapeViolation, ...]:
    """审计 Git 候选中的手写 Python 生产禁令与测试窄化例外。

    参数:
        root（Path）表示仓库根目录。
        candidate_files（Iterable[Path] | None）表示测试可注入的仓库相对候选路径；为空时读取 Git
            已跟踪与未忽略文件。

    返回:
        tuple[TypeEscapeViolation, ...]: 汇总并稳定排序的全部违规；统一分类为完整生成或冻结归档的
            Python 由生成漂移或冻结哈希负责，不进入手写类型政策。

    异常:
        ValueError: 注入或 Git 候选不是仓库内无链接普通文件。
        OSError: 仓库根或候选元数据、源码无法读取。
    """

    candidate_batch = (
        git_candidate_batch(root)
        if candidate_files is None
        else validated_candidate_batch(root, candidate_files)
    )
    violations: list[TypeEscapeViolation] = []
    for relative_path in sorted(
        candidate_batch.paths,
        key=lambda path: path.as_posix(),
    ):
        if (
            relative_path.suffix.casefold() not in _PYTHON_SUFFIXES
            or not relative_path.parts
        ):
            continue
        classification = classify_governed_text_file(relative_path)
        if (
            classification is not None
            and classification.category in {"derived", "frozen_archive"}
        ):
            continue
        source = candidate_batch.read_text(
            relative_path,
            encoding="utf-8-sig",
        )
        violations.extend(audit_python_source(relative_path, source))
    return tuple(sorted(violations))


def main() -> int:
    """执行生产禁令与测试精确例外门禁。

    返回:
        int: 无违规时返回 ``0``；发现静态逃逸或语法错误时返回 ``1``。
    """

    violations = audit_repository()
    if violations:
        for violation in violations:
            print_fail(violation.render())
        return 1
    print_pass("Python 静态检查逃逸与测试精确例外门禁通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
