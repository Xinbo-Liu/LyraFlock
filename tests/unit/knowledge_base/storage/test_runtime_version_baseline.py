"""验证知识合同基线只接受两份 root 只读 exact-bytes 来源。"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Protocol

import pytest

import knowledge_base.adapters.filesystem.version_baseline as version_baseline
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from host_filesystem.trusted_posix_path import TrustedRootDirectoryV1
from knowledge_base.adapters.filesystem.version_baseline import (
    KnowledgeContractBaselineError,
    KnowledgeContractBaselineResolverV1,
    read_runtime_version_baseline_record_v1,
)
from knowledge_base.domain.build.build_reuse import (
    file_index_inputs_digest,
    installed_file_index_profile,
)
from knowledge_base.domain.foundation.version import KnowledgeContractBaselineV1
from scripts.common.repository_layout import REPOSITORY_ROOT
from tests.unit.knowledge_base._version_test_support import (
    ALTERNATE_DOCUMENT_VERSION,
    GENERIC_DOCUMENT_VERSION,
)

_TEST_DOCUMENT_VERSION = GENERIC_DOCUMENT_VERSION


class _ReadAtV1(Protocol):
    """测试父句柄下读取函数的窄签名。"""

    def __call__(
        self,
        parent: TrustedRootDirectoryV1,
        leaf: str,
        *,
        mode: int,
        maximum_bytes: int,
    ) -> bytes: ...


@pytest.fixture(autouse=True)
def _isolate_test_bundle_from_host_trust_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """语义测试使用临时文件；真实祖先与换绑检查由共享原语定向测试负责。"""

    def read_test_regular(path: Path, *, mode: int, maximum_bytes: int) -> bytes:
        metadata = path.stat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or stat.S_IMODE(metadata.st_mode) != mode
            or not 0 < metadata.st_size <= maximum_bytes
        ):
            raise OSError("测试文件元数据无效")
        return path.read_bytes()

    monkeypatch.setattr(version_baseline, "read_trusted_root_regular_v1", read_test_regular)
    monkeypatch.setattr(
        version_baseline,
        "selected_knowledge_base_contract_version_v1",
        lambda: _TEST_DOCUMENT_VERSION,
    )
    monkeypatch.setattr(
        version_baseline,
        "_require_posix_version_baseline_record_write_primitives_v1",
        lambda _failure_code: None,
    )


@pytest.fixture
def contract_bundle(tmp_path: Path) -> Iterator[tuple[KnowledgeContractBaselineResolverV1, dict[str, Path]]]:
    """创建字段完整且摘要链真实匹配的双文件测试发布包。"""

    paths = {
        "candidate": tmp_path / "candidate-lock.json",
        "manifest": tmp_path / "SHA256SUMS.txt",
    }
    candidate = json.loads((REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json").read_bytes())
    candidate["document_version"] = _TEST_DOCUMENT_VERSION
    candidate_bytes = json.dumps(candidate, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
    manifest_bytes = hashlib.sha256(candidate_bytes).hexdigest().encode("ascii") + b"  candidate-lock.json\n"
    paths["candidate"].write_bytes(candidate_bytes)
    paths["manifest"].write_bytes(manifest_bytes)
    for path in paths.values():
        path.chmod(0o444)
    resolver = KnowledgeContractBaselineResolverV1(
        candidate_lock_source=paths["candidate"],
        version_manifest_source=paths["manifest"],
    )
    yield resolver, paths
    for path in paths.values():
        if path.exists():
            path.chmod(0o666)


def test_file_index_profile_tracks_computation_across_release_records() -> None:
    """索引身份与权限声明独立，模型字节和分段规则变化会阻止复用。"""
    path = REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json"
    candidate = json.loads(path.read_bytes())
    changed = deepcopy(candidate)
    changed["fixed_policies"]["database_blueprint"]["object_grants"] = {}
    assert file_index_inputs_digest(changed) == file_index_inputs_digest(candidate)
    baseline = KnowledgeContractBaselineV1(
        document_version=candidate["document_version"],
        candidate_lock_digest="sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
        version_manifest_digest="sha256:" + "f" * 64, vector_profile_digest=file_index_inputs_digest(candidate))
    published = version_baseline._parse_runtime_version_baseline_record_v1(baseline.runtime_bytes)
    assert published.canonical_bytes == baseline.canonical_bytes
    assert published.vector_profile_digest == baseline.vector_profile_digest
    assert installed_file_index_profile(published).hex() == str(baseline.vector_profile_digest)[7:]
    file = next(item for item in changed["model_files"].values()
                if changed["components"][item["component_id"]]["champion_role_code"] == "embedding_model")
    file["sha256"] = "0" * 64
    assert file_index_inputs_digest(changed) != file_index_inputs_digest(candidate)
    changed = deepcopy(candidate)
    changed["fixed_policies"]["chunking"]["prose_overlap_tokens"] += 1
    assert file_index_inputs_digest(changed) != file_index_inputs_digest(candidate)


@pytest.mark.parametrize("entrypoint", ("http_management", "control_container"))
def test_build_admission_uses_its_existing_baseline_sources(
    entrypoint: str, contract_bundle: tuple[KnowledgeContractBaselineResolverV1, dict[str, Path]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 无运行记录也能绑定构建；容器无需原件，后续来源损坏均不得复用缓存或回退。"""
    from knowledge_base.adapters.postgres.control import PostgresControlOperationRepository
    from knowledge_base.composition import ProductionKbctlApplicationFactoryV1, build_knowledge_management_ports_v1
    from knowledge_base.domain.execution.service_endpoints import (
        KnowledgeServiceEndpointProfileV1,
        KnowledgeServiceEndpointsV1,
    )

    resolver, paths = contract_bundle
    baseline = resolver.resolve()
    runtime = tmp_path / "runtime-version-baseline.json"
    monkeypatch.setattr(version_baseline, "_RUNTIME_VERSION_BASELINE_RECORD_PATH", runtime)
    monkeypatch.setattr(version_baseline, "KnowledgeContractBaselineResolverV1", lambda: resolver)
    endpoints = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
    loaders: list[Callable[[], bytes]] = []

    def capture_repository(
        *, endpoints: KnowledgeServiceEndpointsV1, build_profile_loader: Callable[[], bytes],
    ) -> PostgresControlOperationRepository:
        """在仓储装配边界观察基线来源，不穿透应用端口读取私有属性。"""
        loaders.append(build_profile_loader)
        return PostgresControlOperationRepository(endpoints=endpoints, build_profile_loader=build_profile_loader)

    monkeypatch.setattr(
        "knowledge_base.adapters.postgres.control.PostgresControlOperationRepository", capture_repository,
    )
    if entrypoint == "http_management":
        build_knowledge_management_ports_v1(endpoints)
        assert not runtime.exists()
        changed = paths["candidate"]
        failure = "candidate_lock_digest_mismatch"
    else:
        runtime.write_bytes(baseline.runtime_bytes)
        runtime.chmod(0o444)
        paths["candidate"].chmod(0o666)
        paths["candidate"].unlink()
        ProductionKbctlApplicationFactoryV1(service_endpoints=endpoints).build_control()
        changed = runtime
        failure = "runtime_version_baseline_record_unavailable_or_invalid"
    loader, = loaders
    assert loader() == installed_file_index_profile(baseline)
    changed.chmod(0o666)
    changed.write_bytes(changed.read_bytes() + b"\n")
    changed.chmod(0o444)
    try:
        with pytest.raises(KnowledgeContractBaselineError, match=failure):
            loader()
    finally:
        changed.chmod(0o666)


def _rewrite_read_only(path: Path, content: bytes) -> None:
    """仅供测试改变来源后恢复合同权限。"""

    path.chmod(0o666)
    path.write_bytes(content)
    path.chmod(0o444)


def _bind_runtime_version_baseline_record(
    monkeypatch: pytest.MonkeyPatch,
    runtime_record: Path,
) -> _ReadAtV1:
    """把完整运行版本记录绑定到测试根，名称操作仍统一经过同一父句柄。"""

    runtime_record.parent.mkdir(parents=True)
    monkeypatch.setattr(version_baseline, "_RUNTIME_VERSION_BASELINE_RECORD_PATH", runtime_record)
    parent_descriptors: set[int] = set()

    @contextmanager
    def open_test_parent(_path: Path) -> Iterator[tuple[TrustedRootDirectoryV1, str]]:
        opened_path = runtime_record.parent if os.name == "posix" else Path(os.devnull)
        flags = os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0) if os.name == "posix" else 0)
        parent_descriptor = os.open(opened_path, flags)
        parent_descriptors.add(parent_descriptor)
        try:
            yield TrustedRootDirectoryV1(parent_descriptor, ()), runtime_record.name
        finally:
            parent_descriptors.remove(parent_descriptor)
            os.close(parent_descriptor)

    def read_test_at(
        parent: TrustedRootDirectoryV1,
        leaf: str,
        *,
        mode: int,
        maximum_bytes: int,
    ) -> bytes:
        assert parent.descriptor in parent_descriptors
        assert leaf == runtime_record.name
        metadata = runtime_record.stat()
        if stat.S_IMODE(metadata.st_mode) != mode or not 0 < metadata.st_size <= maximum_bytes:
            raise OSError("测试运行版本记录元数据无效")
        return runtime_record.read_bytes()

    monkeypatch.setattr(version_baseline, "open_trusted_root_parent_v1", open_test_parent)
    monkeypatch.setattr(version_baseline, "read_trusted_root_regular_at_v1", read_test_at)
    real_open = os.open
    real_stat = os.stat
    real_unlink = os.unlink
    real_fsync = os.fsync

    def open_at(
        path: str | os.PathLike[str],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if dir_fd in parent_descriptors:
            return real_open(runtime_record.parent / Path(path), flags, mode)
        return real_open(path, flags, mode)

    def stat_at(
        path: str | os.PathLike[str],
        *,
        dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> os.stat_result:
        if dir_fd in parent_descriptors:
            return real_stat(runtime_record.parent / Path(path), follow_symlinks=follow_symlinks)
        return real_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def unlink_at(
        path: str | os.PathLike[str],
        *,
        dir_fd: int | None = None,
    ) -> None:
        if dir_fd in parent_descriptors:
            real_unlink(runtime_record.parent / Path(path))
            return
        real_unlink(path, dir_fd=dir_fd)

    def fsync_at(descriptor: int) -> None:
        if descriptor not in parent_descriptors:
            real_fsync(descriptor)

    monkeypatch.setattr(os, "open", open_at)
    monkeypatch.setattr(os, "stat", stat_at)
    monkeypatch.setattr(os, "unlink", unlink_at)
    monkeypatch.setattr(os, "fsync", fsync_at)
    monkeypatch.setattr(os, "fchown", lambda _fd, _uid, _gid: None, raising=False)
    monkeypatch.setattr(
        os,
        "fchmod",
        lambda _fd, mode: runtime_record.chmod(mode),
        raising=False,
    )

    def validate_test_metadata(metadata: os.stat_result) -> None:
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_nlink != 1
            or stat.S_IMODE(metadata.st_mode) != 0o444
            or not 0
            < metadata.st_size
            <= version_baseline._RUNTIME_VERSION_BASELINE_RECORD_MAX_BYTES  # noqa: SLF001
        ):
            raise OSError("测试运行版本记录元数据无效")

    monkeypatch.setattr(
        version_baseline,
        "_validate_runtime_version_baseline_record_metadata_v1",
        validate_test_metadata,
    )
    return read_test_at


def test_resolver_closes_candidate_and_manifest_exact_bytes(
    contract_bundle: tuple[KnowledgeContractBaselineResolverV1, dict[str, Path]],
) -> None:
    """发布身份由候选版本和两份 exact-bytes 摘要组成，索引身份独立保留。"""

    resolver, paths = contract_bundle
    baseline = resolver.resolve()

    assert baseline.document_version == _TEST_DOCUMENT_VERSION
    assert baseline.candidate_lock_digest == "sha256:" + hashlib.sha256(paths["candidate"].read_bytes()).hexdigest()
    assert baseline.version_manifest_digest == "sha256:" + hashlib.sha256(paths["manifest"].read_bytes()).hexdigest()
    assert baseline.canonical_bytes == (
        b'{"candidate_lock_digest":"'
        + baseline.candidate_lock_digest.encode("ascii")
        + b'","document_version":"'
        + _TEST_DOCUMENT_VERSION.encode("ascii")
        + b'","version_manifest_digest":"'
        + baseline.version_manifest_digest.encode("ascii")
        + b'"}'
    )


def test_resolver_rejects_candidate_that_differs_from_release_selection(
    contract_bundle: tuple[KnowledgeContractBaselineResolverV1, dict[str, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """候选锁只能确认发布选择，不能用自己的版本号反向选择合同。"""

    resolver, _paths = contract_bundle
    monkeypatch.setattr(
        version_baseline,
        "selected_knowledge_base_contract_version_v1",
        lambda: ALTERNATE_DOCUMENT_VERSION,
    )

    with pytest.raises(KnowledgeContractBaselineError) as raised:
        resolver.resolve()

    assert raised.value.failure_code == "selected_contract_candidate_version_mismatch"


@pytest.mark.parametrize(
    ("mutation", "failure_code"),
    (
        ("candidate_digest", "candidate_lock_digest_mismatch"),
        ("candidate_extra_field", "candidate_lock_unreadable"),
        ("manifest_malformed", "version_manifest_unreadable"),
    ),
)
def test_resolver_fails_closed_on_identity_or_field_mismatch(
    contract_bundle: tuple[KnowledgeContractBaselineResolverV1, dict[str, Path]],
    mutation: str,
    failure_code: str,
) -> None:
    """摘要链、版本选择和 JSON 固定字段任一值不一致均给出固定失败码。"""

    resolver, paths = contract_bundle
    if mutation == "candidate_digest":
        manifest = b"0" * 64 + b"  candidate-lock.json\n"
        _rewrite_read_only(paths["manifest"], manifest)
    elif mutation == "candidate_extra_field":
        candidate = json.loads(paths["candidate"].read_bytes())
        candidate["compatibility"] = True
        candidate_bytes = json.dumps(candidate, separators=(",", ":")).encode("utf-8")
        _rewrite_read_only(paths["candidate"], candidate_bytes)
    else:
        _rewrite_read_only(paths["manifest"], b"not-a-sha256-line\n")

    with pytest.raises(KnowledgeContractBaselineError) as raised:
        resolver.resolve()
    assert raised.value.failure_code == failure_code


def test_source_requires_exact_root_read_only_regular_metadata(
    contract_bundle: tuple[KnowledgeContractBaselineResolverV1, dict[str, Path]],
) -> None:
    """来源出现可写位时在解析 JSON 之前按对应来源失败关闭。"""

    resolver, paths = contract_bundle
    paths["candidate"].chmod(0o644)

    with pytest.raises(KnowledgeContractBaselineError) as raised:
        resolver.resolve()
    assert raised.value.failure_code == "candidate_lock_unreadable"


def test_source_read_delegates_to_shared_trusted_path_and_maps_failure(
    contract_bundle: tuple[KnowledgeContractBaselineResolverV1, dict[str, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两份来源不再拥有第二套 reader，可信路径错误按来源失败码返回。"""

    resolver, paths = contract_bundle
    calls: list[tuple[Path, int, int]] = []

    def reject(path: Path, *, mode: int, maximum_bytes: int) -> bytes:
        calls.append((path, mode, maximum_bytes))
        raise OSError("ancestor rebound")

    monkeypatch.setattr(version_baseline, "read_trusted_root_regular_v1", reject)

    with pytest.raises(KnowledgeContractBaselineError) as raised:
        resolver.resolve()
    assert raised.value.failure_code == "candidate_lock_unreadable"
    assert calls == [(paths["candidate"], 0o444, 1_048_576)]


def test_oversized_manifest_is_rejected_before_parse(
    contract_bundle: tuple[KnowledgeContractBaselineResolverV1, dict[str, Path]],
) -> None:
    """每份来源具有独立硬上限，不能把任意大文件整体读入内存。"""

    resolver, paths = contract_bundle
    _rewrite_read_only(paths["manifest"], b"0" * 262_145)

    with pytest.raises(KnowledgeContractBaselineError) as raised:
        resolver.resolve()
    assert raised.value.failure_code == "version_manifest_unreadable"


def test_runtime_version_baseline_record_is_single_write_root_read_only_and_rfc8785(
    contract_bundle: tuple[KnowledgeContractBaselineResolverV1, dict[str, Path]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """launcher 可连续复用同一份 exact、root 只读运行版本记录。"""

    resolver, _paths = contract_bundle
    runtime_record = tmp_path / "run" / "lyraflock-kb" / "version-baseline.json"
    _bind_runtime_version_baseline_record(monkeypatch, runtime_record)

    baseline = resolver.resolve_and_publish()
    adopted = resolver.resolve_and_publish()

    assert adopted == baseline
    assert runtime_record.read_bytes() == baseline.runtime_bytes
    assert read_runtime_version_baseline_record_v1() == baseline
    assert runtime_record.stat().st_mode & 0o777 == 0o444
    runtime_record.chmod(0o666)


def test_runtime_version_baseline_record_concurrent_first_publish_converges_on_exact_bytes(
    contract_bundle: tuple[KnowledgeContractBaselineResolverV1, dict[str, Path]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发 launcher 首次进入时只发布一次，其余调用复用同一完整运行版本记录。"""

    resolver, _paths = contract_bundle
    runtime_record = tmp_path / "run" / "lyraflock-kb" / "version-baseline.json"
    _bind_runtime_version_baseline_record(monkeypatch, runtime_record)

    def resolve_once(_index: int) -> KnowledgeContractBaselineV1:
        return resolver.resolve_and_publish()

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = tuple(executor.map(resolve_once, range(16)))

    assert results
    assert all(result == results[0] for result in results)
    assert runtime_record.read_bytes() == results[0].runtime_bytes
    runtime_record.chmod(0o666)


def test_failed_publish_only_unlinks_the_created_inode(
    contract_bundle: tuple[KnowledgeContractBaselineResolverV1, dict[str, Path]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重新读取前路径被真实换绑时，失败清理不得删除后来占用同名路径的文件。"""

    resolver, _paths = contract_bundle
    runtime_record = tmp_path / "run" / "lyraflock-kb" / "version-baseline.json"
    detached = runtime_record.with_name("detached-created-record.json")
    original_read_at = _bind_runtime_version_baseline_record(monkeypatch, runtime_record)

    def rebind_before_readback(
        parent: TrustedRootDirectoryV1,
        leaf: str,
        *,
        mode: int,
        maximum_bytes: int,
    ) -> bytes:
        if not runtime_record.exists():
            return original_read_at(parent, leaf, mode=mode, maximum_bytes=maximum_bytes)
        runtime_record.rename(detached)
        runtime_record.write_bytes(b"replacement")
        runtime_record.chmod(0o444)
        raise OSError("测试模拟发布后同名路径换绑")

    monkeypatch.setattr(version_baseline, "read_trusted_root_regular_at_v1", rebind_before_readback)

    with pytest.raises(KnowledgeContractBaselineError) as raised:
        resolver.resolve_and_publish()
    assert raised.value.failure_code == "runtime_version_baseline_record_unavailable_or_invalid"
    assert runtime_record.read_bytes() == b"replacement"
    assert detached.is_file()
    runtime_record.chmod(0o666)
    detached.chmod(0o666)


def test_existing_runtime_version_baseline_record_rejects_runtime_record_or_source_mismatch(
    contract_bundle: tuple[KnowledgeContractBaselineResolverV1, dict[str, Path]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """既有完整记录内容值不一致或两份直接来源一致升级都不能被 launcher 原地覆盖。"""

    resolver, paths = contract_bundle
    runtime_record = tmp_path / "run" / "lyraflock-kb" / "version-baseline.json"
    _bind_runtime_version_baseline_record(monkeypatch, runtime_record)
    baseline = resolver.resolve_and_publish()

    runtime_record.chmod(0o666)
    runtime_record.write_bytes(b'{"document_version":"' + _TEST_DOCUMENT_VERSION.encode("ascii") + b'"}')
    runtime_record.chmod(0o444)
    with pytest.raises(KnowledgeContractBaselineError) as runtime_record_error:
        resolver.resolve_and_publish()
    assert runtime_record_error.value.failure_code == "runtime_version_baseline_record_unavailable_or_invalid"

    runtime_record.chmod(0o666)
    runtime_record.write_bytes(baseline.runtime_bytes)
    runtime_record.chmod(0o444)
    candidate = json.loads(paths["candidate"].read_bytes())
    candidate["target_platform"] = {"coherent_source_mismatch": True}
    candidate_bytes = json.dumps(candidate, separators=(",", ":"), sort_keys=True).encode("utf-8")
    _rewrite_read_only(paths["candidate"], candidate_bytes)
    manifest = hashlib.sha256(candidate_bytes).hexdigest().encode("ascii") + b"  candidate-lock.json\n"
    _rewrite_read_only(paths["manifest"], manifest)
    assert resolver.resolve() != baseline
    with pytest.raises(KnowledgeContractBaselineError) as source_error:
        resolver.resolve_and_publish()
    assert source_error.value.failure_code == "runtime_version_baseline_record_unavailable_or_invalid"
    assert runtime_record.read_bytes() == baseline.runtime_bytes
    runtime_record.chmod(0o666)


@pytest.mark.parametrize("fault", ("missing-profile", "extra-field", "noncanonical"))
def test_runtime_version_baseline_record_requires_complete_canonical_fields(
    contract_bundle: tuple[KnowledgeContractBaselineResolverV1, dict[str, Path]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    """运行记录必须包含索引身份与发布身份，且字节本身必须已经 RFC 8785。"""
    resolver, _paths = contract_bundle
    baseline = resolver.resolve()
    document = json.loads(baseline.runtime_bytes)
    if fault == "missing-profile":
        document.pop("vector_profile_digest")
    elif fault == "extra-field":
        document["extra"] = True
    content = (json.dumps(document, indent=2).encode() if fault == "noncanonical"
               else canonical_json_bytes_v1(document))
    runtime_record = tmp_path / "version-baseline.json"
    runtime_record.write_bytes(content)
    runtime_record.chmod(0o444)
    monkeypatch.setattr(version_baseline, "_RUNTIME_VERSION_BASELINE_RECORD_PATH", runtime_record)
    try:
        with pytest.raises(
            KnowledgeContractBaselineError, match="runtime_version_baseline_record_unavailable_or_invalid",
        ):
            read_runtime_version_baseline_record_v1()
    finally:
        runtime_record.chmod(0o666)


def test_release_identity_without_index_profile_cannot_enter_build_runtime() -> None:
    """三字段身份可用于授权和回执；构建及运行记录不推断索引身份。"""
    baseline = KnowledgeContractBaselineV1(
        document_version=_TEST_DOCUMENT_VERSION,
        candidate_lock_digest="sha256:" + "a" * 64,
        version_manifest_digest="sha256:" + "b" * 64,
    )
    assert json.loads(baseline.canonical_bytes) == baseline.to_json_object()
    with pytest.raises(ValueError, match="运行版本记录缺少文件索引身份"):
        _ = baseline.runtime_bytes
    with pytest.raises(ValueError, match="build_reuse_profile_invalid"):
        installed_file_index_profile(baseline)
