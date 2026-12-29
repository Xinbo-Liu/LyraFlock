"""只扫描高置信凭据，不把 URL、IP、路径或业务上下文误判为 Secret。"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from agent_contracts.observability.diagnostics import (
    KNOWN_PROVIDER_CREDENTIAL_MARKERS,
    KNOWN_PROVIDER_CREDENTIAL_PATTERN,
)
from scripts.common.console import print_detail, print_fail, print_pass
from scripts.common.repository_files import (
    classify_governed_text_file,
    content_looks_like_unclassified_text,
    git_candidate_batch,
)
from scripts.common.repository_layout import REPOSITORY_ROOT as ROOT

_PLACEHOLDERS: Final[frozenset[str]] = frozenset(
    {
        "",
        "<已脱敏>",
        "<redacted>",
        "redacted",
        "placeholder",
        "example",
        "changeme",
        "none",
        "null",
    }
)
_PROJECT_SECRET_ENV_NAMES: Final[str] = (
    r"LYRAFLOCK_AI_[A-Z0-9_]*(?:PASSWORD|SECRET|PEPPER|CUSTODY_KEY|TOKEN|API_KEY|BEARER|CREDENTIAL)"
)
_CREDENTIAL_KEY: Final[str] = (
    r"api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|client[_-]?secret|"
    r"private[_-]?key|secret[_-]?key|"
    r"[A-Za-z0-9]*(?:apiKey|accessToken|refreshToken|idToken|clientSecret|privateKey|secretKey)|"
    r"password|passwd|pwd|secret|token"
)
_JWT_VALUE: Final[str] = r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
_JWT_VALUE_PATTERN: Final[re.Pattern[str]] = re.compile(rf"(?<![A-Za-z0-9_-])(?P<value>{_JWT_VALUE})(?![A-Za-z0-9_-])")
_PYTHON_STRING_PREFIX: Final[str] = r"(?:br|rb|fr|rf|b|r|u|f)?"
_QUOTED_CREDENTIAL_VALUE: Final[str] = (
    rf"{_PYTHON_STRING_PREFIX}(?:\"\"\"[^\r\n]*?\"\"\"|'''[^\r\n]*?'''|" r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')'
)
_PRIVATE_KEY_BEGIN_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"-----BEGIN (?:(?:RSA |EC |OPENSSH |DSA |ENCRYPTED )?PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----"
)
_AUTHORIZATION_SCHEME_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:bearer|basic|token|api[-_]?key)\s+(?P<value>.+)", re.IGNORECASE | re.DOTALL
)


@dataclass(frozen=True, slots=True)
class CredentialFinding:
    """一条只公开类别、路径和行号的高置信命中。"""

    category: str
    path: str
    line_number: int

    def render(self) -> str:
        """返回不包含疑似凭据原文的稳定诊断。

        返回:
            str: 只包含类别、仓库相对路径与行号的失败说明。
        """

        return f"{self.category}: {self.path}:{self.line_number}"


@dataclass(frozen=True, slots=True)
class CredentialRule:
    """一个只在关键词预筛命中后执行的高置信凭据规则。"""

    category: str
    pattern: re.Pattern[str]
    value_group: str | None = None
    required_markers: tuple[str, ...] = ()
    requires_assignment_separator: bool = False

    def applies_to(self, line: str, folded_line: str) -> bool:
        """在执行正则前用规则自带的必要条件排除不可能命中的文本行。

        参数:
            line（str）表示保留原始大小写和分隔符的单行源码。
            folded_line（str）表示调用方对同一行执行 ``casefold`` 后的复用值。

        返回:
            bool: 分配符和关键词预筛均满足、应继续执行本规则正则时为真。
        """

        if self.requires_assignment_separator and ":" not in line and "=" not in line:
            return False
        return not self.required_markers or any(marker in folded_line for marker in self.required_markers)


_RULES: Final[tuple[CredentialRule, ...]] = (
    CredentialRule("private_key", _PRIVATE_KEY_BEGIN_PATTERN, required_markers=("-----begin ",)),
    CredentialRule(
        "authorization_header",
        re.compile(
            r"(?:\b(?:authorization|proxy[-_]?authorization)\s*"
            r"|(?<![\w.])(?:authorization|proxy[-_]?authorization)[\"']\s*)"
            r"[:=]\s*[\"']?(?P<value>(?:(?:bearer|basic|token|api[-_]?key)\s+)?[^\s,;\"']+)",
            re.IGNORECASE,
        ),
        "value",
        required_markers=("authorization",),
        requires_assignment_separator=True,
    ),
    CredentialRule(
        "cookie_header",
        re.compile(
            r"\b(?:cookie|set-cookie)\s*[:=]\s*" r"(?P<value>[^\r\n]+)",
            re.IGNORECASE,
        ),
        "value",
        required_markers=("cookie",),
        requires_assignment_separator=True,
    ),
    CredentialRule("jwt", _JWT_VALUE_PATTERN, "value", required_markers=("eyj",)),
    CredentialRule(
        "provider_key",
        KNOWN_PROVIDER_CREDENTIAL_PATTERN,
        "value",
        required_markers=KNOWN_PROVIDER_CREDENTIAL_MARKERS,
    ),
    CredentialRule(
        "credential_assignment",
        re.compile(
            rf"(?<![A-Za-z0-9_.])(?:{_CREDENTIAL_KEY})\b\s*"
            rf"(?::\s*[A-Za-z_][A-Za-z0-9_.\[\], |]*\s*=\s*|[:=]\s*)"
            rf"(?P<value>{_QUOTED_CREDENTIAL_VALUE}|[^\s,;&#\"'\]\}}]+)",
            re.IGNORECASE,
        ),
        "value",
        requires_assignment_separator=True,
    ),
    CredentialRule(
        "project_secret_assignment",
        re.compile(
            rf"\b(?:{_PROJECT_SECRET_ENV_NAMES})\b\s*[:=]\s*" rf"(?P<value>{_QUOTED_CREDENTIAL_VALUE}|[^\s,;\"']+)",
            re.IGNORECASE,
        ),
        "value",
        required_markers=("lyraflock_ai_",),
        requires_assignment_separator=True,
    ),
)


def _is_placeholder(value: str) -> bool:
    """识别空值、统一占位符和环境变量引用。"""

    normalized = value.strip().strip("\"'").strip()
    lowered = normalized.lower()
    return (
        lowered in _PLACEHOLDERS
        or any(
            part in {"example", "invalid", "sample", "synthetic", "test", "testing"}
            for part in re.split(r"[^a-z0-9]+", lowered)
        )
        or lowered.endswith("-invalid")
        or normalized.startswith("${")
        or normalized.startswith("$(")
        or normalized.startswith("$env:")
        or (normalized.startswith("$") and normalized[1:].replace("_", "").isalnum())
        or normalized.startswith("{{")
        or (normalized.startswith("<") and normalized.endswith(">") and " " not in normalized)
        or normalized.endswith("_FILE")
    )


def _is_high_confidence_value(value: str, *, authorization: bool = False) -> bool:
    """拒绝变量名和占位符；认证 scheme 为无数字的凭据值提供真实语法上下文。

    参数:
        value（str）表示正则或 Python 赋值值域中提取的候选。
        authorization（bool）表示此值确属认证头或相应赋值，允许识别其 scheme。

    返回:
        bool: 候选具有高置信凭据形态且不是占位符时为真。
    """

    normalized = value.strip()
    literal = re.fullmatch(
        rf"(?is){_PYTHON_STRING_PREFIX}(?P<quote>[\"'])(?P<body>.*)(?P=quote)",
        normalized,
    )
    normalized = literal.group("body") if literal is not None else normalized.strip("\"'")
    scheme = _AUTHORIZATION_SCHEME_PATTERN.fullmatch(normalized) if authorization else None
    if scheme is not None:
        normalized = scheme.group("value")
    if _is_placeholder(normalized) or len(normalized) < 8:
        return False
    if normalized.startswith(("http://", "https://", "file://")):
        return False
    if any(character in normalized for character in "()[]{}") or (scheme is None and normalized.startswith("_")):
        return False
    if _JWT_VALUE_PATTERN.fullmatch(normalized) is not None:
        return True
    if KNOWN_PROVIDER_CREDENTIAL_PATTERN.fullmatch(normalized) is not None:
        return True
    if (
        scheme is None and "." in normalized
        and re.fullmatch(r"(?:self\.)?[A-Za-z_][A-Za-z0-9_.]*", normalized) is not None
    ):
        return False
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", normalized) is not None:
        return (
            literal is not None or scheme is not None
            or (any(character.isdigit() for character in normalized) and len(normalized) >= 16)
        )
    return True


def _is_escaped_character(text: str, index: int) -> bool:
    """判断指定字符前是否存在奇数个连续反斜杠。"""

    backslash_count = 0
    cursor = index - 1
    while cursor >= 0 and text[cursor] == "\\":
        backslash_count += 1
        cursor -= 1
    return backslash_count % 2 == 1


def _split_markdown_table_cells(text: str) -> tuple[str, ...]:
    """只在未转义的 Markdown 表格分隔符处分片。"""

    fragments: list[str] = []
    fragment_start = 0
    for index, character in enumerate(text):
        if character == "|" and not _is_escaped_character(text, index):
            fragments.append(text[fragment_start:index])
            fragment_start = index + 1
    fragments.append(text[fragment_start:])
    return tuple(fragments)


def _find_matching_backtick_run(text: str, start: int, run_length: int) -> int | None:
    """按 Markdown 等长反引号规则寻找当前代码 span 的闭合位置。"""

    cursor = start
    while cursor < len(text):
        if text[cursor] != "`":
            cursor += 1
            continue
        run_end = cursor + 1
        while run_end < len(text) and text[run_end] == "`":
            run_end += 1
        if run_end - cursor == run_length:
            return cursor
        cursor = run_end
    return None


def _markdown_scan_fragments(line: str, *, split_table_cells: bool) -> tuple[str, ...]:
    """把 Markdown 行切成正文或完整代码 span，仅对已证明的表格行再分单元格。"""

    if "`" not in line:
        return _split_markdown_table_cells(line) if split_table_cells else (line,)
    fragments: list[str] = []

    def append_outside_fragment(fragment: str) -> None:
        if split_table_cells:
            fragments.extend(_split_markdown_table_cells(fragment))
        else:
            fragments.append(fragment)

    outside_start = 0
    cursor = 0
    while cursor < len(line):
        if line[cursor] != "`" or _is_escaped_character(line, cursor):
            cursor += 1
            continue
        run_end = cursor + 1
        while run_end < len(line) and line[run_end] == "`":
            run_end += 1
        closing_start = _find_matching_backtick_run(line, run_end, run_end - cursor)
        if closing_start is None:
            cursor = run_end
            continue
        append_outside_fragment(line[outside_start:cursor])
        fragments.append(line[run_end:closing_start])
        cursor = closing_start + (run_end - cursor)
        outside_start = cursor
    append_outside_fragment(line[outside_start:])
    return tuple(fragments)


def _markdown_table_cells(line: str) -> tuple[str, ...] | None:
    """返回由代码 span 外管道符分隔的候选表格单元格。"""

    if "|" not in line:
        return None
    boundaries: list[int] = []
    cursor = 0
    while cursor < len(line):
        if line[cursor] == "`" and not _is_escaped_character(line, cursor):
            run_end = cursor + 1
            while run_end < len(line) and line[run_end] == "`":
                run_end += 1
            closing_start = _find_matching_backtick_run(line, run_end, run_end - cursor)
            if closing_start is not None:
                cursor = closing_start + (run_end - cursor)
                continue
            cursor = run_end
            continue
        if line[cursor] == "|" and not _is_escaped_character(line, cursor):
            boundaries.append(cursor)
        cursor += 1
    if not boundaries:
        return None

    cells: list[str] = []
    start = 0
    for boundary in boundaries:
        cells.append(line[start:boundary])
        start = boundary + 1
    cells.append(line[start:])
    if cells and not cells[0].strip():
        cells.pop(0)
    if cells and not cells[-1].strip():
        cells.pop()
    return tuple(cells) if cells else None


def _markdown_literal_row_indexes(lines: tuple[str, ...]) -> frozenset[int]:
    """识别 fenced 与缩进代码行，使其内部管道符和反引号保持原始文本语义。"""

    literal_rows: set[int] = set()
    fence_character: str | None = None
    fence_length = 0
    for line_index, line in enumerate(lines):
        if fence_character is not None:
            literal_rows.add(line_index)
            closing = re.fullmatch(
                rf" {{0,3}}{re.escape(fence_character)}{{{fence_length},}}[ \t]*",
                line,
            )
            if closing is not None:
                fence_character = None
                fence_length = 0
            continue

        opening = re.match(r" {0,3}(?P<fence>`{3,}|~{3,})(?P<info>.*)$", line)
        if opening is not None:
            marker = opening.group("fence")
            info = opening.group("info")
            if marker[0] == "~" or "`" not in info:
                literal_rows.add(line_index)
                fence_character = marker[0]
                fence_length = len(marker)
                continue
        if line.startswith("\t") or line.startswith("    "):
            literal_rows.add(line_index)
    return frozenset(literal_rows)


def _markdown_table_row_indexes(
    lines: tuple[str, ...],
    *,
    literal_rows: frozenset[int],
) -> frozenset[int]:
    """从表头与分隔行证明 GFM 表格范围，不把普通段落中的管道符当成边界。"""

    table_rows: set[int] = set()
    line_index = 0
    while line_index + 1 < len(lines):
        if line_index in literal_rows or line_index + 1 in literal_rows:
            line_index += 1
            continue
        header_cells = _markdown_table_cells(lines[line_index])
        delimiter_cells = _markdown_table_cells(lines[line_index + 1])
        is_delimiter = (
            delimiter_cells is not None
            and header_cells is not None
            and len(delimiter_cells) == len(header_cells)
            and all(re.fullmatch(r"\s*:?-+:?\s*", cell) is not None for cell in delimiter_cells)
        )
        if not is_delimiter:
            line_index += 1
            continue
        table_rows.update((line_index, line_index + 1))
        body_index = line_index + 2
        while body_index < len(lines) and body_index not in literal_rows and lines[body_index].strip():
            if _markdown_table_cells(lines[body_index]) is None:
                break
            table_rows.add(body_index)
            body_index += 1
        line_index = body_index
    return frozenset(table_rows)


def _line_scan_fragments(
    line: str,
    *,
    is_markdown: bool,
    is_table_row: bool,
    is_literal_row: bool,
) -> tuple[str, ...]:
    """Markdown 先按已证明的语法边界分片，其他格式保持原始整行扫描语义。"""

    if is_markdown and not is_literal_row:
        return _markdown_scan_fragments(line, split_table_cells=is_table_row)
    return (line,)


def _python_credential_syntax(
    content: str, lines: tuple[str, ...],
) -> tuple[
    frozenset[tuple[int, int, int]],
    tuple[tuple[int, int, int, int], ...],
    tuple[tuple[int, str], ...],
]:
    """定位注解标识符、格式比较哨兵和带注解的认证赋值，不放行相邻正文。

    参数:
        content（str）表示待扫描的完整 Python 源码；解析失败时不授予语法例外。
        lines（tuple[str, ...]）表示同一源码的原始文本行，供 UTF-8 列偏移转换。

    返回:
        tuple: 注解标识符位置、比较哨兵的起止行列，以及认证赋值原值和行号。
    """
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError, RecursionError):
        return frozenset(), (), ()
    spans: set[tuple[int, int, int]] = set()
    markers: list[tuple[int, int, int, int]] = []
    values: list[tuple[int, str]] = []

    def append_value(name: str, annotation: ast.expr | None, value: ast.expr | None) -> None:
        """只提取真正具名认证注解后的赋值或参数默认值。

        参数:
            name（str）表示字段、属性或参数的原名字。
            annotation（ast.expr | None）表示该绑定实际存在的 Python 注解。
            value（ast.expr | None）表示等号后的原赋值或默认值 AST。

        副作用:
            将具名认证值的原始源码与行号追加到当前扫描的候选集合。
        """
        if annotation is None or value is None or re.fullmatch(r"(?:proxy_?)?authorization", name.casefold()) is None:
            return
        source = ast.get_source_segment(content, value)
        if source is not None:
            values.append((value.lineno, source))

    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign | ast.arg) and node.annotation is not None:
            for name in ast.walk(node.annotation):
                if not isinstance(name, ast.Name) or name.end_col_offset is None:
                    continue
                raw_line = lines[name.lineno - 1].encode("utf-8")
                start = len(raw_line[:name.col_offset].decode("utf-8"))
                end = len(raw_line[:name.end_col_offset].decode("utf-8"))
                spans.add((name.lineno, start, end))
        if isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name):
                append_value(node.target.id, node.annotation, node.value)
            elif isinstance(node.target, ast.Attribute):
                append_value(node.target.attr, node.annotation, node.value)
        elif isinstance(node, ast.arguments):
            positional = [*node.posonlyargs, *node.args]
            for argument, default in zip(positional[len(positional) - len(node.defaults):], node.defaults, strict=True):
                append_value(argument.arg, argument.annotation, default)
            for argument, keyword_default in zip(node.kwonlyargs, node.kw_defaults, strict=True):
                append_value(argument.arg, argument.annotation, keyword_default)
        elif isinstance(node, ast.Compare):
            for operand in (node.left, *node.comparators):
                if not isinstance(operand, ast.Constant) or not isinstance(operand.value, str | bytes):
                    continue
                marker = (
                    operand.value.decode("ascii", errors="replace")
                    if isinstance(operand.value, bytes) else operand.value
                )
                if (
                    _PRIVATE_KEY_BEGIN_PATTERN.fullmatch(marker) is None
                    or operand.end_lineno is None or operand.end_col_offset is None
                ):
                    continue
                start = len(lines[operand.lineno - 1].encode("utf-8")[:operand.col_offset].decode("utf-8"))
                end = len(lines[operand.end_lineno - 1].encode("utf-8")[:operand.end_col_offset].decode("utf-8"))
                markers.append((operand.lineno, start, operand.end_lineno, end))
    return frozenset(spans), tuple(markers), tuple(values)


def scan_text(content: str, *, path: str) -> tuple[CredentialFinding, ...]:
    """扫描一个文本，只返回不包含命中原文的位置诊断。

    参数:
        content（str）表示已通过仓库文本读取边界取得的完整文件内容。
        path（str）表示失败定位使用的仓库相对路径。

    返回:
        tuple[CredentialFinding, ...]: 按行顺序排列、且不携带疑似凭据值的命中集合。
    """

    findings: list[CredentialFinding] = []
    # AST 按 CR/LF 物理行定位；Unicode 展示分隔符不能改变语法例外的行列。
    normalized_content = content.replace("\r\n", "\n").replace("\r", "\n")
    lines = tuple(normalized_content.split("\n"))
    annotation_names, private_key_markers, authorization_values = (
        _python_credential_syntax(normalized_content, lines)
        if Path(path).suffix.casefold() == ".py"
        and ("authorization" in content.casefold() or "-----BEGIN " in content)
        else (frozenset(), (), ())
    )
    is_markdown = Path(path).suffix.casefold() in {".md", ".markdown"}
    literal_rows = _markdown_literal_row_indexes(lines) if is_markdown else frozenset()
    table_rows = _markdown_table_row_indexes(lines, literal_rows=literal_rows) if is_markdown else frozenset()
    for line_index, line in enumerate(lines):
        line_number = line_index + 1
        fragments = _line_scan_fragments(
            line,
            is_markdown=is_markdown,
            is_table_row=line_index in table_rows,
            is_literal_row=line_index in literal_rows,
        )
        finding: CredentialFinding | None = None
        for rule in _RULES:
            if rule.category == "authorization_header" and any(
                assigned_line == line_number and _is_high_confidence_value(value, authorization=True)
                for assigned_line, value in authorization_values
            ):
                finding = CredentialFinding(rule.category, path, line_number)
                findings.append(finding)
                break
            for fragment in fragments:
                if not rule.applies_to(fragment, fragment.casefold()):
                    continue
                for matched in rule.pattern.finditer(fragment):
                    if rule.category == "private_key" and any(
                        (first_line, first_column) <= (line_number, matched.start())
                        and (line_number, matched.end()) <= (last_line, last_column)
                        for first_line, first_column, last_line, last_column in private_key_markers
                    ):
                        continue
                    if (
                        rule.category == "authorization_header"
                        and (line_number, *matched.span("value")) in annotation_names
                    ):
                        continue
                    if rule.value_group is not None and not _is_high_confidence_value(
                        matched.group(rule.value_group), authorization=rule.category == "authorization_header",
                    ):
                        continue
                    finding = CredentialFinding(rule.category, path, line_number)
                    break
                if finding is not None:
                    break
            if finding is not None:
                findings.append(finding)
                break
    return tuple(findings)


def scan_repository(root: Path) -> tuple[CredentialFinding, ...]:
    """扫描全部 Git 候选文本；文件摘要与冻结身份不能替代凭据内容检查。

    参数:
        root（Path）表示待扫描且必须真实存在的 Git 仓库根目录。

    返回:
        tuple[CredentialFinding, ...]: 全部活动候选文件中的高置信凭据位置诊断。
    """

    normalized_root = root.resolve(strict=True)
    candidates = git_candidate_batch(normalized_root)
    findings: list[CredentialFinding] = []
    for candidate in candidates.paths:
        relative = candidate.as_posix()
        classification = classify_governed_text_file(candidate)
        raw = candidates.read_bytes(candidate)
        if classification is None and not content_looks_like_unclassified_text(raw):
            continue
        content = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        findings.extend(scan_text(content, path=relative))
    return tuple(findings)


def parse_args() -> argparse.Namespace:
    """解析保持简洁的仓库根参数。

    返回:
        argparse.Namespace: 包含规范 ``--root`` 路径的命令行参数对象。
    """

    parser = argparse.ArgumentParser(description="扫描仓库中的高置信凭据")
    parser.add_argument("--root", type=Path, default=ROOT, help="待扫描的仓库根目录")
    return parser.parse_args()


def main() -> int:
    """执行凭据专扫，失败时不回显疑似凭据。

    返回:
        int: 扫描无命中时返回 ``0``，读取失败或发现高置信凭据时返回 ``1``。
    """

    try:
        findings = scan_repository(parse_args().root)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print_fail("仓库凭据扫描")
        print_detail(exc.__class__.__name__)
        return 1
    if findings:
        print_fail("仓库凭据扫描")
        for finding in findings:
            print_detail(finding.render())
        return 1
    print_pass("仓库凭据扫描")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
