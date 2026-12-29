"""核对工作台导入副本的范围清理、内容身份与中断后回读。"""

import hashlib
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_contracts.knowledge.context import KnowledgeAudienceKind
from business_workbench.upload_contracts import create_import_manifest, new_reference
from knowledge_base.adapters.filesystem.import_inbox import ImportInboxFilesystemError, PosixImportInbox
from tests import import_preparation_test_support as import_support
from tests.import_preparation_test_support import PreparedInput
from tests.workbench_upload_test_support import _request

prepared_input = import_support.prepared_input
pytestmark = [
    pytest.mark.requires_root,
    pytest.mark.skipif(sys.platform != "linux", reason="导入箱交接使用 Linux 文件身份"),
]


@pytest.mark.parametrize("defect", ("digest", "extra_file"))
def test_native_inbox_purge_refuses_unverified_original(
    prepared_input: PreparedInput,
    defect: str,
) -> None:
    """目标正文摘要或目录闭集失真时，不删除包，也不把错误当作成功。"""
    prepared_input.prepare()
    target = prepared_input.target
    if defect == "digest":
        content = target / "document.pdf"
        content.write_bytes(b"X" + content.read_bytes()[1:])
    else:
        (target / "unexpected.bin").write_bytes(b"unregistered")
    with pytest.raises(ImportInboxFilesystemError):
        PosixImportInbox(root=prepared_input.inbox).maintain_workbench_copies(
            space_ref=prepared_input.package.space_ref,
            source_ref=prepared_input.package.objects[0].source_ref,
            observation_only=False,
        )
    assert target.exists() and (target / "manifest.json").exists()


def test_native_inbox_partial_unlink_never_counts_as_observed_cleanup(
    prepared_input: PreparedInput,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已删正文但删除结果未知时，原 manifest 仍绑定目标，独立观察必须拒绝。"""
    package = prepared_input.package
    sibling_package = create_import_manifest(
        _request().model_copy(update={"size_bytes": len(prepared_input.content)}),
        space_ref=package.space_ref,
        audience_kind=KnowledgeAudienceKind.ORGANIZATION_PRIVATE,
        producer_ref="internal-admin",
        package_ref=new_reference(),
        object_refs={name: new_reference() for name in (
            "source_ref", "source_version_ref", "source_object_ref", "source_lineage_ref", "acl_policy_ref",
        )},
        content_digest=package.objects[0].sha256,
        produced_at=datetime.now(UTC),
    )
    kept = replace(prepared_input, package=sibling_package)
    kept.source.mkdir(mode=0o700)
    (kept.source / "manifest.json").write_bytes(sibling_package.manifest_canonical_bytes)
    (kept.source / "document.pdf").write_bytes(kept.content)
    prepared_input.prepare()
    kept.prepare()
    sibling = kept.target
    sibling_digest = hashlib.sha256((sibling / "document.pdf").read_bytes()).hexdigest()
    inbox = PosixImportInbox(root=prepared_input.inbox)
    original_unlink = os.unlink

    def unknown_after_unlink(path: str, *, dir_fd: int) -> None:
        original_unlink(path, dir_fd=dir_fd)
        raise OSError("injected outcome unknown")

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", unknown_after_unlink)
        patch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {unknown_after_unlink})
        with pytest.raises(OSError, match="outcome unknown"):
            inbox.maintain_workbench_copies(
                space_ref=package.space_ref,
                source_ref=package.objects[0].source_ref,
                observation_only=False,
            )
    assert (prepared_input.target / "manifest.json").exists()
    assert kept.source.exists() and prepared_input.source.exists()
    with pytest.raises(ImportInboxFilesystemError, match="import_maintenance_target_remaining"):
        inbox.maintain_workbench_copies(
            space_ref=package.space_ref,
            source_ref=package.objects[0].source_ref,
            observation_only=True,
        )
    inbox.maintain_workbench_copies(
        space_ref=package.space_ref,
        source_ref=package.objects[0].source_ref,
        observation_only=False,
    )
    inbox.maintain_workbench_copies(
        space_ref=package.space_ref,
        source_ref=package.objects[0].source_ref,
        observation_only=True,
    )
    assert not prepared_input.target.exists()
    assert hashlib.sha256((sibling / "document.pdf").read_bytes()).hexdigest() == sibling_digest


@pytest.mark.parametrize(
    "defect",
    ("extra_file", "missing_manifest", "manifest_mode", "manifest_hardlink", "package_mode"),
)
def test_native_inbox_manifest_only_resume_rejects_other_shapes(
    tmp_path: Path, prepared_input: PreparedInput, defect: str,
) -> None:
    """正文缺失只有唯一规范清单可续接；额外项、缺件、权限与链接漂移均隔离。"""
    prepared_input.prepare()
    target = prepared_input.target
    (target / "document.pdf").unlink()
    manifest = target / "manifest.json"
    if defect == "extra_file":
        (target / "unknown.bin").write_bytes(b"unexpected")
    elif defect == "missing_manifest":
        manifest.unlink()
    elif defect == "manifest_mode":
        manifest.chmod(0o400)
    elif defect == "manifest_hardlink":
        os.link(manifest, tmp_path / "manifest-hardlink.json")
    else:
        target.chmod(0o700)
    inbox = PosixImportInbox(root=prepared_input.inbox)
    for observation_only in (False, True):
        with pytest.raises(ImportInboxFilesystemError):
            inbox.maintain_workbench_copies(
                space_ref=prepared_input.package.space_ref,
                source_ref=prepared_input.package.objects[0].source_ref,
                observation_only=observation_only,
            )
    assert target.exists()


def test_native_inbox_staging_residue_blocks_deletion_proof(
    prepared_input: PreparedInput,
) -> None:
    """被中断的导入准备区可能留有原文，生产者与观察者均不能跳过。"""
    prepared_input.prepare()
    interrupted = prepared_input.inbox / ".staging" / "interrupted-copy"
    interrupted.mkdir(mode=0o700)
    (interrupted / "document.pdf").write_bytes(b"interrupted original")
    inbox = PosixImportInbox(root=prepared_input.inbox)
    for observation_only in (False, True):
        with pytest.raises(ImportInboxFilesystemError, match="import_staging_not_empty"):
            inbox.maintain_workbench_copies(
                space_ref=prepared_input.package.space_ref,
                source_ref=prepared_input.package.objects[0].source_ref,
                observation_only=observation_only,
            )
    assert (prepared_input.target / "manifest.json").exists()
    assert (interrupted / "document.pdf").exists()
