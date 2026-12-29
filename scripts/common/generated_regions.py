"""解析并改写 Markdown 中由生成器部分拥有的唯一行级区域。

本模块只识别调用方显式提供的 marker 合同，不决定哪些文档可写，也不把部分生成文档升级为
整文件生成物。只有代码围栏外的精确独占行能声明区域所有权；已声明身份的孤儿、重复或不完整
组合必须失败，无精确身份的文字保留为手写正文。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from markdown_it import MarkdownIt

from scripts.common.text_identity import (
    commonmark_physical_lines as _commonmark_physical_lines,
)

_MARKDOWN_BLOCKS: Final[MarkdownIt] = MarkdownIt("commonmark").disable(["inline", "text_join"])


@dataclass(frozen=True, slots=True)
class MarkdownGeneratedRegionSpec:
    """调用方声明的 Markdown 部分生成区精确身份。"""

    begin_marker: str
    body_signature: str
    end_marker: str
    orphan_declarations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """核对区域身份为非空单行且互异的文本。"""

        values = (
            self.begin_marker,
            self.body_signature,
            self.end_marker,
            *self.orphan_declarations,
        )
        if any(not value or "\n" in value or "\r" in value for value in values):
            raise ValueError("Markdown 生成区身份必须是非空单行文本")
        if len(set(values)) != len(values):
            raise ValueError("Markdown 生成区 marker、签名与固定声明不得重复")


@dataclass(frozen=True, slots=True)
class MarkdownGeneratedRegion:
    """一个已经通过结构校验的 Markdown 部分生成区。"""

    span: tuple[int, int]
    body_span: tuple[int, int]


def parse_markdown_generated_region(
    path: Path,
    source: str,
    *,
    spec: MarkdownGeneratedRegionSpec,
) -> MarkdownGeneratedRegion | None:
    """按精确身份解析唯一合法生成区，拒绝残缺、重复及非独占行声明。

    参数:
        path（Path）表示诊断使用的仓库相对 Markdown 路径。
        source（str）表示完整 Markdown 正文。
        spec（MarkdownGeneratedRegionSpec）表示调用方声明的静态区域身份。

    返回:
        MarkdownGeneratedRegion | None: 存在合法区域时返回精确字符区间；没有已声明的精确身份时返回空。

    异常:
        ValueError: marker、签名、固定声明或顺序不满足唯一行级合同时抛出。
    """

    lines = _commonmark_physical_lines(source)
    protected_lines = _fenced_line_indexes(source)
    exact_lines: dict[str, list[int]] = {
        spec.begin_marker: [],
        spec.body_signature: [],
        spec.end_marker: [],
        **{declaration: [] for declaration in spec.orphan_declarations},
    }
    embedded_identities: list[tuple[int, str]] = []
    line_starts: list[int] = []
    offset = 0
    for index, physical_line in enumerate(lines):
        line_starts.append(offset)
        offset += len(physical_line)
        if index in protected_lines:
            continue
        logical_line = physical_line.removesuffix("\n").removesuffix("\r")
        if logical_line in exact_lines:
            exact_lines[logical_line].append(index)
            continue
        if any(identity in logical_line for identity in exact_lines):
            embedded_identities.append((index, logical_line))
    begin_lines = exact_lines[spec.begin_marker]
    signature_lines = exact_lines[spec.body_signature]
    end_lines = exact_lines[spec.end_marker]
    declaration_lines = [line for declaration in spec.orphan_declarations for line in exact_lines[declaration]]
    identity_count = len(begin_lines) + len(signature_lines) + len(end_lines) + len(declaration_lines)
    if identity_count == 0:
        if embedded_identities:
            raise ValueError(f"Markdown 生成区身份必须独占物理行: {path.as_posix()}:{embedded_identities[0][0] + 1}")
        return None
    if len(begin_lines) != 1 or len(signature_lines) != 1 or len(end_lines) != 1:
        raise ValueError(f"Markdown 生成区 marker 与签名必须各出现一次: {path.as_posix()}")

    begin_line = begin_lines[0]
    signature_line = signature_lines[0]
    end_line = end_lines[0]
    if signature_line != begin_line + 1 or not begin_line < signature_line < end_line:
        raise ValueError(f"Markdown 生成区 marker、签名顺序非法: {path.as_posix()}")
    if any(not begin_line < line < end_line for line in declaration_lines):
        raise ValueError(f"Markdown 生成区固定声明落在区域外: {path.as_posix()}")
    if any(len(lines_for_value) > 1 for lines_for_value in exact_lines.values()):
        raise ValueError(f"Markdown 生成区固定身份重复: {path.as_posix()}")
    for line_index, logical_line in embedded_identities:
        if not begin_line < line_index < end_line or any(
            marker in logical_line for marker in (spec.begin_marker, spec.body_signature, spec.end_marker)
        ):
            raise ValueError(f"Markdown 生成区身份必须独占物理行: {path.as_posix()}:{line_index + 1}")

    marker_start = line_starts[begin_line]
    prefix_newline_size = _preceding_newline_size(source, marker_start)
    if prefix_newline_size == 0:
        raise ValueError(f"Markdown 生成区必须拥有 marker 前的一个换行: {path.as_posix()}")
    region_start = marker_start - prefix_newline_size
    region_end = line_starts[end_line] + len(lines[end_line])
    body_start = line_starts[signature_line] + len(lines[signature_line])
    body_end = line_starts[end_line]
    return MarkdownGeneratedRegion(
        span=(region_start, region_end),
        body_span=(body_start, body_end),
    )


def strip_markdown_generated_region(
    path: Path,
    source: str,
    *,
    spec: MarkdownGeneratedRegionSpec,
) -> str:
    """删除合法生成区字符，供手写 Markdown 职责解析避免读取自身投影。

    参数:
        path（Path）表示诊断使用的仓库相对 Markdown 路径。
        source（str）表示可能包含该生成区的完整 Markdown 正文。
        spec（MarkdownGeneratedRegionSpec）表示调用方声明的静态区域身份。

    返回:
        str: 不含合法生成区的原正文；完全没有区域时保持输入逐字不变。

    异常:
        ValueError: 已声明身份残缺、重复、倒序或不独占物理行时抛出。
    """

    region = parse_markdown_generated_region(path, source, spec=spec)
    return strip_preparsed_markdown_generated_region(source, region=region)


def strip_preparsed_markdown_generated_region(
    source: str,
    *,
    region: MarkdownGeneratedRegion | None,
) -> str:
    """按同一冻结正文已经验证的 region 精确切除部分生成区。

    参数:
        source（str）表示生成区解析所依据的完整冻结正文。
        region（MarkdownGeneratedRegion | None）表示已验证区域；为空表示已证明不存在区域。

    返回:
        str: 区域外字符逐字保留的人工正文；无区域时原样返回。

    异常:
        ValueError: 预解析 span 不在调用方提供的同一正文边界内时抛出。
    """

    if region is None:
        return source
    start, end = region.span
    if not 0 <= start <= end <= len(source):
        raise ValueError("Markdown 生成区预解析 span 超出正文边界")
    return source[:start] + source[end:]


def synchronize_markdown_generated_region(
    path: Path,
    source: str,
    *,
    spec: MarkdownGeneratedRegionSpec,
    generated_body: str | None,
) -> str:
    """替换、追加或移除唯一合法区域，同时保持区域外字符逐字不变。

    ``generated_body`` 为空表示 lifecycle cleanup；非空正文不得自行携带 marker 或签名。生成区固定
    拥有 begin marker 前的一个换行，因此首次接管无论人工正文是否带 EOF 换行，cleanup 都能逐字
    恢复原正文。

    参数:
        path（Path）表示诊断使用的仓库相对 Markdown 路径。
        source（str）表示同步前的完整 Markdown 正文。
        spec（MarkdownGeneratedRegionSpec）表示调用方声明的静态区域身份。
        generated_body（str | None）表示不含 marker 的期望正文；为空时删除既有合法区域。

    返回:
        str: 区域已替换、追加或清理且区域外字节对应字符保持不变的 Markdown 正文。

    异常:
        ValueError: 原区域非法，或期望正文为空、携带保留身份时抛出。
        RuntimeError: 同步后的正文无法重新解析出期望区域时抛出。
    """

    return synchronize_preparsed_markdown_generated_region(
        path,
        source,
        spec=spec,
        generated_body=generated_body,
        region=parse_markdown_generated_region(path, source, spec=spec),
    )


def synchronize_preparsed_markdown_generated_region(
    path: Path,
    source: str,
    *,
    spec: MarkdownGeneratedRegionSpec,
    generated_body: str | None,
    region: MarkdownGeneratedRegion | None,
) -> str:
    """复用同一冻结正文已验证的 region；只有输出实际变化时才重新解析完整正文。

    参数:
        path（Path）表示诊断使用的仓库相对 Markdown 路径。
        source（str）表示生成区解析所依据的完整冻结正文。
        spec（MarkdownGeneratedRegionSpec）表示调用方声明的静态区域身份。
        generated_body（str | None）表示不含 marker 的期望正文；为空时只清理既有区域。
        region（MarkdownGeneratedRegion | None）表示已验证区域；为空表示已证明不存在区域。

    返回:
        str: 区域已替换、追加或清理，且区域外字符保持不变的完整正文。

    异常:
        ValueError: span 越界、期望正文为空或携带保留身份时抛出。
        RuntimeError: 同步输出无法重新解析出唯一合法区域时抛出。
    """

    if generated_body is None:
        return strip_preparsed_markdown_generated_region(source, region=region)

    body = generated_body.rstrip("\r\n")
    if not body:
        raise ValueError(f"Markdown 生成区正文不得为空: {path.as_posix()}")
    newline = _document_newline(source)
    rendered = newline.join(
        (
            spec.begin_marker,
            spec.body_signature,
            body.replace("\r\n", "\n").replace("\r", "\n").replace("\n", newline),
            spec.end_marker,
        )
    )
    rendered += newline
    if region is None:
        synchronized = source + newline + rendered
    else:
        start, end = region.span
        if not 0 <= start <= end <= len(source):
            raise ValueError("Markdown 生成区预解析 span 超出正文边界")
        synchronized = source[:start] + newline + rendered + source[end:]
    # 同一输入已经过 parse；没有任何字节改变时，其正文和区域身份结论也没有改变。
    if region is not None and synchronized == source:
        return source
    if _body_contains_reserved_identity(body, spec=spec):
        raise ValueError(f"Markdown 生成区正文不得自行携带 marker 或签名: {path.as_posix()}")
    if parse_markdown_generated_region(path, synchronized, spec=spec) is None:
        raise RuntimeError(f"Markdown 生成区同步后身份丢失: {path.as_posix()}")
    return synchronized


def _preceding_newline_size(source: str, marker_start: int) -> int:
    """返回 begin marker 之前由生成区拥有的单个换行字符数。"""

    if source[max(0, marker_start - 2) : marker_start] == "\r\n":
        return 2
    if marker_start > 0 and source[marker_start - 1] in {"\n", "\r"}:
        return 1
    return 0


def _fenced_line_indexes(source: str) -> frozenset[int]:
    """返回 MarkdownIt 已识别代码围栏覆盖的全部物理行号。"""

    protected: set[int] = set()
    for token in _MARKDOWN_BLOCKS.parse(source):
        if token.type != "fence" or token.map is None:
            continue
        start, end = token.map
        protected.update(range(start, end))
    return frozenset(protected)


def _body_contains_reserved_identity(
    body: str,
    *,
    spec: MarkdownGeneratedRegionSpec,
) -> bool:
    """判断待渲染正文是否含会破坏下次结构解析的保留独占行。"""

    reserved = {
        spec.begin_marker,
        spec.body_signature,
        spec.end_marker,
    }
    return any(line.removesuffix("\r") in reserved for line in body.splitlines())


def _document_newline(source: str) -> str:
    """沿用文档已经采用的首个换行风格，空文档默认使用 LF。"""

    first_newline = re.search(r"\r\n|\r|\n", source)
    if first_newline is None:
        return "\n"
    return first_newline.group()
