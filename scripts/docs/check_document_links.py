"""检查仓库 Markdown 的本地文件、目录、标题锚点和源码行号链接。

解析器跳过外链和代码围栏中的示例。仓库内目标按 Git 候选文件及其目录核对拼写，
Markdown 锚点取自实际标题和 HTML 标记，源码行号取自目标文件。
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import cache
from html.parser import HTMLParser
from pathlib import Path
from typing import Final
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token

from scripts.common.console import print_fail, print_pass
from scripts.common.repository_files import (
    git_candidate_batch,
    validated_candidate_batch,
)
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.docs.markdown_text import iter_heading_sections


class _RawLinkMarkdownIt(MarkdownIt):
    """保留原始链接目标、把编码与路径验证交给治理规则的解析器。"""

    def normalizeLink(self, url: str) -> str:  # noqa: N802 - 覆盖第三方既有 API。
        """保留解析器读到的原始链接目标，供本模块自行验证编码。

        参数:
            url（str）表示 Markdown 语法解析出的未规范化链接。

        返回:
            str: 未自动补写百分号转义的原始链接。
        """

        return url


_PARSER: Final[MarkdownIt] = _RawLinkMarkdownIt("commonmark")
_INVALID_PERCENT_ESCAPE_PATTERN: Final[re.Pattern[str]] = re.compile(r"%(?![0-9A-Fa-f]{2})")
_HTML_HREF_TAGS: Final[frozenset[str]] = frozenset({"a", "area", "link"})
_HTML_SRC_TAGS: Final[frozenset[str]] = frozenset({"audio", "iframe", "img", "script", "source", "video"})
_CONTROL_CHARACTER_PATTERN: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")
_SOURCE_LINE_FRAGMENT: Final[re.Pattern[str]] = re.compile(r"L([1-9][0-9]*)(?:-L([1-9][0-9]*))?")


class _HTMLMetadataParser(HTMLParser):
    """从原始 HTML 中提取本地链接候选和显式锚点，自动忽略注释。"""

    def __init__(self) -> None:
        """初始化空链接、锚点集合及启用字符引用解码的 HTML 解析器。"""

        super().__init__(convert_charrefs=True)
        self.targets: list[str] = []
        self.anchors: set[str] = set()

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        """读取普通或自闭合标签中的 href、src、id 和 name。

        参数:
            tag（str）表示 HTMLParser 已规范为小写的标签名。
            attrs（list[tuple[str, str | None]]）表示标签属性及其可选值。
        """

        attributes = {name.casefold(): value for name, value in attrs if value is not None}
        for anchor_attribute in ("id", "name"):
            anchor = attributes.get(anchor_attribute)
            if anchor:
                self.anchors.add(anchor)
        target_attribute = "href" if tag in _HTML_HREF_TAGS else "src" if tag in _HTML_SRC_TAGS else None
        if target_attribute is not None:
            target = attributes.get(target_attribute)
            if target:
                self.targets.append(target)


@dataclass(frozen=True, slots=True, order=True)
class DocumentLinkViolation:
    """保存一个不回显敏感正文的稳定 Markdown 链接诊断。"""

    path: Path
    line: int
    code: str
    target: str
    message: str

    def render(self) -> str:
        """格式化不含文档正文的稳定诊断。

        返回:
            str: 返回 ``路径:行号 [规则] 消息: 受控目标`` 格式的单行文本，供本地验证与 CI 输出。
        """

        return f"{self.path.as_posix()}:{self.line} [{self.code}] {self.message}: {self.target}"


@dataclass(frozen=True, slots=True)
class _LocalLink:
    """保存 Markdown AST 中一个本地候选链接及其源码行。"""

    target: str
    line: int


def audit_repository_links(
    root: Path = REPOSITORY_ROOT,
    *,
    candidate_files: Iterable[Path] | None = None,
) -> tuple[DocumentLinkViolation, ...]:
    """检查全部 Markdown 的本地路径、标题锚点和源码行号。

    参数:
        root（Path）表示仓库根目录。
        candidate_files（Iterable[Path] | None）表示测试可注入的候选路径；为空时读取 Git
            已跟踪和未忽略文件。

    返回:
        tuple[DocumentLinkViolation, ...]: 去重、稳定排序的全部链接违规。

    异常:
        ValueError: 候选路径含链接、越界、大小写冲突或 Markdown 无法按 UTF-8 读取时抛出。
        OSError: Git、文件元数据或内容读取失败时原样传播。
    """

    batch = git_candidate_batch(root) if candidate_files is None else validated_candidate_batch(root, candidate_files)
    candidate_paths = frozenset(batch.paths)
    directories = {parent for path in candidate_paths for parent in path.parents}
    portable_paths = {path.as_posix().casefold(): path for path in candidate_paths | directories}
    markdown_links: dict[Path, tuple[_LocalLink, ...]] = {}
    markdown_anchors: dict[Path, frozenset[str]] = {}

    @cache
    def source_line_count(path: Path) -> int:
        """只按需读取被行号引用的候选，行界来自同一已验证批次的实际字节。"""
        return len(batch.read_bytes(path).splitlines())

    markdown_paths = sorted(
        (path for path in candidate_paths if path.suffix.casefold() == ".md"),
        key=lambda path: path.as_posix(),
    )
    for path in markdown_paths:
        tokens = _PARSER.parse(batch.read_text(path, encoding="utf-8-sig"))
        markdown_links[path], markdown_anchors[path] = _document_metadata(tokens)
        del tokens
    violations: list[DocumentLinkViolation] = []
    for source_path, links in markdown_links.items():
        for link in links:
            violation = _audit_link(
                source_path,
                link,
                candidate_files=candidate_paths,
                portable_paths=portable_paths,
                markdown_anchors=markdown_anchors,
                source_line_count=source_line_count,
            )
            if violation is not None:
                violations.append(violation)
    return tuple(sorted(
        set(violations),
        key=lambda item: (item.path.as_posix(), item.line, item.code, item.target, item.message),
    ))


def _document_metadata(tokens: Sequence[Token]) -> tuple[tuple[_LocalLink, ...], frozenset[str]]:
    """收集渲染后的链接、图片和锚点。诊断行号沿用所在 Markdown 块的起始行。"""
    links: list[_LocalLink] = []
    anchors = {slug for _, _, slug in iter_heading_sections(tokens)}

    def visit(token: Token, line: int) -> None:
        if token.type in {"link_open", "image"}:
            target = token.attrs["href" if token.type == "link_open" else "src"]
            if not isinstance(target, str):
                raise ValueError("Markdown 链接或图片目标必须为文本")
            links.append(_LocalLink(target, line))
            if token.type == "image":
                return  # 图片描述渲染为 alt 文本，其中的标记不产生导航目标。
        elif token.type in {"html_block", "html_inline"}:
            parser = _HTMLMetadataParser()
            parser.feed(token.content)
            parser.close()
            links.extend(_LocalLink(target, line) for target in parser.targets)
            anchors.update(parser.anchors)
        for child in token.children or ():
            visit(child, line)

    for token in tokens:
        visit(token, token.map[0] + 1 if token.map is not None else 1)
    return tuple(links), frozenset(anchors)


def _audit_link(
    source_path: Path,
    link: _LocalLink,
    *,
    candidate_files: frozenset[Path],
    portable_paths: dict[str, Path],
    markdown_anchors: dict[Path, frozenset[str]],
    source_line_count: Callable[[Path], int],
) -> DocumentLinkViolation | None:
    """核对一个本地目标的路径与锚点。有效目标与外部链接均无诊断。"""

    target = link.target.strip()
    try:
        parsed = urlsplit(target)
    except ValueError:
        # urlsplit 也会校验外部地址的主机名。主机名格式不参与本地目标检查。
        return None
    if parsed.scheme or parsed.netloc:
        return None

    def violation(code: str, message: str) -> DocumentLinkViolation:
        """报告链接所在行，省略目标中的查询值与片段值。"""
        return DocumentLinkViolation(source_path, link.line, code, _safe_target(target), message)

    if _INVALID_PERCENT_ESCAPE_PATTERN.search(parsed.path) or _INVALID_PERCENT_ESCAPE_PATTERN.search(parsed.fragment):
        return violation("LNK003", "链接包含无效百分号编码")
    try:
        decoded_path = unquote(parsed.path, errors="strict")
        fragment = unquote(parsed.fragment, errors="strict")
    except UnicodeDecodeError:
        return violation("LNK003", "链接包含无效百分号编码")
    if decoded_path.startswith("/"):
        return violation("LNK002", "仓库文档不得使用站点绝对路径")
    if "\\" in decoded_path:
        return violation("LNK009", "本地链接不得使用跨平台含义不一致的反斜杠")

    repository_path = _resolve_repository_path(source_path, decoded_path)
    if repository_path is None:
        return violation("LNK004", "本地链接逃逸仓库根")
    spelling = repository_path.as_posix()
    actual_path = portable_paths.get(spelling.casefold())
    if actual_path is None:
        return violation("LNK005", "本地链接目标不存在")
    if actual_path.as_posix() != spelling:
        return violation("LNK006", f"链接路径大小写与仓库不一致，应为 {actual_path.as_posix()}")
    if not fragment:
        return None
    if actual_path not in candidate_files:
        return violation("LNK007", "目录不能使用锚点")
    if actual_path in markdown_anchors:
        if fragment not in markdown_anchors[actual_path]:
            return violation("LNK008", "Markdown 标题锚点不存在")
        return None

    lines = _SOURCE_LINE_FRAGMENT.fullmatch(fragment)
    if lines is not None:
        start, end = lines[1], lines[2] or lines[1]
        count = source_line_count(actual_path)
        if max(len(start), len(end)) <= len(str(count)) and int(start) <= int(end) <= count:
            return None
    return violation("LNK007", "非 Markdown 锚点必须指向文件内有效的源码行号范围")


def _resolve_repository_path(source_path: Path, decoded_path: str) -> Path | None:
    """把已经解码的链接路径归一化到仓库相对命名空间。

    参数:
        source_path（Path）表示链接所在 Markdown 文件的仓库相对路径。
        decoded_path（str）表示已完成百分号解码、采用 POSIX 分隔符的链接路径部分。

    返回:
        Path | None: 返回消除 ``.`` 与可收敛 ``..`` 后的仓库相对路径；路径越过仓库根时返回 ``None``。
            空路径返回 ``source_path``，解析到仓库根则返回 ``Path(".")``。
    """

    if not decoded_path:
        return source_path
    base = source_path.parent.as_posix()
    joined = posixpath.normpath(posixpath.join(base if base != "." else "", decoded_path))
    if joined in {"", "."}:
        return Path(".")
    if joined == ".." or joined.startswith("../"):
        return None
    return Path(*joined.split("/"))


def _safe_target(target: str) -> str:
    """生成适合诊断输出、不会回显查询值与片段值的链接目标。

    参数:
        target（str）表示 Markdown 中未经信任的原始链接目标。

    返回:
        str: 返回替换控制字符且最多保留 160 个路径字符的展示文本；查询和片段仅显示省略标记。
    """

    parsed = urlsplit(target)
    path = _CONTROL_CHARACTER_PATTERN.sub("�", parsed.path)
    if len(path) > 160:
        path = path[:157] + "..."
    displayed = path or "<same-document>"
    if parsed.query:
        displayed += "?<omitted>"
    if parsed.fragment:
        displayed += "#<omitted>"
    return displayed


def main() -> int:
    """执行全部 Markdown 本地路径和锚点检查。

    返回:
        int: 无违规返回 0；输入无效或发现坏链返回 1。
    """

    try:
        violations = audit_repository_links()
    except (OSError, ValueError) as exc:
        print_fail(f"Markdown 链接门禁输入无效：{exc}")
        return 1
    if violations:
        for violation in violations:
            print_fail(violation.render())
        return 1
    print_pass("Markdown 本地文件、目录、标题锚点和源码行号检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
