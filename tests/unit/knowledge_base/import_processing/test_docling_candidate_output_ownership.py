"""候选归档按实际 create-new 所有权清理；失败不能删除此前存在的输出。"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path

import pytest

from knowledge_base.adapters.document_processing import docling_candidate as candidate
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1

_DIGEST = "sha256:" + "a" * 64
_REFERENCE = "01940000-0000-7000-8000-000000000001"


def _nodes() -> Iterable[candidate.DoclingCanonicalNodeV1]:
    yield candidate.DoclingCanonicalNodeV1("prose", ("document", "text-1"), b"source text")


def _write(
    path: Path, *, nodes: Iterable[candidate.DoclingCanonicalNodeV1] | None = None,
    observer: Callable[[], candidate.DoclingParserResourceUsageV1] | None = None,
) -> Mapping[str, object]:
    """固定来源身份，变化只在测试明确要求的节点或资源观察故障点。"""
    return candidate.write_docling_candidate_bundle_v1(
        output_path=path, source_object_ref=_REFERENCE, input_digest=_DIGEST,
        media_type=ImportMediaTypeV1.DOCX, probe_inventory_digest=_DIGEST,
        container_inventory_digest=_DIGEST, parser_identity_digest=_DIGEST,
        parser_policy_digest=_DIGEST, nodes=nodes if nodes is not None else _nodes(),
        page_count=0, part_count=1, media_count=0,
        resource_usage_observer=observer if observer is not None else
            lambda: candidate.DoclingParserResourceUsageV1(1, 1, 1024, 1024),
    )


@pytest.mark.parametrize("symbolic", (False, True), ids=("existing-file", "existing-symlink"))
def test_existing_output_is_not_deleted_when_exclusive_creation_fails(
    tmp_path: Path, symbolic: bool, symlink_path: Callable[..., None],
) -> None:
    """已有文件或链接不属于本次调用，失败后名字、内容和身份均保持原样。"""
    path = tmp_path / "candidate.tar"
    target = tmp_path / "previous.bin"
    target.write_bytes(b"previous evidence")
    if symbolic:
        symlink_path(path, Path(target.name))
    else:
        path.write_bytes(b"previous evidence")
    before = path.lstat()
    with pytest.raises(candidate.DoclingCandidateBundleError, match="^docling_candidate_output_exists$"):
        _write(path)
    assert path.lstat().st_ino == before.st_ino
    assert path.is_symlink() is symbolic
    assert path.read_bytes() == b"previous evidence"
    assert target.read_bytes() == b"previous evidence"
    assert not (tmp_path / ".candidate.tar.parts").exists()


def test_node_failure_before_output_creation_does_not_delete_existing_output(tmp_path: Path) -> None:
    """连创建归档都未到达时，节点失败只能清理本次 staging。"""
    path = tmp_path / "candidate.tar"
    path.write_bytes(b"previous evidence")
    before = path.stat()

    def failing_nodes() -> Iterator[candidate.DoclingCanonicalNodeV1]:
        yield from _nodes()
        raise RuntimeError("injected node failure")

    with pytest.raises(RuntimeError, match="^injected node failure$"):
        _write(path, nodes=failing_nodes())
    assert path.read_bytes() == b"previous evidence" and path.stat().st_ino == before.st_ino
    assert not (tmp_path / ".candidate.tar.parts").exists()


@pytest.mark.parametrize("kind", (RuntimeError, OSError, KeyboardInterrupt))
def test_owned_partial_archive_is_cleaned_on_observer_failure(tmp_path: Path, kind: type[BaseException]) -> None:
    """载荷已写入后观察失败或取消，自己创建的部分归档仍必须完整回收。"""
    path = tmp_path / "candidate.tar"

    def unavailable() -> candidate.DoclingParserResourceUsageV1:
        assert path.exists() and path.stat().st_size > 0
        raise kind("injected observation failure")

    with pytest.raises((kind, candidate.DoclingCandidateBundleError)):
        _write(path, observer=unavailable)
    assert not path.exists() and not (tmp_path / ".candidate.tar.parts").exists()
    assert _write(path)["block_count"] == 1


def test_owned_complete_archive_is_cleaned_when_final_identity_check_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """writer 成功返回仍须验证最终身份；后置失败不能遗留看似成功的候选。"""
    path = tmp_path / "candidate.tar"
    original = candidate._member_identity

    def reject_final(file: Path, *, name: str) -> dict[str, object]:
        if name == "candidate.tar":
            assert file == path and path.stat().st_size > 0
            raise candidate.DoclingCandidateBundleError("injected_final_identity_failure")
        return original(file, name=name)

    monkeypatch.setattr(candidate, "_member_identity", reject_final)
    with pytest.raises(candidate.DoclingCandidateBundleError, match="^injected_final_identity_failure$"):
        _write(path)
    assert not path.exists() and not (tmp_path / ".candidate.tar.parts").exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows 不允许删除仍被写入句柄占用的文件")
@pytest.mark.parametrize("fail_observer", (False, True))
def test_replaced_output_name_is_never_adopted_or_deleted(tmp_path: Path, fail_observer: bool) -> None:
    """回调期间名字被替换时，不把新 inode 冒充本次候选，也不能清理替换物。"""
    path = tmp_path / "candidate.tar"

    def replace_output() -> candidate.DoclingParserResourceUsageV1:
        path.unlink()
        path.write_bytes(b"replacement owned elsewhere")
        if fail_observer:
            raise RuntimeError("injected replacement failure")
        return candidate.DoclingParserResourceUsageV1(1, 1, 1024, 1024)

    expected = RuntimeError if fail_observer else candidate.DoclingCandidateBundleError
    code = "injected replacement failure" if fail_observer else "docling_candidate_output_identity_changed"
    with pytest.raises(expected, match=f"^{code}$"):
        _write(path, observer=replace_output)
    assert path.read_bytes() == b"replacement owned elsewhere"
    assert not (tmp_path / ".candidate.tar.parts").exists()
