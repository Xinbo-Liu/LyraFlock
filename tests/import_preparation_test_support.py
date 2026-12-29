"""按函数生命周期提供导入交接与并发发布测试共用的真实临时包及权限条件。"""
import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1
from lyraflock_server.import_publication import prepare_import_directory


@asynccontextmanager
async def publication_finalizer() -> AsyncIterator[None]:
    """文件系统竞争测试只隔离授权边界；持久发布租约在真实 PG 上传测试另行验证。"""
    yield


@dataclass(frozen=True)
class PreparedInput:
    """持有真实规范包和临时目录，不替代生产导入合同。"""

    staging: Path
    inbox: Path
    package: ImmutableImportPackageV1
    content: bytes

    @property
    def source(self) -> Path:
        """返回当前不可变包在暂存根下的唯一位置。"""
        return self.staging / self.package.package_ref

    @property
    def target(self) -> Path:
        """返回同一包身份在正式导入 inbox 中的目标位置。"""
        return self.inbox / self.package.package_ref

    def prepare(self, *, package: ImmutableImportPackageV1 | None = None) -> str:
        """各发布者拥有独立事件循环，允许重命名屏障内模拟另一并发宿主进程。"""
        async def invoke() -> str:
            return await prepare_import_directory(
                staging_root=self.staging, inbox_root=self.inbox, upload_ref=self.package.package_ref,
                upload_owner_uid=os.getuid(), import_group_gid=os.getgid(),
                manifest_bytes=(package or self.package).manifest_canonical_bytes, finalize=publication_finalizer,
            )

        with ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(lambda: asyncio.run(invoke())).result()


@pytest.fixture
def prepared_input(tmp_path: Path) -> PreparedInput:
    """生成满足当前领域校验的单文件包；字节只测试交接，不宣称完成 PDF 解析。"""
    if os.geteuid() != 0:
        pytest.skip("真实 root 所有权交接需要 root 测试容器")

    def ref(number: int) -> str:
        """生成确定性的不同 UUIDv7 身份，保持规范包引用可复核。"""
        return str(uuid.UUID(int=(1_789_459_200_000 << 80) | (7 << 76) | (2 << 62) | number))

    content = b"%PDF-1.7\nimport handoff fixture\n"
    policy = {
        "acl_policy_ref": ref(5), "policy_version": 1, "space_ref": ref(2),
        "policy_kind": "restricted",
        "allow": {"department_refs": [], "position_refs": [],
                  "user_account_refs": [{"identity_source": "workbench", "ref": "uploader"}]},
        "deny": {"department_refs": [], "position_refs": [], "user_account_refs": []},
        "required_scope_refs": [], "effective_at": "2026-09-15T00:00:00.000000Z", "expires_at": None,
    }
    policy["canonical_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(policy)).hexdigest()
    manifest = {
        "schema_version": 1, "package_ref": ref(1), "space_ref": ref(2),
        "producer_identity_source": "workbench", "producer_ref": "uploader",
        "produced_at": "2026-09-15T00:00:00.000000Z", "acl_policies": [policy],
        "rights_bases": [], "rights_declarations": [],
        "lineage_declarations": [{
            "schema_version": "kb.source-lineage/1", "space_ref": ref(2), "source_lineage_ref": ref(6),
            "source_version_ref": ref(4), "previous_source_version_ref": None, "relation_kind": "initial",
            "effective_at": "2026-09-15T00:00:00.000000Z",
        }],
        "objects": [{
            "relative_path": "document.pdf", "original_filename": "来源资料.pdf", "media_type": "text_pdf",
            "source_object_ref": ref(7), "source_ref": ref(3), "source_version_ref": ref(4),
            "sha256": "sha256:" + sha256(content).hexdigest(), "size_bytes": len(content),
            "rights_basis_ref": None, "source_lineage_ref": ref(6), "classification_ref": "internal",
            "acl_policy_ref": ref(5), "acl_policy_version": 1, "acl_policy_digest": policy["canonical_digest"],
            "citation_source_label": "来源资料", "citation_version_label": ref(4),
            "citation_as_of_visibility": "hidden", "business_effective_at": None, "business_timezone": "UTC",
        }],
    }
    manifest["manifest_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(manifest)).hexdigest()
    package = ImmutableImportPackageV1.from_canonical_bytes(canonical_json_bytes_v1(manifest))
    staging, inbox = tmp_path / "uploads", tmp_path / "inbox"
    source = staging / package.package_ref
    source.mkdir(parents=True, mode=0o700)
    inbox.mkdir(mode=0o700)
    (source / "manifest.json").write_bytes(package.manifest_canonical_bytes)
    (source / "document.pdf").write_bytes(content)
    return PreparedInput(staging, inbox, package, content)
