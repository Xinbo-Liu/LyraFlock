"""生成或检查 README 中按物理导航边界分区的仓库职责投影。

Git 候选文件按 README 所在目录划分浏览范围，不声明架构所有权、公开导入面或运行授权。
活动目录展开文件职责，下级 README 展示标题入口，冻结或归档目录注明只读；同步器仅改写合法 v2 marker 区，
并以同一冻结输入、批量 CAS 与写后精确复核阻断竞态覆盖和半批次成功声明。
"""

from __future__ import annotations

import argparse
import difflib
import html
import posixpath
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Final
from urllib.parse import quote

from scripts.common.console import print_detail, print_fail, print_pass
from scripts.common.generated_regions import (
    MarkdownGeneratedRegion,
    parse_markdown_generated_region,
    strip_preparsed_markdown_generated_region,
    synchronize_preparsed_markdown_generated_region,
)
from scripts.common.readme_lifecycle import (
    ReadmeLifecycle,
    parse_readme_lifecycle_metadata,
)
from scripts.common.repository_files import (
    ValidatedCandidateBatch,
    git_candidate_batch,
    validated_candidate_batch,
)
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.repository_outputs import write_repository_text_files
from scripts.common.responsibility_text import markdown_title
from scripts.common.text_identity import contains_unsafe_visible_text
from scripts.docs.repository_responsibility_contract import (
    RESPONSIBILITY_REGION_NOTICE,
    RESPONSIBILITY_REGION_SPEC,
)
from scripts.docs.repository_responsibility_sources import (
    FileResponsibility,
    RepositoryResponsibilityProvider,
)

_ROOT_README: Final[Path] = Path("README.md")
_MARKDOWN_TEXT_ESCAPE_PATTERN: Final[re.Pattern[str]] = re.compile(r"([\\`*_\[\]])")
_INLINE_CODE_TOKEN_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?<!`)``(?P<rest>[^`\r\n]+)``(?!`)" r"|(?<!`)`(?P<markdown>[^`\r\n]+)`(?!`)"
)
_CHECK_DIFF_MAX_LINES: Final[int] = 80


@dataclass(frozen=True, slots=True)
class ReadmeBoundary:
    """一个 README 物理导航边界及其有效生命周期和上级边界。"""

    path: Path
    lifecycle: ReadmeLifecycle
    parent: Path | None


@dataclass(frozen=True, slots=True)
class RepositoryResponsibilitySnapshot:
    """保存单次冻结 candidate 的分区、职责，以及 README/活动文件的精确输入字节。"""

    candidate_files: tuple[Path, ...]
    candidate_payloads: Mapping[Path, bytes]
    boundary_readmes: tuple[Path, ...]
    active_targets: tuple[Path, ...]
    terminal_boundaries: tuple[Path, ...]
    cleanup_targets: tuple[Path, ...]
    boundaries: Mapping[Path, ReadmeBoundary]
    boundary_children: Mapping[Path, tuple[Path, ...]]
    file_boundaries: Mapping[Path, Path]
    files_by_boundary: Mapping[Path, tuple[Path, ...]]
    responsibilities: Mapping[Path, FileResponsibility]
    boundary_titles: Mapping[Path, str]
    generated_regions: Mapping[Path, MarkdownGeneratedRegion | None]
    _candidate_batch: ValidatedCandidateBatch = field(repr=False, compare=False)


def _readme_for_directory(parts: tuple[str, ...], owners: dict[tuple[str, ...], Path]) -> Path:
    """取本目录或最近祖先的 README。根 README 与各级入口已登记，同级文件共享查询结果。"""
    if parts not in owners:
        ancestor = parts[:-1]
        while ancestor not in owners:
            ancestor = ancestor[:-1]
        owners[parts] = owners[ancestor]
    return owners[parts]


@dataclass(slots=True)
class _RenderTreeNode:
    """保存一个活动 README 生成区内的结构目录、文件和下级边界。"""

    directory_path: Path
    children: dict[str, _RenderTreeNode] = field(default_factory=dict)
    files: list[Path] = field(default_factory=list)
    boundary_readme: Path | None = None

    def ensure_child(self, name: str, *, directory_path: Path) -> _RenderTreeNode:
        """读取已有渲染节点，仅在首次经过该目录时创建节点。

        参数:
            name（str）表示当前目录的直接子目录名。
            directory_path（Path）表示首次创建时使用的仓库相对目录路径。

        返回:
            _RenderTreeNode: 当前渲染树独占的子节点；命中时保留其文件和边界。
        """

        child = self.children.get(name)
        if child is None:
            child = _RenderTreeNode(directory_path=directory_path)
            self.children[name] = child
        return child


def build_repository_responsibility_snapshot(
    root: Path = REPOSITORY_ROOT,
    *,
    candidate_files: Iterable[Path] | None = None,
    provider: RepositoryResponsibilityProvider | None = None,
) -> RepositoryResponsibilitySnapshot:
    """从同一安全 candidate 批次建立完整物理导航分区和职责摘要。

    冻结候选文件的路径和身份。仅读取 README、发布身份和活动职责文件正文，terminal
    叶文件不读取、不调用职责 provider，也不进入写集。

    参数:
        root（Path）表示待建立导航快照的可信仓库根。
        candidate_files（Iterable[Path] | None）表示测试可注入的候选闭包；为空时读取安全 Git 候选。
        provider（RepositoryResponsibilityProvider | None）表示测试可注入的职责 provider。

    返回:
        RepositoryResponsibilitySnapshot: 共享一次稳定读取所得的生命周期、唯一分区、职责与必要精确字节。

    异常:
        OSError: 候选枚举、元数据或必要文件读取失败时原样传播。
        UnicodeError: 活动 README不是合法 UTF-8 时抛出。
        ValueError: 候选、生命周期、marker、发布身份或职责摘要不满足合同时抛出。
    """

    batch = git_candidate_batch(root) if candidate_files is None else validated_candidate_batch(root, candidate_files)
    candidates = tuple(sorted(batch.paths, key=_portable_path_key))
    if len(candidates) != len(set(candidates)):
        raise ValueError("Git 候选文件集合包含重复路径")
    readmes = tuple(path for path in candidates if path.name == "README.md")
    if _ROOT_README not in readmes:
        raise ValueError("仓库根 README.md 必须存在并形成根导航边界")

    initial_payload_paths = set(readmes)
    payloads = {
        path: batch.read_bytes(path)
        for path in sorted(initial_payload_paths, key=_portable_path_key)
    }
    readme_sources = {path: _decode_readme(path, payloads[path]) for path in readmes}
    directory_owners = {readme.parent.parts: readme for readme in readmes}

    boundaries = _build_readme_boundaries(
        readmes,
        readme_sources=readme_sources,
        directory_owners=directory_owners,
    )
    if boundaries[_ROOT_README].lifecycle is not ReadmeLifecycle.ACTIVE:
        raise ValueError("仓库根 README.md 必须保持活动，不能把整个当前仓库降级为只读导航子树")
    generated_regions = {
        path: parse_markdown_generated_region(
            path,
            readme_sources[path],
            spec=RESPONSIBILITY_REGION_SPEC,
        )
        for path in readmes
    }
    active_targets = tuple(path for path in readmes if boundaries[path].lifecycle is ReadmeLifecycle.ACTIVE)
    terminal_boundaries = tuple(path for path in readmes if boundaries[path].lifecycle is not ReadmeLifecycle.ACTIVE)
    cleanup_targets = tuple(path for path in terminal_boundaries if generated_regions[path] is not None)

    file_boundaries = {path: _readme_for_directory(path.parts[:-1], directory_owners) for path in candidates}
    files_by_boundary_mutable: dict[Path, list[Path]] = {path: [] for path in readmes}
    for path, file_boundary in file_boundaries.items():
        files_by_boundary_mutable[file_boundary].append(path)

    boundary_children_mutable: dict[Path, list[Path]] = {path: [] for path in readmes}
    for path, readme_boundary in boundaries.items():
        if readme_boundary.parent is not None:
            boundary_children_mutable[readme_boundary.parent].append(path)
    boundary_children = {
        path: tuple(sorted(children, key=_portable_path_key)) for path, children in boundary_children_mutable.items()
    }

    active_files = tuple(
        path for path in candidates if boundaries[file_boundaries[path]].lifecycle is ReadmeLifecycle.ACTIVE
    )
    for path in active_files:
        if path not in payloads:
            payloads[path] = batch.read_bytes(path)
    if provider is None:
        responsibility_provider = RepositoryResponsibilityProvider.production(active_files)
    else:
        responsibility_provider = provider
        responsibility_provider.validate_registry(active_files)
    responsibilities = {
        path: (
            responsibility_provider.describe(path, payloads[path], readme_region=generated_regions[path])
            if path.name == "README.md"
            else responsibility_provider.describe(path, payloads[path])
        )
        for path in active_files
    }
    boundary_titles = _readme_boundary_titles(
        boundaries, readme_sources, generated_regions, responsibilities,
    )
    batch.require_unchanged()
    return RepositoryResponsibilitySnapshot(
        candidate_files=candidates,
        candidate_payloads=MappingProxyType(payloads),
        boundary_readmes=readmes,
        active_targets=active_targets,
        terminal_boundaries=terminal_boundaries,
        cleanup_targets=cleanup_targets,
        boundaries=MappingProxyType(boundaries),
        boundary_children=MappingProxyType(boundary_children),
        file_boundaries=MappingProxyType(file_boundaries),
        files_by_boundary=MappingProxyType(
            {path: tuple(sorted(files, key=_portable_path_key)) for path, files in files_by_boundary_mutable.items()}
        ),
        responsibilities=MappingProxyType(responsibilities),
        boundary_titles=MappingProxyType(boundary_titles),
        generated_regions=MappingProxyType(generated_regions),
        _candidate_batch=batch,
    )


def build_synchronized_readmes(
    root: Path = REPOSITORY_ROOT,
    *,
    candidate_files: Iterable[Path] | None = None,
    provider: RepositoryResponsibilityProvider | None = None,
) -> tuple[RepositoryResponsibilitySnapshot, Mapping[Path, str]]:
    """构造所有活动目标和 lifecycle cleanup 目标的期望文本，但不写工作树。

    参数:
        root（Path）表示待计算导航期望文本的可信仓库根。
        candidate_files（Iterable[Path] | None）表示测试可注入的候选闭包；为空时读取安全 Git 候选。
        provider（RepositoryResponsibilityProvider | None）表示测试可注入的职责 provider。

    返回:
        tuple[RepositoryResponsibilitySnapshot, Mapping[Path, str]]: 冻结快照及所有活动和 cleanup
        README 到完整期望文本的只读映射。

    异常:
        OSError: 候选枚举、元数据或文件读取失败时原样传播。
        UnicodeError: 活动 README不是合法 UTF-8 时抛出。
        ValueError: 快照输入或生成区同步不满足合同时抛出。
        RuntimeError: 快照分区不守恒或同步后区域身份丢失时抛出。
    """

    snapshot = build_repository_responsibility_snapshot(
        root,
        candidate_files=candidate_files,
        provider=provider,
    )
    expected: dict[Path, str] = {}
    for readme in snapshot.active_targets:
        source = _decode_readme(readme, snapshot.candidate_payloads[readme])
        expected[readme] = synchronize_preparsed_markdown_generated_region(
            readme,
            source,
            spec=RESPONSIBILITY_REGION_SPEC,
            generated_body=render_readme_responsibility_body(readme, snapshot) or None,
            region=snapshot.generated_regions[readme],
        )
    for readme in snapshot.cleanup_targets:
        source = _decode_readme(readme, snapshot.candidate_payloads[readme])
        expected[readme] = synchronize_preparsed_markdown_generated_region(
            readme,
            source,
            spec=RESPONSIBILITY_REGION_SPEC,
            generated_body=None,
            region=snapshot.generated_regions[readme],
        )
    snapshot._candidate_batch.require_unchanged()
    return snapshot, MappingProxyType(expected)


def render_readme_responsibility_body(
    readme: Path,
    snapshot: RepositoryResponsibilitySnapshot,
) -> str:
    """渲染不含 marker 和签名的 v2 物理职责导航正文。

    参数:
        readme（Path）表示要渲染的活动 README 仓库相对路径。
        snapshot（RepositoryResponsibilitySnapshot）表示同一 candidate 批次形成的完整导航快照。

    返回:
        str: 目录、下级 README 和文件职责的 Markdown 正文。只有当前 README 时返回空字符串。

    异常:
        ValueError: 目标不是活动 README，或摘要无法安全渲染时抛出。
    """

    if readme not in snapshot.active_targets:
        raise ValueError(f"职责导航渲染目标不是活动 README: {readme.as_posix()}")
    boundary_files = snapshot.files_by_boundary[readme]
    listed_files = tuple(path for path in boundary_files if path != readme)
    children = snapshot.boundary_children[readme]
    if not listed_files and not children:
        return ""
    root = _RenderTreeNode(directory_path=readme.parent)
    for path in listed_files:
        relative_parent = _relative_to_boundary(path.parent, readme)
        node = root
        current_directory = readme.parent
        for part in relative_parent.parts:
            current_directory = current_directory / part
            node = node.ensure_child(part, directory_path=current_directory)
        node.files.append(path)
    for child in children:
        relative_directory = _relative_to_boundary(child.parent, readme)
        node = root
        current_directory = readme.parent
        for part in relative_directory.parts:
            current_directory = current_directory / part
            node = node.ensure_child(part, directory_path=current_directory)
        if node.boundary_readme is not None:
            raise RuntimeError(f"职责导航树目录重复绑定 README: {child.parent.as_posix()}")
        node.boundary_readme = child

    lines = [
        RESPONSIBILITY_REGION_NOTICE,
        "",
        "<details>",
        "<summary>展开目录与文件职责</summary>",
        "",
    ]
    lines.extend(_render_tree_node(root, readme=readme, snapshot=snapshot, depth=0))
    lines.extend(("", "</details>"))
    return "\n".join(lines)


def _build_readme_boundaries(
    readmes: Sequence[Path],
    *,
    readme_sources: Mapping[Path, str],
    directory_owners: dict[tuple[str, ...], Path],
) -> dict[Path, ReadmeBoundary]:
    """合并路径生命周期、显式元数据和父级继承，形成唯一有效边界。"""

    result: dict[Path, ReadmeBoundary] = {}
    for readme in sorted(readmes, key=lambda path: (len(path.parent.parts), _portable_path_key(path))):
        declared = parse_readme_lifecycle_metadata(readme, readme_sources[readme])
        local_lifecycle = declared or ReadmeLifecycle.ACTIVE
        parent = None if readme == _ROOT_README else _readme_for_directory(readme.parent.parent.parts, directory_owners)
        if parent is not None:
            parent_lifecycle = result[parent].lifecycle
            if parent_lifecycle is not ReadmeLifecycle.ACTIVE:
                if declared is None:
                    local_lifecycle = parent_lifecycle
                elif local_lifecycle is not parent_lifecycle:
                    raise ValueError("只读 README 子树不得重开活动或切换生命周期: " f"{readme.as_posix()}")
                else:
                    local_lifecycle = parent_lifecycle
        result[readme] = ReadmeBoundary(
            path=readme,
            lifecycle=local_lifecycle,
            parent=parent,
        )
    return result


def _readme_boundary_titles(
    boundaries: Mapping[Path, ReadmeBoundary],
    readme_sources: Mapping[Path, str],
    generated_regions: Mapping[Path, MarkdownGeneratedRegion | None],
    responsibilities: Mapping[Path, FileResponsibility],
) -> dict[Path, str]:
    """复用活动 README 的标题，只读文档缺少可展示的标题时使用通用标签。"""

    titles: dict[Path, str] = {}
    for readme, boundary in boundaries.items():
        responsibility = responsibilities.get(readme)
        try:
            title = responsibility.title if responsibility is not None else None
            if title is None:
                manual_source = strip_preparsed_markdown_generated_region(
                    readme_sources[readme], region=generated_regions[readme],
                )
                title = markdown_title(readme, manual_source)
            _escape_markdown_text(title)
        except ValueError:
            if boundary.lifecycle is ReadmeLifecycle.ACTIVE:
                raise
            title = "只读文档"
        titles[readme] = title
    return titles


def _render_tree_node(
    node: _RenderTreeNode,
    *,
    readme: Path,
    snapshot: RepositoryResponsibilitySnapshot,
    depth: int,
) -> list[str]:
    """递归渲染目录、下级 README 标题和文件职责。"""

    lines: list[str] = []
    indentation = "  " * depth
    for name in sorted(node.children, key=lambda value: (value.casefold(), value)):
        child = node.children[name]
        label = _escape_markdown_text(name + "/")
        if child.boundary_readme is not None:
            boundary_path = child.boundary_readme
            boundary = snapshot.boundaries[boundary_path]
            target = _relative_link(readme, boundary_path)
            title = _escape_markdown_text(snapshot.boundary_titles[boundary_path])
            if boundary.lifecycle is ReadmeLifecycle.ACTIVE:
                lines.append(f"{indentation}- **[{label}]({target})** — {title}")
            else:
                status = "冻结，只读" if boundary.lifecycle is ReadmeLifecycle.FROZEN else "归档，只读"
                lines.append(f"{indentation}- **[{label}]({target})** — {title}（{status}）")
            continue
        target = _relative_link(readme, child.directory_path)
        lines.append(f"{indentation}- **[{label}]({target})**")
        lines.extend(
            _render_tree_node(
                child,
                readme=readme,
                snapshot=snapshot,
                depth=depth + 1,
            )
        )
    for path in sorted(node.files, key=_portable_path_key):
        responsibility = snapshot.responsibilities[path]
        target = _relative_link(readme, path)
        label = _escape_markdown_text(path.name)
        summary = _render_responsibility_summary(responsibility.summary)
        lines.append(f"{indentation}- [{label}]({target}) — {summary}")
    return lines


def _decode_readme(path: Path, payload: bytes) -> str:
    """严格解码 README 且拒绝会被写入器静默移除的 UTF-8 BOM。"""

    if payload.startswith(b"\xef\xbb\xbf"):
        raise ValueError(f"README 不得携带 UTF-8 BOM: {path.as_posix()}")
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"README 不是严格 UTF-8 文本: {path.as_posix()}") from exc


def _relative_to_boundary(directory: Path, readme: Path) -> Path:
    """返回目录相对 README 所在物理边界的路径。"""

    if readme.parent == Path("."):
        return directory
    return directory.relative_to(readme.parent)


def _relative_link(readme: Path, target: Path) -> str:
    """生成从 README 到目标的 UTF-8 百分号编码 POSIX 相对链接。"""

    base = readme.parent.as_posix()
    relative = posixpath.relpath(target.as_posix(), base if base != "." else ".")
    return quote(relative, safe="/")


def _portable_path_key(path: Path) -> tuple[str, str]:
    """返回跨平台大小写稳定排序键，并以原拼写消除并列。"""

    value = path.as_posix()
    return value.casefold(), value


def _escape_markdown_text(value: str) -> str:
    """把路径标签、标题或职责摘要转义为无注入能力的 Markdown 普通文字。"""

    if contains_unsafe_visible_text(value):
        raise ValueError("职责导航标签含控制或不可见 Unicode 字符")
    escaped_html = html.escape(value, quote=False)
    return _MARKDOWN_TEXT_ESCAPE_PATTERN.sub(r"\\\1", escaped_html)


def _render_responsibility_summary(value: str) -> str:
    """安全渲染普通文字和结构完整的受控行内代码 token。"""

    rendered: list[str] = []
    cursor = 0
    for match in _INLINE_CODE_TOKEN_PATTERN.finditer(value):
        rendered.append(_escape_markdown_text(value[cursor : match.start()]))
        content = match.group("rest") or match.group("markdown") or ""
        if content and content == content.strip() and not contains_unsafe_visible_text(content):
            rendered.append(f"`{html.escape(content, quote=False)}`")
        else:
            rendered.append(_escape_markdown_text(match.group()))
        cursor = match.end()
    rendered.append(_escape_markdown_text(value[cursor:]))
    return "".join(rendered)


def _drifted_readmes(
    snapshot: RepositoryResponsibilitySnapshot,
    expected: Mapping[Path, str],
) -> tuple[Path, ...]:
    """返回期望 UTF-8 字节与冻结输入不同的活动或 cleanup README。"""

    return tuple(
        path
        for path in sorted(expected, key=_portable_path_key)
        if expected[path].encode("utf-8") != snapshot.candidate_payloads[path]
    )


def _drift_preview_lines(
    path: Path,
    current_payload: bytes,
    expected_text: str,
) -> tuple[str, ...]:
    """生成有界 unified diff，使只读检查失败可直接定位而不淹没 CI 日志。"""

    try:
        current_text = current_payload.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"职责导航当前 README 不是合法 UTF-8: {path.as_posix()}") from error
    lines = tuple(
        difflib.unified_diff(
            current_text.splitlines(),
            expected_text.splitlines(),
            fromfile=f"{path.as_posix()} (current)",
            tofile=f"{path.as_posix()} (expected)",
            n=2,
            lineterm="",
        )
    )
    if len(lines) <= _CHECK_DIFF_MAX_LINES:
        return lines
    omitted = len(lines) - _CHECK_DIFF_MAX_LINES
    return (*lines[:_CHECK_DIFF_MAX_LINES], f"... 职责导航 diff 已截断 {omitted} 行")


def _require_same_candidate_paths(
    expected: Collection[Path],
    current: Collection[Path],
) -> None:
    """拒绝生成计算后发生的 candidate 新增、删除或移动。"""

    if frozenset(expected) == frozenset(current) and len(expected) == len(current):
        return
    removed = sorted(frozenset(expected) - frozenset(current), key=_portable_path_key)
    added = sorted(frozenset(current) - frozenset(expected), key=_portable_path_key)
    details = []
    if removed:
        details.append("删除/移动: " + ", ".join(path.as_posix() for path in removed[:5]))
    if added:
        details.append("新增/移动: " + ", ".join(path.as_posix() for path in added[:5]))
    raise ValueError("职责导航输入的候选文件在处理期间发生变化；" + "；".join(details))


def _write_and_verify(
    root: Path,
    snapshot: RepositoryResponsibilitySnapshot,
    expected: Mapping[Path, str],
    drifted: Sequence[Path],
) -> RepositoryResponsibilitySnapshot:
    """以一次 CAS 批量事务写入 README，并复核已读字节与全部 candidate 身份。"""

    snapshot._candidate_batch.require_unchanged()
    current_batch = git_candidate_batch(root)
    _require_same_candidate_paths(snapshot.candidate_files, current_batch.paths)
    # 二次枚举自身稳定并不能证明旧快照在枚举窗口内没有被同路径、同字节的新 inode 替换；
    # writer 之前必须重新闭合原批次身份，再闭合当前批次。
    snapshot._candidate_batch.require_unchanged()
    current_batch.require_unchanged()
    outputs = tuple((path, expected[path]) for path in drifted)
    expected_bytes = {path: snapshot.candidate_payloads[path] for path in drifted}
    write_repository_text_files(
        root,
        outputs,
        expected_current_bytes=expected_bytes,
    )

    written = frozenset(drifted)
    untouched = tuple(path for path in snapshot.candidate_files if path not in written)
    snapshot._candidate_batch.require_unchanged(untouched)
    current_batch.require_unchanged(untouched)
    verified, verified_expected = build_synchronized_readmes(root)
    if _drifted_readmes(verified, verified_expected):
        raise ValueError("职责导航写入后仍与重新计算结果不一致")
    for path, original_payload in snapshot.candidate_payloads.items():
        expected_payload = expected[path].encode("utf-8") if path in written else original_payload
        if verified.candidate_payloads.get(path) != expected_payload:
            raise ValueError(f"职责导航写入期间已读取候选发生变化: {path.as_posix()}")
    snapshot._candidate_batch.require_unchanged(untouched)
    current_batch.require_unchanged(untouched)
    verified._candidate_batch.require_unchanged()
    return verified


def main(argv: Sequence[str] | None = None) -> int:
    """同步或检查全部活动 README 和合法 lifecycle cleanup 区。

    参数:
        argv（Sequence[str] | None）表示测试可注入参数；为空时读取进程命令行。

    返回:
        int: 同步成功或检查一致时返回零；输入、生成、写入错误或检查发现不一致时返回一。

    副作用:
        ``--write`` 以一次可恢复 CAS 批量事务改写合法生成区；两种模式均向标准输出报告结果。
    """

    parser = argparse.ArgumentParser(description="同步或检查 README 仓库职责导航 v2")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="批量同步活动生成区并清理只读生成区")
    mode.add_argument("--check", action="store_true", help="只读检查文件职责和生成区一致性")
    arguments = parser.parse_args(argv)
    try:
        snapshot, expected = build_synchronized_readmes(REPOSITORY_ROOT)
        drifted = _drifted_readmes(snapshot, expected)
        if arguments.write and drifted:
            snapshot = _write_and_verify(REPOSITORY_ROOT, snapshot, expected, drifted)
    except (OSError, ValueError) as exc:
        print_fail("仓库职责导航输入、生成或写入")
        print_detail(str(exc))
        return 1

    if not arguments.write and drifted:
        print_fail("仓库职责导航不一致")
        for path in drifted:
            print_detail(path.as_posix())
            for line in _drift_preview_lines(
                path,
                snapshot.candidate_payloads[path],
                expected[path],
            ):
                print_detail(line)
        return 1
    action = "已同步" if arguments.write else "一致"
    print_pass(f"仓库职责导航{action}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
