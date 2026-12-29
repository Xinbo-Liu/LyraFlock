"""README 职责导航 v2 的物理分区、渲染、同步与 CLI 契约测试。"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from unittest.mock import create_autospec

import pytest

from scripts.common.generated_regions import synchronize_markdown_generated_region
from scripts.common.readme_lifecycle import ReadmeLifecycle
from scripts.common.release_identity import parse_release_identity_payload
from scripts.common.repository_files import validated_candidate_batch
from scripts.common.repository_outputs import write_repository_text_files
from scripts.docs import sync_repository_responsibilities
from scripts.docs.repository_responsibility_contract import (
    RESPONSIBILITY_REGION_BEGIN_MARKER,
    RESPONSIBILITY_REGION_BODY_SIGNATURE,
    RESPONSIBILITY_REGION_END_MARKER,
    RESPONSIBILITY_REGION_NOTICE,
    RESPONSIBILITY_REGION_SPEC,
)
from scripts.docs.repository_responsibility_sources import (
    FileResponsibility,
    RepositoryResponsibilityProvider,
)
from scripts.docs.sync_repository_responsibilities import (
    RepositoryResponsibilitySnapshot,
    _drifted_readmes,
    _escape_markdown_text,
    _require_same_candidate_paths,
    _write_and_verify,
    build_repository_responsibility_snapshot,
    build_synchronized_readmes,
    render_readme_responsibility_body,
)


class _SyntheticResponsibilityProvider(RepositoryResponsibilityProvider):
    """为物理导航测试提供已安全的职责摘要，不复制生产 provider 分支。"""

    def __init__(self, summaries: Mapping[Path, str] | None = None) -> None:
        """保存按路径覆盖的测试摘要。"""

        self._summaries = {} if summaries is None else dict(summaries)
        self.validated_paths: tuple[Path, ...] = ()

    def validate_registry(self, active_paths: Collection[Path]) -> None:
        """记录上层选出的活动闭包，便于断言 terminal 叶文件未被解析。"""

        self.validated_paths = tuple(sorted(active_paths, key=lambda path: path.as_posix()))

    def describe(self, path: Path, payload: bytes, *, readme_region: object = None) -> FileResponsibility:
        """返回只由测试输入决定的单行职责。"""

        return FileResponsibility(
            provider="source-header",
            summary=self._summaries.get(path, f"验证 {path.name} 在当前物理导航闭包中的唯一职责投影。"),
        )


def _write_tree(root: Path, files: Mapping[str, str | bytes]) -> tuple[Path, ...]:
    """写入小型 candidate 树并返回规范仓库相对路径。"""

    candidates: list[Path] = []
    for raw_path, payload in files.items():
        relative = Path(raw_path)
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(payload, bytes):
            target.write_bytes(payload)
        else:
            target.write_text(payload, encoding="utf-8", newline="")
        candidates.append(relative)
    return tuple(candidates)


def _snapshot(
    root: Path,
    candidates: Collection[Path],
    *,
    provider: _SyntheticResponsibilityProvider | None = None,
) -> RepositoryResponsibilitySnapshot:
    """从测试候选文件构建仓库职责快照。"""

    return build_repository_responsibility_snapshot(
        root,
        candidate_files=candidates,

        provider=provider or _SyntheticResponsibilityProvider(),
    )


def test_root_readme_owns_itself_and_renders_an_empty_navigation_domain(tmp_path: Path) -> None:
    """仅有根 README 时保留文件归属与完整人工正文。"""

    candidates = _write_tree(
        tmp_path,
        {"README.md": "# 仓库入口\n\n提供小型仓库的人工导航真源。\n"},
    )

    snapshot, expected = build_synchronized_readmes(
        tmp_path, candidate_files=candidates,
        provider=_SyntheticResponsibilityProvider(),
    )

    assert snapshot.boundary_readmes == (Path("README.md"),)
    assert snapshot.file_boundaries == {Path("README.md"): Path("README.md")}
    assert snapshot.files_by_boundary[Path("README.md")] == (Path("README.md"),)
    assert sum(map(len, snapshot.files_by_boundary.values())) == len(snapshot.candidate_files) == 1
    assert expected[Path("README.md")] == (tmp_path / "README.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("lifecycle", ("archive", "frozen"))
def test_root_readme_cannot_disable_the_complete_active_projection(
    tmp_path: Path,
    lifecycle: str,
) -> None:
    """根 README 不得借只读声明让全仓 ``active_targets`` 变空并绕过完整投影。"""

    candidates = _write_tree(
        tmp_path,
        {
            "README.md": (f"<!-- document-lifecycle: {lifecycle} -->\n" "# 仓库入口\n\n提供当前仓库的人工导航真源。\n"),
            "module.py": '"""承载当前仓库的活动行为。"""\n',
        },
    )

    with pytest.raises(ValueError, match="仓库根 README.md 必须保持活动"):
        _snapshot(tmp_path, candidates)


def test_nested_and_sibling_readmes_form_a_unique_conservative_partition(tmp_path: Path) -> None:
    """每个 candidate 只能归入路径上最深 README，所有闭包计数必须守恒。"""

    candidates = _write_tree(
        tmp_path,
        {
            "README.md": "# 根导航\n\n连接顶层物理边界。\n",
            "unlisted/deep/root.py": '"""承载根边界行为。"""\n',
            "alpha/README.md": "# Alpha\n\n管理 Alpha 子系统入口。\n",
            "alpha/leaf.py": '"""承载 Alpha 叶行为。"""\n',
            "alpha/deep/worker.py": '"""承载 Alpha 深层行为。"""\n',
            "beta/README.md": "# Beta\n\n管理 Beta 子系统入口。\n",
            "beta/leaf.py": '"""承载 Beta 叶行为。"""\n',
        },
    )

    snapshot = _snapshot(tmp_path, candidates[::-1])

    assert set(snapshot.file_boundaries) == set(candidates)
    assert sum(map(len, snapshot.files_by_boundary.values())) == len(candidates)
    assert all(sum(path in files for files in snapshot.files_by_boundary.values()) == 1 for path in candidates)
    assert snapshot.files_by_boundary[Path("README.md")] == (
        Path("README.md"),
        Path("unlisted/deep/root.py"),
    )
    assert set(snapshot.files_by_boundary[Path("alpha/README.md")]) == {
        Path("alpha/README.md"),
        Path("alpha/leaf.py"),
        Path("alpha/deep/worker.py"),
    }
    assert snapshot.boundary_children[Path("README.md")] == (
        Path("alpha/README.md"),
        Path("beta/README.md"),
    )
    root_rendered = render_readme_responsibility_body(Path("README.md"), snapshot)
    assert "alpha/leaf.py" not in root_rendered
    assert "beta/leaf.py" not in root_rendered
    assert "[alpha/](alpha/README.md)** — Alpha" in root_rendered
    assert "[beta/](beta/README.md)** — Beta" in root_rendered
    assert "管理 Alpha 子系统入口" not in root_rendered


def test_knowledge_base_navigation_exposes_only_the_fixed_contract(tmp_path: Path) -> None:
    """知识库外层导航必须暴露固定合同且不散布物理版本路径。"""

    candidates = _write_tree(
        tmp_path,
        {
            "README.md": "# 仓库入口\n\n提供仓库物理导航。\n",
            "docs/README.md": "# 文档入口\n\n提供文档物理导航。\n",
            "docs/knowledge_base/README.md": "# 知识库文档\n\n只保留固定合同入口。\n",
            "docs/knowledge_base/contract/README.md": (
                "<!-- document-lifecycle: frozen -->\n" "# 知识库实施前基线\n\n保存冻结合同包。\n"
            ),
        },
    )

    snapshot = _snapshot(tmp_path, candidates)
    rendered = render_readme_responsibility_body(Path("docs/knowledge_base/README.md"), snapshot)

    assert "[contract/](contract/README.md)" in rendered
    assert "v9.8.7" not in rendered
    assert "（冻结，只读）" in rendered


@pytest.mark.parametrize(
    ("lifecycle", "expected_lifecycle"),
    (
        ("archive", ReadmeLifecycle.ARCHIVE),
        ("frozen", ReadmeLifecycle.FROZEN),
    ),
)
def test_active_and_terminal_boundaries_stop_expansion_and_inherit_lifecycle(
    tmp_path: Path,
    lifecycle: str,
    expected_lifecycle: ReadmeLifecycle,
) -> None:
    """只读生命周期应向子树继承，活动父级只渲染直接 terminal 边界。"""

    provider = _SyntheticResponsibilityProvider()
    candidates = _write_tree(
        tmp_path,
        {
            "README.md": "# 根导航\n\n连接活动和只读物理边界。\n",
            "active/README.md": "# 活动域\n\n展开当前活动文件。\n",
            "active/leaf.py": '"""承载活动域叶行为。"""\n',
            "history/README.md": (f"<!-- document-lifecycle: {lifecycle} -->\n" "# 归档域\n\n保存只读历史边界。\n"),
            "history/blob.bin": b"\xff\x00\x81",
            "history/nested/README.md": "# 归档子域\n\n保存子域历史入口。\n",
            "history/nested/leaf.dat": b"\x00\xfe",
        },
    )

    snapshot = _snapshot(tmp_path, candidates, provider=provider)

    assert set(snapshot.active_targets) == {Path("README.md"), Path("active/README.md")}
    assert snapshot.boundaries[Path("history/README.md")].lifecycle is expected_lifecycle
    assert snapshot.boundaries[Path("history/nested/README.md")].lifecycle is expected_lifecycle
    assert Path("history/blob.bin") not in provider.validated_paths
    assert Path("history/nested/leaf.dat") not in provider.validated_paths
    root_rendered = render_readme_responsibility_body(Path("README.md"), snapshot)
    assert "[active/](active/README.md)" in root_rendered
    assert "[history/](history/README.md)" in root_rendered
    assert "，只读）" in root_rendered
    assert "归档子域" not in root_rendered
    assert "leaf.dat" not in root_rendered


def test_terminal_boundary_uses_safe_fallback_without_rewriting_unsafe_history(
    tmp_path: Path,
) -> None:
    """只读 README 的不可见标题使用安全标签，原始正文保持不变。"""

    terminal_source = "<!-- document-lifecycle: archive -->\n# 归档\u202e标题\n\n保存历史边界。\n"
    candidates = _write_tree(
        tmp_path,
        {
            "README.md": "# 根导航\n\n连接只读安全回退测试域。\n",
            "history/README.md": terminal_source,
            "history/blob.bin": b"\xff\x00",
        },
    )

    snapshot = _snapshot(tmp_path, candidates)
    rendered = render_readme_responsibility_body(Path("README.md"), snapshot)

    assert snapshot.candidate_payloads[Path("history/README.md")] == terminal_source.encode()
    assert "— 只读文档（归档，只读）" in rendered
    assert "\u202e" not in rendered


def test_active_boundary_rejects_unsafe_invisible_title(tmp_path: Path) -> None:
    """活动 README 仍必须修正不可安全显示的职责真源，不得使用只读回退。"""

    candidates = _write_tree(
        tmp_path,
        {
            "README.md": "# 根导航\n\n连接活动标题安全测试域。\n",
            "active/README.md": "# 活动\u202e标题\n\n描述当前活动边界。\n",
        },
    )

    with pytest.raises(ValueError, match="控制或不可见 Unicode"):
        _snapshot(tmp_path, candidates)


def test_readonly_parent_rejects_an_explicit_conflicting_child_lifecycle(tmp_path: Path) -> None:
    """只读父链不能被内层 README 显式切换为另一只读生命周期。"""

    candidates = _write_tree(
        tmp_path,
        {
            "README.md": "# 根导航\n\n连接只读物理边界。\n",
            "history/README.md": ("<!-- document-lifecycle: archive -->\n" "# 归档域\n\n保存归档边界。\n"),
            "history/nested/README.md": ("<!-- document-lifecycle: frozen -->\n" "# 冻结子域\n\n保存冻结边界。\n"),
        },
    )

    with pytest.raises(ValueError, match="只读 README 子树不得"):
        _snapshot(tmp_path, candidates)


def test_active_to_archive_cleanup_removes_only_the_valid_generated_region(tmp_path: Path) -> None:
    """活动 README 转归档时只清理合法生成区，人工正文和尾部字节保持。"""

    manual = "# 历史边界\n\n保存转为归档后的人工职责。\n"
    generated = synchronize_markdown_generated_region(
        Path("history/README.md"),
        manual,
        spec=RESPONSIBILITY_REGION_SPEC,
        generated_body=(f"{RESPONSIBILITY_REGION_NOTICE}\n\n" "> 旧版活动导航。\n\n<details>\n\n- old\n\n</details>"),
    )
    terminal_source = "<!-- document-lifecycle: archive -->\n" + generated + "人工尾注保留。\n"
    candidates = _write_tree(
        tmp_path,
        {
            "README.md": "# 根导航\n\n连接历史物理边界。\n",
            "history/README.md": terminal_source,
        },
    )

    snapshot, expected = build_synchronized_readmes(
        tmp_path,
        candidate_files=candidates,

        provider=_SyntheticResponsibilityProvider(),
    )

    target = Path("history/README.md")
    assert snapshot.cleanup_targets == (target,)
    assert RESPONSIBILITY_REGION_BEGIN_MARKER not in expected[target]
    assert RESPONSIBILITY_REGION_BODY_SIGNATURE not in expected[target]
    assert RESPONSIBILITY_REGION_END_MARKER not in expected[target]
    assert "# 历史边界" in expected[target]
    assert "人工尾注保留。\n" in expected[target]


@pytest.mark.parametrize(
    ("expected", "current"),
    (
        ((Path("README.md"),), (Path("README.md"), Path("added.py"))),
        ((Path("README.md"), Path("deleted.py")), (Path("README.md"),)),
        ((Path("README.md"), Path("old.py")), (Path("README.md"), Path("new.py"))),
    ),
    ids=("add", "delete", "move"),
)
def test_candidate_add_delete_and_move_are_rejected_before_write(
    expected: tuple[Path, ...],
    current: tuple[Path, ...],
) -> None:
    """生成计算后的 candidate 新增、删除或移动都必须整批失败。"""

    with pytest.raises(ValueError, match="候选文件在处理期间发生变化"):
        _require_same_candidate_paths(expected, current)


def test_rendering_escapes_special_paths_summaries_and_emits_relative_posix_links(tmp_path: Path) -> None:
    """空格和 URL 保留字符必须编码，反引号、HTML 和控制结构必须转义。"""

    special = Path("area/角 色#%(一)`tick`.py")
    candidates = _write_tree(
        tmp_path,
        {
            "README.md": "# 根导航\n\n连接特殊路径测试域。\n",
            "area/README.md": "# 特殊路径\n\n验证编码和安全渲染。\n",
            special.as_posix(): '"""验证特殊路径渲染。"""\n',
        },
    )
    provider = _SyntheticResponsibilityProvider({special: "展示 <unsafe> & 受控 `inline` 职责，不允许改写树结构。"})

    rendered = render_readme_responsibility_body(
        Path("area/README.md"),
        _snapshot(tmp_path, candidates, provider=provider),
    )

    assert "%E8%A7%92%20%E8%89%B2%23%25%28%E4%B8%80%29%60tick%60.py" in rendered
    assert "`tick`" not in rendered
    assert r"\`tick\`" in rendered
    assert "&lt;unsafe&gt; &amp; 受控 `inline` 职责" in rendered
    assert "<unsafe>" not in rendered


@pytest.mark.parametrize(
    "unsafe",
    [
        "隐藏\x07字符",
        "双向\u202e覆盖",
        "零宽\u200b字符",
        "行分隔\u2028伪换行",
        "段分隔\u2029伪换行",
    ],
)
def test_markdown_labels_reject_control_and_invisible_unicode(unsafe: str) -> None:
    """ASCII 控制符、双向覆盖和零宽字符不得进入职责导航的可视标签。"""

    with pytest.raises(ValueError, match="控制或不可见 Unicode"):
        _escape_markdown_text(unsafe)


def test_synchronized_projection_is_idempotent_and_second_build_has_no_drift(tmp_path: Path) -> None:
    """同一职责真源连续同步必须字节幂等，第二次不产生写入集。"""

    candidates = _write_tree(
        tmp_path,
        {
            "README.md": "# 根导航\n\n连接幂等同步测试域。\n",
            "module.py": '"""承载幂等同步测试行为。"""\n',
        },
    )
    provider = _SyntheticResponsibilityProvider()
    _first_snapshot, first_expected = build_synchronized_readmes(
        tmp_path,
        candidate_files=candidates,

        provider=provider,
    )
    for path, source in first_expected.items():
        (tmp_path / path).write_text(source, encoding="utf-8", newline="")

    second_snapshot, second_expected = build_synchronized_readmes(
        tmp_path,
        candidate_files=candidates,

        provider=_SyntheticResponsibilityProvider(),
    )
    before_second_sync = {path: (tmp_path / path).read_bytes() for path in second_expected}
    for path, source in second_expected.items():
        (tmp_path / path).write_text(source, encoding="utf-8", newline="")

    assert _drifted_readmes(second_snapshot, second_expected) == ()
    assert {path: (tmp_path / path).read_bytes() for path in second_expected} == before_second_sync


def test_synchronized_build_rechecks_identity_after_all_readme_rendering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """快照建立后、README 渲染期间的同字节 candidate 替换必须在返回前失败关闭。"""

    candidates = _write_tree(
        tmp_path,
        {
            "README.md": "# 根导航\n\n连接渲染期身份闭合测试域。\n",
            "notes.txt": "# 职责：保存渲染期间必须保持身份稳定的候选。\n",
        },
    )
    notes = tmp_path / "notes.txt"
    original_identity = notes.stat()
    original_render = sync_repository_responsibilities.render_readme_responsibility_body

    def render_then_replace(
        readme: Path,
        snapshot: RepositoryResponsibilitySnapshot,
    ) -> str:
        rendered = original_render(readme, snapshot)
        replacement = tmp_path / "notes.replacement"
        replacement.write_bytes(notes.read_bytes())
        replacement.replace(notes)
        assert (notes.stat().st_dev, notes.stat().st_ino) != (
            original_identity.st_dev,
            original_identity.st_ino,
        )
        return rendered

    monkeypatch.setattr(
        sync_repository_responsibilities,
        "render_readme_responsibility_body",
        render_then_replace,
    )

    with pytest.raises(ValueError, match="批次建立后内容、身份或存在状态变化"):
        build_synchronized_readmes(
            tmp_path,
            candidate_files=candidates,

            provider=_SyntheticResponsibilityProvider(),
        )


def test_write_mode_with_no_drift_never_enters_the_write_transaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``--write`` 在零漂移时只报告成功，不调用空批次写事务。"""

    candidates = _write_tree(
        tmp_path,
        {"README.md": "# 根导航\n\n连接零漂移测试域。\n"},
    )
    _initial, initial_expected = build_synchronized_readmes(
        tmp_path,
        candidate_files=candidates,

        provider=_SyntheticResponsibilityProvider(),
    )
    for path, source in initial_expected.items():
        (tmp_path / path).write_text(source, encoding="utf-8", newline="")
    snapshot, expected = build_synchronized_readmes(
        tmp_path,
        candidate_files=candidates,

        provider=_SyntheticResponsibilityProvider(),
    )
    monkeypatch.setattr(
        sync_repository_responsibilities,
        "build_synchronized_readmes",
        lambda root: (snapshot, expected),
    )

    def reject_write(*args: object, **kwargs: object) -> RepositoryResponsibilitySnapshot:
        del args, kwargs
        raise AssertionError("零漂移不得进入写事务")

    monkeypatch.setattr(sync_repository_responsibilities, "_write_and_verify", reject_write)

    assert sync_repository_responsibilities.main(["--write"]) == 0
    captured = capsys.readouterr()
    assert "[通过] 仓库职责导航已同步" in captured.out
    assert captured.err == ""


def test_write_transaction_receives_ordered_path_text_pairs_and_exact_cas_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实写路径必须传入 writer 约定的二元组序列和冻结原字节。"""

    candidates = _write_tree(
        tmp_path,
        {
            "README.md": "# 根导航\n\n连接批量 CAS 写入测试域。\n",
            "alpha/README.md": "# Alpha\n\n承载第一个批量生成目标。\n",
        },
    )
    snapshot, expected = build_synchronized_readmes(
        tmp_path,
        candidate_files=candidates,

        provider=_SyntheticResponsibilityProvider(),
    )
    drifted = _drifted_readmes(snapshot, expected)
    captured: dict[str, object] = {}

    class _WriterObserved(RuntimeError):
        """表示测试已在任何真实写入前捕获 writer 调用。"""

    def observe_writer(
        root: Path,
        outputs: object,
        *,
        expected_current_bytes: object,
    ) -> None:
        captured.update(
            root=root,
            outputs=outputs,
            expected_current_bytes=expected_current_bytes,
        )
        raise _WriterObserved

    monkeypatch.setattr(
        sync_repository_responsibilities,
        "git_candidate_batch",
        lambda root: snapshot._candidate_batch,
    )
    monkeypatch.setattr(
        sync_repository_responsibilities,
        "write_repository_text_files",
        observe_writer,
    )

    with pytest.raises(_WriterObserved):
        _write_and_verify(tmp_path, snapshot, expected, drifted)

    assert captured["root"] == tmp_path
    captured_outputs = captured["outputs"]
    assert isinstance(captured_outputs, tuple)
    assert captured_outputs == tuple((path, expected[path]) for path in drifted)
    assert captured["expected_current_bytes"] == {path: snapshot.candidate_payloads[path] for path in drifted}
    assert drifted == tuple(sorted(drifted, key=lambda path: (path.as_posix().casefold(), path.as_posix())))


def test_write_rechecks_original_batch_after_candidate_reenumeration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """二次枚举期间发生同路径同字节换 inode 时，writer 之前必须由原批次拒绝。"""

    candidates = _write_tree(
        tmp_path,
        {
            "README.md": "# 根导航\n\n连接双批次身份闭合测试域。\n",
            "notes.txt": "# 职责：保存不参与生成写入的稳定候选。\n",
        },
    )
    snapshot, expected = build_synchronized_readmes(
        tmp_path,
        candidate_files=candidates,

        provider=_SyntheticResponsibilityProvider(),
    )
    drifted = _drifted_readmes(snapshot, expected)
    notes = tmp_path / "notes.txt"
    original_identity = notes.stat()
    writer_called = False

    def reenumerate_with_same_bytes_new_identity(root: Path) -> object:
        """在当前批次建立前原子替换非目标候选，并返回绑定新身份的批次。"""

        replacement = tmp_path / "notes.replacement"
        replacement.write_bytes(notes.read_bytes())
        replacement.replace(notes)
        assert (notes.stat().st_dev, notes.stat().st_ino) != (
            original_identity.st_dev,
            original_identity.st_ino,
        )
        return validated_candidate_batch(root, candidates)

    def reject_writer(*_args: object, **_kwargs: object) -> None:
        nonlocal writer_called
        writer_called = True

    monkeypatch.setattr(
        sync_repository_responsibilities,
        "git_candidate_batch",
        reenumerate_with_same_bytes_new_identity,
    )
    monkeypatch.setattr(
        sync_repository_responsibilities,
        "write_repository_text_files",
        reject_writer,
    )

    with pytest.raises(ValueError, match="批次建立后内容、身份或存在状态变化"):
        _write_and_verify(tmp_path, snapshot, expected, drifted)

    assert writer_called is False


def test_write_rechecks_untouched_identity_after_writer_before_postbuild(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """writer 返回后同字节替换非目标 candidate，必须在重新生成快照前失败关闭。"""

    candidates = _write_tree(
        tmp_path,
        {
            "README.md": "# 根导航\n\n连接写后身份闭合测试域。\n",
            "notes.txt": "# 职责：保存写后不得被同字节替换的稳定候选。\n",
        },
    )
    snapshot, expected = build_synchronized_readmes(
        tmp_path,
        candidate_files=candidates,

        provider=_SyntheticResponsibilityProvider(),
    )
    drifted = _drifted_readmes(snapshot, expected)
    current_batch = validated_candidate_batch(tmp_path, candidates)
    notes = tmp_path / "notes.txt"
    original_identity = notes.stat()
    real_writer = write_repository_text_files
    postbuild_called = False

    def write_then_replace(
        root: Path,
        outputs: Sequence[tuple[Path, str]],
        *,
        expected_current_bytes: Mapping[Path, bytes | None],
    ) -> None:
        """完成真实受控写入后，以相同字节的新文件对象替换未写 candidate。"""

        real_writer(
            root,
            outputs,
            expected_current_bytes=expected_current_bytes,
        )
        replacement = tmp_path / "notes.replacement"
        replacement.write_bytes(notes.read_bytes())
        replacement.replace(notes)
        assert (notes.stat().st_dev, notes.stat().st_ino) != (
            original_identity.st_dev,
            original_identity.st_ino,
        )

    def reject_postbuild(*_args: object, **_kwargs: object) -> object:
        nonlocal postbuild_called
        postbuild_called = True
        raise AssertionError("未写 candidate 身份漂移后不得重新生成快照")

    monkeypatch.setattr(
        sync_repository_responsibilities,
        "git_candidate_batch",
        lambda root: current_batch,
    )
    monkeypatch.setattr(
        sync_repository_responsibilities,
        "write_repository_text_files",
        write_then_replace,
    )
    monkeypatch.setattr(
        sync_repository_responsibilities,
        "build_synchronized_readmes",
        reject_postbuild,
    )

    with pytest.raises(ValueError, match="批次建立后内容、身份或存在状态变化"):
        _write_and_verify(tmp_path, snapshot, expected, drifted)

    assert postbuild_called is False


def test_write_rechecks_written_identity_after_postbuild_before_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """写后快照返回时同字节替换已写 README，最终成功声明前仍必须失败关闭。"""

    candidates = _write_tree(
        tmp_path,
        {"README.md": "# 根导航\n\n连接已写目标最终身份闭合测试域。\n", "owner.py": '"""提供导航条目。"""\n'},
    )
    snapshot, expected = build_synchronized_readmes(
        tmp_path,
        candidate_files=candidates,

        provider=_SyntheticResponsibilityProvider(),
    )
    drifted = _drifted_readmes(snapshot, expected)
    current_batch = validated_candidate_batch(tmp_path, candidates)

    def build_then_replace(root: Path) -> tuple[RepositoryResponsibilitySnapshot, Mapping[Path, str]]:
        verified, verified_expected = build_synchronized_readmes(
            root,
            candidate_files=candidates,

            provider=_SyntheticResponsibilityProvider(),
        )
        target = root / drifted[0]
        observed_identity = target.stat()
        replacement = root / "README.replacement"
        replacement.write_bytes(target.read_bytes())
        replacement.replace(target)
        assert (target.stat().st_dev, target.stat().st_ino) != (
            observed_identity.st_dev,
            observed_identity.st_ino,
        )
        return verified, verified_expected

    monkeypatch.setattr(
        sync_repository_responsibilities,
        "git_candidate_batch",
        lambda root: current_batch,
    )
    monkeypatch.setattr(
        sync_repository_responsibilities,
        "build_synchronized_readmes",
        build_then_replace,
    )

    with pytest.raises(ValueError, match="批次建立后内容、身份或存在状态变化"):
        _write_and_verify(tmp_path, snapshot, expected, drifted)


def test_cli_check_write_input_and_argument_exit_codes_are_stable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI 保持成功 0、漂移或输入错误 1、argparse 错误 2，业务诊断只写 stdout。"""

    candidates = _write_tree(
        tmp_path,
        {"README.md": "# 根导航\n\n连接 CLI 退出码测试域。\n", "owner.py": '"""提供导航条目。"""\n'},
    )
    snapshot, expected = build_synchronized_readmes(
        tmp_path,
        candidate_files=candidates,

        provider=_SyntheticResponsibilityProvider(),
    )
    monkeypatch.setattr(
        sync_repository_responsibilities,
        "build_synchronized_readmes",
        lambda root: (snapshot, expected),
    )

    assert sync_repository_responsibilities.main(["--check"]) == 1
    check_output = capsys.readouterr()
    assert "[失败] 仓库职责导航不一致" in check_output.out
    assert "README.md" in check_output.out
    assert check_output.err == ""

    monkeypatch.setattr(
        sync_repository_responsibilities,
        "_write_and_verify",
        lambda root, current_snapshot, current_expected, drifted: current_snapshot,
    )
    assert sync_repository_responsibilities.main(["--write"]) == 0
    write_output = capsys.readouterr()
    assert "[通过] 仓库职责导航已同步" in write_output.out
    assert write_output.err == ""

    def reject_input(root: Path) -> tuple[RepositoryResponsibilitySnapshot, Mapping[Path, str]]:
        del root
        raise ValueError("合成输入错误")

    monkeypatch.setattr(sync_repository_responsibilities, "build_synchronized_readmes", reject_input)
    assert sync_repository_responsibilities.main(["--check"]) == 1
    error_output = capsys.readouterr()
    assert "[失败] 仓库职责导航输入、生成或写入" in error_output.out
    assert "合成输入错误" in error_output.out
    assert error_output.err == ""

    with pytest.raises(SystemExit) as missing_mode:
        sync_repository_responsibilities.main([])
    assert missing_mode.value.code == 2
    capsys.readouterr()
    with pytest.raises(SystemExit) as conflicting_modes:
        sync_repository_responsibilities.main(["--write", "--check"])
    assert conflicting_modes.value.code == 2
    capsys.readouterr()
    with pytest.raises(SystemExit) as help_result:
        sync_repository_responsibilities.main(["--help"])
    assert help_result.value.code == 0
    help_output = capsys.readouterr()
    assert "--write" in help_output.out
    assert "--check" in help_output.out
    assert help_output.err == ""


def test_cli_does_not_log_untrusted_duplicate_release_identity_key(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """导航 CLI 只输出发布身份的固定失败类别，不回显可注入的重复键。"""

    secret = "Author" + "ization: Bearer navigation-secret\ninjected-log-line"
    encoded_key = json.dumps(secret)
    payload = f"{{{encoded_key}: 1, {encoded_key}: 2}}"

    def reject_release_identity(root: Path) -> tuple[RepositoryResponsibilitySnapshot, Mapping[Path, str]]:
        del root
        parse_release_identity_payload(Path("release/current.json"), payload)
        raise AssertionError("重复键必须在解析器边界失败")

    monkeypatch.setattr(
        sync_repository_responsibilities,
        "build_synchronized_readmes",
        reject_release_identity,
    )

    assert sync_repository_responsibilities.main(["--check"]) == 1
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert "重复" in output
    assert "Authorization" not in output
    assert "navigation-secret" not in output
    assert "injected-log-line" not in output


def test_snapshot_rejects_duplicate_candidates(tmp_path: Path) -> None:
    """同一路径不能在导航快照中重复登记。"""
    candidates = _write_tree(tmp_path, {"README.md": "# 根导航\n"})
    with pytest.raises(ValueError, match="候选文件集合包含重复路径"):
        _snapshot(tmp_path, candidates * 2)


@pytest.mark.parametrize("readme", (Path("README.md"), Path("docs/README.md")))
@pytest.mark.parametrize("file_count", (0, 2))
def test_render_tree_preserves_links_and_lifecycles(
    readme: Path,
    file_count: int,
) -> None:
    """文件和子边界共用目录时，渲染保留文件职责、唯一链接及只读标识，重复读取结果相同。"""

    files = tuple(readme.parent / "shared" / "leaves" / f"item_{index}.py" for index in range(file_count))
    children = tuple(readme.parent / "shared" / "areas" / f"area_{index}" / "README.md" for index in range(3))
    lifecycles = (ReadmeLifecycle.ACTIVE, ReadmeLifecycle.ARCHIVE, ReadmeLifecycle.FROZEN)
    boundaries = {
        path: sync_repository_responsibilities.ReadmeBoundary(path, lifecycle, readme)
        for path, lifecycle in zip(children, lifecycles, strict=True)
    }
    boundaries[readme] = sync_repository_responsibilities.ReadmeBoundary(readme, ReadmeLifecycle.ACTIVE, None)
    all_candidates = (readme, *files, *children)
    snapshot = RepositoryResponsibilitySnapshot(
        candidate_files=all_candidates,
        candidate_payloads={},
        boundary_readmes=(readme, *children),
        active_targets=(readme, children[0]),
        terminal_boundaries=children[1:],
        cleanup_targets=(),
        boundaries=boundaries,
        boundary_children={readme: children, **{path: () for path in children}},
        file_boundaries={readme: readme, **dict.fromkeys(files, readme), **{path: path for path in children}},
        files_by_boundary={readme: (readme, *files), **{path: (path,) for path in children}},
        responsibilities={
            path: FileResponsibility(provider="source-header", summary="保存当前边界中的文件职责。") for path in files
        },
        boundary_titles=dict.fromkeys(children, "子边界"),
        generated_regions={},
        _candidate_batch=create_autospec(object, instance=True, spec_set=True),
    )
    rendered = render_readme_responsibility_body(readme, snapshot)
    repeated = render_readme_responsibility_body(readme, snapshot)
    assert repeated == rendered
    assert "（归档，只读）" in rendered
    assert "（冻结，只读）" in rendered
    assert rendered.count("保存当前边界中的文件职责。") == file_count
    for path in files:
        target = path.relative_to(readme.parent).as_posix()
        assert rendered.count(f"]({target})") == 1
    for child in children:
        target = child.relative_to(readme.parent).as_posix()
        assert rendered.count(f"]({target})") == 1
