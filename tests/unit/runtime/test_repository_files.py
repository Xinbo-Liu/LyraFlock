"""仓库布局与候选文件发现测试。"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from scripts.common import repository_files
from scripts.common.generated_documents import (
    BUSINESS_WORKBENCH_SCHEMA_TYPES_PATH,
    PYPROJECT_PATH,
    PYTHON_VERSION_PATH,
    is_fully_generated_artifact_path,
)
from scripts.common.repository_files import (
    _record_portable_path_prefixes,
    classify_governed_text_file,
    git_candidate_files,
    is_governed_text_file,
    snapshot_repository_inputs,
    validated_candidate_batch,
)
from scripts.common.stable_file_input import open_stable_regular_file_descriptor


def test_governed_text_rule_covers_security_scanner_inputs() -> None:
    """受治理文本闭集必须覆盖源码、配置、脚本和锁文件并排除二进制。"""

    governed_paths = (
        Path("frontend/src/app/App.tsx"),
        Path("frontend/scripts/runtime.cjs"),
        Path("frontend/src/types/model.cts"),
        Path("frontend/runtime-config.mjs"),
        Path("frontend/src/styles/global.css"),
        Path("fixtures/example.cmd"),
        Path("deploy/Caddyfile"),
        Path("lyfk"),
        Path("deploy/knowledge_base/kb-one-shot-runner-v1"),
        Path("deploy/knowledge_base/postgres/kb-postgres-init-once"),
        Path(".gitattributes"),
        Path(".editorconfig"),
        Path("frontend/.npmrc"),
        Path("uv.lock"),
        Path("docs/review/evidence.csv"),
        Path("scripts/module.psm1"),
        Path("deploy/knowledge_base/postgres/init_roles.sql"),
    )

    assert all(is_governed_text_file(path) for path in governed_paths)
    assert is_governed_text_file(Path("frontend/package-lock.json")) is True
    assert is_governed_text_file(Path("deploy/edge_security/example.service")) is True
    assert is_governed_text_file(Path("contracts/archive.bin")) is False


def test_governed_text_classification_has_one_shared_header_and_ownership_truth() -> None:
    """手写、机器、派生与冻结文本必须从同一分类入口获得唯一职责。"""

    browser_source = classify_governed_text_file(Path("frontend/src/app/App.tsx"))
    python_source = classify_governed_text_file(Path("src/app/main.py"))
    markdown = classify_governed_text_file(Path("README.md"))
    operator_entry = classify_governed_text_file(Path("lyfk"))
    sql_source = classify_governed_text_file(Path("deploy/knowledge_base/postgres/init_roles.sql"))
    dockerfile_variant = classify_governed_text_file(Path("deploy/knowledge_base/Dockerfile.docling-worker"))
    machine = classify_governed_text_file(Path("release/current.json"))
    derived = classify_governed_text_file(BUSINESS_WORKBENCH_SCHEMA_TYPES_PATH)
    python_version = classify_governed_text_file(PYTHON_VERSION_PATH)
    partial_project = classify_governed_text_file(PYPROJECT_PATH)
    frozen = classify_governed_text_file(Path("docs/contracts/example.yaml"))
    archived = classify_governed_text_file(Path("docs/reviews/README.md"))

    assert browser_source is not None
    assert (browser_source.category, browser_source.header_style) == ("header", "c")
    assert python_source is not None
    assert (python_source.category, python_source.header_style) == ("header", "python")
    assert markdown is not None
    assert (markdown.category, markdown.header_style) == ("header", "markdown")
    assert operator_entry is not None
    assert (operator_entry.category, operator_entry.header_style) == ("header", "hash")
    assert sql_source is not None
    assert (sql_source.category, sql_source.header_style) == ("header", "sql")
    assert dockerfile_variant is not None
    assert (dockerfile_variant.category, dockerfile_variant.header_style) == ("header", "hash")
    assert machine is not None
    assert (machine.category, machine.header_style) == ("machine", None)
    assert derived is not None
    assert (derived.category, derived.header_style) == ("derived", None)
    assert python_version is not None
    assert (python_version.category, python_version.header_style) == (
        "derived",
        None,
    )
    assert partial_project is not None
    assert (partial_project.category, partial_project.header_style) == (
        "header",
        "hash",
    )
    assert frozen is not None
    assert (frozen.category, frozen.header_style) == ("header", "hash")
    assert archived is not None
    assert (archived.category, archived.header_style) == ("header", "markdown")
    assert classify_governed_text_file(Path("assets/logo.png")) is None
    assert is_fully_generated_artifact_path(Path("contracts/../app/injected.json")) is False


def test_git_candidate_files_reads_tracked_and_unignored_files(tmp_path: Path) -> None:
    """候选发现必须包含未忽略新文件并排除已删除、审计和生成产物。

    参数:
        tmp_path（Path）表示本轮临时 Git 仓库根。
    """

    (tmp_path / ".gitignore").write_text(
        ".tool_artifacts/\npython-coverage*.json\n",
        encoding="utf-8",
    )
    (tmp_path / "frontend" / "src" / "app").mkdir(parents=True)
    tool_artifacts_root = tmp_path / ".tool_artifacts"
    tool_artifacts_root.mkdir()
    (tmp_path / "frontend" / "src" / "app" / "App.tsx").write_text(
        "export const ok = true;\n",
        encoding="utf-8",
    )
    removed_tracked = tmp_path / "removed" / "tracked.py"
    removed_tracked.parent.mkdir()
    removed_tracked.write_text("VALUE = 1\n", encoding="utf-8")
    (tool_artifacts_root / "secret.ts").write_text(
        "export const secret = true;\n",
        encoding="utf-8",
    )
    (tool_artifacts_root / "draft.md").write_text(
        "# 临时草稿\n",
        encoding="utf-8",
    )
    (tmp_path / "python-coverage-final.json").write_text("{}\n", encoding="utf-8")
    environment = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=environment, check=True)
    subprocess.run(["git", "config", "core.excludesFile", os.devnull], cwd=tmp_path, env=environment, check=True)
    subprocess.run(["git", "add", ".gitignore", "removed/tracked.py"], cwd=tmp_path, env=environment, check=True)
    removed_tracked.unlink()
    removed_tracked.parent.rmdir()
    removed_tracked.parent.write_text("archived\n", encoding="utf-8")

    candidates = {path.as_posix() for path in git_candidate_files(tmp_path)}
    assert {".gitignore", "frontend/src/app/App.tsx"}.issubset(candidates)
    assert "removed/tracked.py" not in candidates
    assert "removed" in candidates
    assert ".tool_artifacts/secret.ts" not in candidates
    assert ".tool_artifacts/draft.md" not in candidates
    assert "python-coverage-final.json" not in candidates


def test_candidate_batch_reports_unreadable_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """登记候选时直接报告读取权限错误，保留文件缺失的独立语义。"""

    relative_path = Path("draft.md")
    target = tmp_path / relative_path
    target.touch()
    original_lstat = os.lstat

    def read_status(path: str | os.PathLike[str], *, dir_fd: int | None = None) -> os.stat_result:
        if path == target:
            raise PermissionError("metadata unavailable")
        return original_lstat(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "lstat", read_status)
    with pytest.raises(PermissionError, match="metadata unavailable"):
        validated_candidate_batch(tmp_path, (relative_path,))


@pytest.mark.parametrize("redirect", ["environment", "worktree"])
def test_candidate_discovery_keeps_requested_worktree_for_sensitive_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, redirect: str,
) -> None:
    """外来 Git 环境和工作树配置不能使真实凭据扫描漏掉当前仓库的未跟踪文件。"""
    from scripts.governance.check_sensitive_content import scan_repository

    for name in tuple(os.environ):
        if name.upper().startswith("GIT_"):
            monkeypatch.delenv(name)
    environment = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}

    def git(root: Path, *arguments: str) -> None:
        subprocess.run(("git", "-C", str(root), *arguments), env=environment, check=True, capture_output=True)

    requested, other = (tmp_path / name for name in ("requested", "other"))
    for root in (requested, other):
        root.mkdir()
        git(root, "init", "--quiet")
        git(root, "config", "core.excludesFile", os.devnull)
        (root / "common.py").write_text('"""共同输入。"""\n', encoding="utf-8")
        git(root, "add", "common.py")
    (requested / "new_key.py").write_text("# -----BEGIN " + "PRIVATE KEY-----\n", encoding="utf-8")
    if redirect == "environment":
        monkeypatch.setenv("GIT_DIR", str(other / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(other))
    else:
        git(requested, "config", "core.worktree", str(other))

    findings = scan_repository(requested)
    assert [(finding.category, finding.path) for finding in findings] == [("private_key", "new_key.py")]


def test_shared_candidate_reader_rejects_symlink_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """任何治理调用方看到符号链接元数据时都必须在共享读取边界失败关闭。"""

    link = tmp_path / "linked.ts"
    link.write_text("// 模拟链接候选。\n", encoding="utf-8")
    original_lstat = os.lstat

    def report_injected_link(path: str | os.PathLike[str], *, dir_fd: int | None = None) -> os.stat_result:
        """只在共享读取器的元数据边界把本候选模拟为符号链接。

        参数:
            path（str | os.PathLike[str]）表示本次 lstat 查询的路径。
            dir_fd（int | None）表示原调用方传入的目录句柄；为空时沿原路径解析。

        返回:
            os.stat_result: 本候选只替换文件类型位，其他路径保持实际元数据。
        """

        metadata = original_lstat(path, dir_fd=dir_fd)
        if os.fspath(path) == str(link):
            return os.stat_result((stat.S_IFLNK | stat.S_IMODE(metadata.st_mode), *metadata[1:]))
        return metadata

    monkeypatch.setattr(os, "lstat", report_injected_link)

    with pytest.raises(ValueError, match="候选路径包含链接"):
        validated_candidate_batch(tmp_path, (Path("linked.ts"),))


def test_shared_candidate_reader_rejects_resolved_path_escape(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """普通候选解析到仓库外时必须失败，不能只检查词法相对路径。"""

    candidate = tmp_path / "escaped.ts"
    candidate.write_text("// 模拟解析越界。\n", encoding="utf-8")
    outside = tmp_path.parent / "outside.ts"
    original_resolve = Path.resolve

    def resolve_injected_escape(path: Path, strict: bool = False) -> Path:
        """只替换候选最终解析结果，仓库根继续使用真实解析。"""

        if path == candidate:
            return outside
        return original_resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve_injected_escape)

    with pytest.raises(ValueError, match="候选解析后逃逸仓库根"):
        validated_candidate_batch(tmp_path, (Path("escaped.ts"),))


def test_shared_candidate_reader_rejects_hardlink_and_case_collision(
    tmp_path: Path,
) -> None:
    """候选闭集不得把同一跨平台路径或外部硬链接当作独立普通文件。"""

    original = tmp_path / "Case.py"
    original.write_text('"""候选。"""\n', encoding="utf-8")
    alias = tmp_path / "alias.py"
    os.link(original, alias)

    with pytest.raises(ValueError, match="多个硬链接"):
        validated_candidate_batch(tmp_path, (Path("Case.py"),))

    alias.unlink()
    lowercase = tmp_path / "case.py"
    if not lowercase.exists():
        lowercase.write_text('"""另一个候选。"""\n', encoding="utf-8")
    with pytest.raises(ValueError, match="大小写冲突"):
        validated_candidate_batch(
            tmp_path,
            (Path("Case.py"), Path("case.py")),
        )


def test_candidate_reader_rejects_directory_prefix_case_collision() -> None:
    """不同文件只要目录前缀大小写冲突，也不能形成跨平台候选闭集。"""

    owners: dict[str, str] = {}
    _record_portable_path_prefixes(Path("Feature/first.py"), owners)

    with pytest.raises(ValueError, match="目录或文件路径存在跨平台大小写冲突"):
        _record_portable_path_prefixes(Path("feature/second.py"), owners)


def test_candidate_batch_resolves_root_once_and_reads_multiple_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """同一批次只解析一次仓库根，连续读取仍逐文件复核安全边界。"""

    first = tmp_path / "first.py"
    second = tmp_path / "second.py"
    first.write_bytes('"""第一个候选。"""\r\n'.encode())
    second.write_text('"""第二个候选。"""\n', encoding="utf-8")
    original_resolve = Path.resolve
    root_resolve_calls = 0
    candidate_resolve_calls = 0

    def count_root_resolve(path: Path, strict: bool = False) -> Path:
        """统计仓库根和候选的严格解析次数。"""

        nonlocal candidate_resolve_calls, root_resolve_calls
        if path == tmp_path:
            root_resolve_calls += 1
        elif path in {first, second}:
            candidate_resolve_calls += 1
        return original_resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", count_root_resolve)

    batch = validated_candidate_batch(
        tmp_path,
        (Path("first.py"), Path("second.py")),
    )

    assert batch.read_text(Path("first.py")) == '"""第一个候选。"""\n'
    assert batch.read_text(Path("second.py")) == '"""第二个候选。"""\n'
    assert root_resolve_calls == 1
    assert candidate_resolve_calls == 2
    with pytest.raises(ValueError, match="未纳入已验证候选闭集"):
        batch.read_text(Path("unlisted.py"))


def test_candidate_batch_reopens_each_candidate_read(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """每次读取均重新打开并核对当前文件。"""

    relative_path = Path("candidate.py")
    target = tmp_path / relative_path
    target.write_bytes(b"stable-content\n")
    batch = validated_candidate_batch(tmp_path, (relative_path,))
    original_open = open_stable_regular_file_descriptor
    opened: list[Path] = []

    def recording_open(path: Path) -> int:
        """记录正式稳定读取描述符的打开次数。"""

        opened.append(path)
        return original_open(path)

    monkeypatch.setitem(vars(repository_files), "_open_stable_regular_file_descriptor", recording_open)

    assert batch.read_bytes(relative_path) == b"stable-content\n"
    assert batch.read_bytes(relative_path) == b"stable-content\n"
    assert opened == [target, target]


def test_candidate_batch_final_recheck_accepts_unchanged_full_batch(
    tmp_path: Path,
) -> None:
    """派生计算结束时可一次复核全部候选仍保持初始快照。"""

    first_path = Path("first.py")
    second_path = Path("second.py")
    first_bytes = '"""第一个候选。"""\n'.encode()
    (tmp_path / first_path).write_bytes(first_bytes)
    (tmp_path / second_path).write_bytes('"""第二个候选。"""\n'.encode())
    batch = validated_candidate_batch(tmp_path, (first_path, second_path))

    assert batch.read_bytes(first_path) == first_bytes
    batch.require_unchanged()


def test_repository_input_snapshot_retains_exact_bytes_for_later_review(
    tmp_path: Path,
) -> None:
    """生成器应复用同一份快照字节，并能在派生完成后发现输入改写。"""

    relative_path = Path("input.txt")
    target = tmp_path / relative_path
    target.write_bytes(b"original\r\n")
    snapshot = snapshot_repository_inputs(tmp_path, (relative_path,))

    assert snapshot.read_bytes(relative_path) == b"original\r\n"
    assert snapshot.read_text(relative_path) == "original\n"
    snapshot.require_unchanged()

    target.write_bytes(b"modified\r\n")
    with pytest.raises(ValueError, match="变化"):
        snapshot.require_unchanged()


@pytest.mark.parametrize("mutation", ("rewrite", "delete"))
def test_candidate_batch_final_recheck_rejects_drift_in_unread_candidate(
    mutation: str,
    tmp_path: Path,
) -> None:
    """即使调用方未读取某个候选，全批次收口也必须发现其原地改写或删除。"""

    first_path = Path("first.py")
    second_path = Path("second.py")
    (tmp_path / first_path).write_bytes(b"first-original\n")
    second = tmp_path / second_path
    second.write_bytes(b"second-original\n")
    initial = second.stat()
    batch = validated_candidate_batch(tmp_path, (first_path, second_path))
    assert batch.read_bytes(first_path) == b"first-original\n"

    if mutation == "delete":
        second.unlink()
    else:
        second.write_bytes(b"second-modified\n")
        os.utime(
            second,
            ns=(initial.st_atime_ns, initial.st_mtime_ns + 1_000_000_000),
        )

    with pytest.raises(ValueError, match=r"存在状态变化: second\.py"):
        batch.require_unchanged()


def test_candidate_batch_rejects_repository_root_replacement(
    tmp_path: Path,
) -> None:
    """批次建立后仓库根被替换时必须在读取候选前失败关闭。"""

    repository_root = tmp_path / "repository"
    repository_root.mkdir()
    (repository_root / "candidate.py").write_text(
        '"""原候选。"""\n',
        encoding="utf-8",
    )
    batch = validated_candidate_batch(
        repository_root,
        (Path("candidate.py"),),
    )
    moved_root = tmp_path / "moved-repository"
    repository_root.rename(moved_root)
    repository_root.mkdir()
    (repository_root / "candidate.py").write_text(
        '"""替代候选。"""\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="仓库根在批次读取期间发生变化"):
        batch.read_text(Path("candidate.py"))


def test_candidate_batch_rejects_missing_or_non_directory_repository_root(
    tmp_path: Path,
) -> None:
    """候选批次只能以当前存在且没有重定向的真实目录为根。"""

    missing_root = tmp_path / "missing-repository"
    with pytest.raises(ValueError, match="仓库根必须是无链接真实目录"):
        validated_candidate_batch(missing_root, ())

    file_root = tmp_path / "repository.txt"
    file_root.write_text("not-a-directory\n", encoding="utf-8")
    with pytest.raises(ValueError, match="仓库根必须是无链接真实目录"):
        validated_candidate_batch(file_root, ())


@pytest.mark.parametrize(
    "unsafe_path",
    (
        "evil\nfake.py",
        "evil\u200bfake.py",
        "evil\u2028fake.py",
        "evil\u2029fake.py",
        "evil\u202efake.py",
    ),
)
def test_candidate_batch_rejects_control_or_format_characters_before_diagnostics(
    tmp_path: Path,
    unsafe_path: str,
) -> None:
    """换行、零宽和双向格式字符必须在共享候选入口失败，诊断不得回显原路径。"""

    with pytest.raises(ValueError) as error:
        validated_candidate_batch(tmp_path, (Path(unsafe_path),))

    assert str(error.value) == "Git 候选路径不安全"
    assert unsafe_path not in str(error.value)


def test_candidate_batch_rejects_disappeared_repository_root_before_read(
    tmp_path: Path,
) -> None:
    """批次建立后仓库根消失时必须在打开候选前失败关闭。"""

    repository_root = tmp_path / "repository"
    repository_root.mkdir()
    (repository_root / "candidate.py").write_text(
        '"""候选。"""\n',
        encoding="utf-8",
    )
    batch = validated_candidate_batch(
        repository_root,
        (Path("candidate.py"),),
    )
    repository_root.rename(tmp_path / "moved-repository")

    with pytest.raises(ValueError, match="仓库根在批次读取期间发生变化"):
        batch.read_text(Path("candidate.py"))


def test_shared_candidate_reader_rejects_replacement_between_validation_and_open(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """候选在路径验证后被替换时不得读取替代文件内容。"""

    target = tmp_path / "candidate.py"
    replacement = tmp_path / "replacement.py"
    target.write_text('"""原候选。"""\n', encoding="utf-8")
    replacement.write_text('"""替代候选。"""\n', encoding="utf-8")
    batch = validated_candidate_batch(tmp_path, (Path("candidate.py"),))
    original_open = open_stable_regular_file_descriptor
    replaced = False

    def replace_before_open(path: Path) -> int:
        """首次打开候选前，用另一个普通文件原子替换目录项。"""

        nonlocal replaced
        if path == target and not replaced:
            os.replace(replacement, target)
            replaced = True
        return original_open(path)

    monkeypatch.setattr(
        repository_files,
        "_open_stable_regular_file_descriptor",
        replace_before_open,
    )

    with pytest.raises(ValueError, match="读取期间内容或身份变化"):
        batch.read_text(Path("candidate.py"))


def test_candidate_batch_rejects_replacement_before_read(
    tmp_path: Path,
) -> None:
    """候选在批次建立后、读取前被普通文件替换时必须失败关闭。"""

    target = tmp_path / "candidate.py"
    replacement = tmp_path / "replacement.py"
    target.write_text('"""原候选。"""\n', encoding="utf-8")
    replacement.write_text('"""替代候选。"""\n', encoding="utf-8")
    batch = validated_candidate_batch(tmp_path, (Path("candidate.py"),))
    os.replace(replacement, target)

    with pytest.raises(ValueError, match="批次建立后内容或身份变化"):
        batch.read_text(Path("candidate.py"))


def test_candidate_batch_rejects_same_inode_content_change_before_read(
    tmp_path: Path,
) -> None:
    """批次建立后原地改写候选时不得把新内容冒充初始稳定快照。"""

    relative_path = Path("candidate.py")
    target = tmp_path / relative_path
    target.write_bytes(b"original-content\n")
    initial = target.stat()
    batch = validated_candidate_batch(tmp_path, (relative_path,))

    target.write_bytes(b"modified-content\n")
    os.utime(
        target,
        ns=(initial.st_atime_ns, initial.st_mtime_ns + 1_000_000_000),
    )
    changed = target.stat()

    assert (changed.st_dev, changed.st_ino) == (initial.st_dev, initial.st_ino)
    assert changed.st_size == initial.st_size
    with pytest.raises(ValueError, match="批次建立后内容或身份变化"):
        batch.read_bytes(relative_path)


def test_candidate_batch_rejects_same_inode_change_after_first_read_chunk(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """首块读取后原地覆写候选时不得返回前后版本拼接的混合字节。"""

    relative_path = Path("candidate.bin")
    target = tmp_path / relative_path
    payload_size = 2 * 1024 * 1024
    target.write_bytes(b"A" * payload_size)
    initial = target.stat()
    batch = validated_candidate_batch(tmp_path, (relative_path,))

    if os.name == "nt":
        # 故障注入需要绕过正式 Windows 句柄的写入排他，模拟 POSIX 可达的同 inode 读写交错；
        # 正式 Windows 路径仍由 stable_file_input 的独立测试锁定不共享写入。
        monkeypatch.setattr(
            repository_files,
            "_open_stable_regular_file_descriptor",
            lambda path: os.open(
                path,
                os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0),
            ),
        )
    original_read = os.read
    changed_after_first_chunk = False

    def replace_content_after_first_chunk(descriptor: int, size: int) -> bytes:
        """返回首块旧字节后，在同一 inode 上写入等长的新版本。"""

        nonlocal changed_after_first_chunk
        chunk = original_read(descriptor, size)
        if chunk and not changed_after_first_chunk:
            target.write_bytes(b"B" * payload_size)
            os.utime(
                target,
                ns=(initial.st_atime_ns, initial.st_mtime_ns + 1_000_000_000),
            )
            changed = target.stat()
            assert (changed.st_dev, changed.st_ino) == (initial.st_dev, initial.st_ino)
            assert changed.st_size == initial.st_size
            changed_after_first_chunk = True
        return chunk

    monkeypatch.setattr(os, "read", replace_content_after_first_chunk)

    with pytest.raises(ValueError, match="读取期间内容或身份变化"):
        batch.read_bytes(relative_path)
    assert changed_after_first_chunk is True
