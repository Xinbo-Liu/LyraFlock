"""验证容量档位、稳定 FD 观测和新增目录前拒绝，不分配大磁盘或访问服务。"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Never

import pytest

from knowledge_base.adapters.execution import storage_capacity as capacity_adapter
from knowledge_base.adapters.execution.deployment_paths import PRODUCTION_DEPLOYMENT_PATHS_V1
from knowledge_base.adapters.filesystem import content_addressed_store as cas_adapter
from knowledge_base.domain.execution.local_launcher import ImportCapacityUnavailable
from knowledge_base.domain.execution.storage_capacity import (
    StorageCapacityProfileV1,
    StorageCapacitySnapshotV1,
    StorageCapacityTierV1,
    StorageCapacityUnavailable,
)

_GIB = 1_073_741_824


@pytest.mark.parametrize("profile", [
    StorageCapacityProfileV1.PRODUCTION,
    StorageCapacityProfileV1.DEVELOPMENT_WORKBENCH,
])
@pytest.mark.parametrize("boundary", [0, 1, 2])
@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_both_profiles_use_strict_byte_boundaries(
    profile: StorageCapacityProfileV1, boundary: int, offset: int,
) -> None:
    """验证两套策略在每个阈值等于值及前后一字节的限制，不实际占用磁盘。"""

    amount = profile.thresholds_gib[boundary] * _GIB + offset
    snapshot = StorageCapacitySnapshotV1(amount, 4_000_000, profile)
    assert snapshot.tier is StorageCapacityTierV1(boundary + (1 if offset < 0 else 0))


def test_development_workbench_profile_does_not_relax_inode_or_unknown_observations() -> None:
    """开发策略只放宽字节阈值；空间未知和 inode 紧急时仍拒绝新写。"""

    for available_bytes, available_inodes in ((100 * _GIB, 999_999), (None, 4_000_000), (100 * _GIB, None)):
        snapshot = StorageCapacitySnapshotV1(
            available_bytes, available_inodes, StorageCapacityProfileV1.DEVELOPMENT_WORKBENCH,
        )
        with pytest.raises(StorageCapacityUnavailable):
            snapshot.require_persistent_write()


def test_installed_capacity_defaults_to_production_and_rejects_invalid_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """没有显式配置时保持正式策略；错误配置不能静默启用开发阈值。"""

    def missing(*_args: object, **_kwargs: object) -> Never:
        raise FileNotFoundError

    monkeypatch.setattr(capacity_adapter, "read_trusted_root_regular_v1", missing)
    assert capacity_adapter.read_installed_capacity_profile_v1() is StorageCapacityProfileV1.PRODUCTION
    with pytest.raises(ImportCapacityUnavailable, match="storage_new_import_paused"):
        capacity_adapter.require_online_import_capacity_v1(PRODUCTION_DEPLOYMENT_PATHS_V1)
    monkeypatch.setattr(
        capacity_adapter,
        "read_trusted_root_regular_v1",
        lambda *_args, **_kwargs: (
            b'{"storage_capacity_profile":"development_workbench","colocated_embedding_gpu":null}'
        ),
    )
    assert capacity_adapter.read_installed_capacity_profile_v1() is StorageCapacityProfileV1.DEVELOPMENT_WORKBENCH
    monkeypatch.setattr(
        capacity_adapter, "read_trusted_root_regular_v1",
        lambda *_args, **_kwargs: b'{"storage_capacity_profile":"guessed_from_ip","colocated_embedding_gpu":null}',
    )
    with pytest.raises(ValueError):
        capacity_adapter.read_installed_capacity_profile_v1()


def test_online_import_uses_only_current_free_memory_on_installed_device(monkeypatch: pytest.MonkeyPatch) -> None:
    """达到阈值才启动；重复观测、错卡和多卡输出不能借用先前的健康结论。"""
    gpu = "GPU-00000001-abcd-abcd-abcd-000000000001"
    record = json.dumps({"storage_capacity_profile": "production", "colocated_embedding_gpu": {
        "uuid": gpu, "minimum_total_mib": 40960, "minimum_free_mib": 10240,
    }}).encode()
    monkeypatch.setattr(capacity_adapter, "read_trusted_root_regular_v1", lambda *_a, **_kw: record)
    outputs = iter((f"{gpu}, 40960, 10240\n", f"{gpu}, 40960, 10239\n",
                    f"{gpu[:-1]}2, 40960, 19000\n", f"{gpu}, 40960, 11000\n{gpu}, 40960, 19000\n"))

    def observe(argv: tuple[str, ...], **_kwargs: object) -> SimpleNamespace:
        assert argv[1:3] == ("-i", gpu)
        return SimpleNamespace(stdout=next(outputs).encode("ascii"))

    monkeypatch.setattr(subprocess, "run", observe)
    monkeypatch.setattr(capacity_adapter.PosixHostDataStorageCapacityV1, "observe_capacity",
                        lambda _self: StorageCapacitySnapshotV1(100 * _GIB, 4_000_000))
    paths = PRODUCTION_DEPLOYMENT_PATHS_V1
    capacity_adapter.require_online_import_capacity_v1(paths)
    for reason in ("capacity_pending", "observation_unavailable", "observation_unavailable"):
        with pytest.raises(ImportCapacityUnavailable, match=reason):
            capacity_adapter.require_online_import_capacity_v1(paths)


def test_independent_knowledge_node_admits_from_its_own_volume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """分机部署在唤醒和领取时分别读取本地可用空间。"""
    record = b'{"storage_capacity_profile":"production","colocated_embedding_gpu":null}'
    monkeypatch.setattr(capacity_adapter, "read_trusted_root_regular_v1", lambda *_a, **_kw: record)
    amounts = iter([100, 70])
    monkeypatch.setattr(capacity_adapter.PosixHostDataStorageCapacityV1, "observe_capacity",
                        lambda _self: StorageCapacitySnapshotV1(next(amounts) * _GIB, 4_000_000))
    monkeypatch.setattr(capacity_adapter, "_local_gpu_sample", lambda _uuid: pytest.fail("业务机不应读取显卡"))
    capacity_adapter.require_online_import_capacity_v1(PRODUCTION_DEPLOYMENT_PATHS_V1)
    with pytest.raises(ImportCapacityUnavailable, match="storage_new_import_paused"):
        capacity_adapter.require_online_import_capacity_v1(PRODUCTION_DEPLOYMENT_PATHS_V1)


@pytest.mark.parametrize(
    ("available_bytes", "available_inodes", "tier"),
    [
        (90 * _GIB, 3_000_000, StorageCapacityTierV1.NORMAL),
        (90 * _GIB - 1, 3_000_000, StorageCapacityTierV1.IMPORTS_PAUSED),
        (60 * _GIB, 3_000_000, StorageCapacityTierV1.IMPORTS_PAUSED),
        (60 * _GIB - 1, 3_000_000, StorageCapacityTierV1.WRITES_BLOCKED),
        (45 * _GIB, 3_000_000, StorageCapacityTierV1.WRITES_BLOCKED),
        (45 * _GIB - 1, 3_000_000, StorageCapacityTierV1.EMERGENCY),
        (100 * _GIB, 2_999_999, StorageCapacityTierV1.IMPORTS_PAUSED),
        (100 * _GIB, 2_000_000, StorageCapacityTierV1.IMPORTS_PAUSED),
        (100 * _GIB, 1_999_999, StorageCapacityTierV1.WRITES_BLOCKED),
        (100 * _GIB, 1_000_000, StorageCapacityTierV1.WRITES_BLOCKED),
        (100 * _GIB, 999_999, StorageCapacityTierV1.EMERGENCY),
        (None, 3_000_000, StorageCapacityTierV1.EMERGENCY),
        (100 * _GIB, None, StorageCapacityTierV1.EMERGENCY),
        (-1, 3_000_000, StorageCapacityTierV1.EMERGENCY),
        (100 * _GIB, -1, StorageCapacityTierV1.EMERGENCY),
    ],
)
def test_storage_capacity_uses_stricter_byte_or_inode_tier(
    available_bytes: int | None,
    available_inodes: int | None,
    tier: StorageCapacityTierV1,
) -> None:
    """验证双资源阈值的严格小于语义及新导入、普通写的实际裁决。"""

    snapshot = StorageCapacitySnapshotV1(available_bytes, available_inodes)
    assert snapshot.tier is tier
    if tier is StorageCapacityTierV1.NORMAL:
        snapshot.require_new_import()
    else:
        with pytest.raises(StorageCapacityUnavailable, match="new_import_paused"):
            snapshot.require_new_import()
    if tier < StorageCapacityTierV1.WRITES_BLOCKED:
        snapshot.require_persistent_write()
    else:
        with pytest.raises(StorageCapacityUnavailable, match="persistent_writes_blocked"):
            snapshot.require_persistent_write()


def test_capacity_observes_available_blocks_and_inodes_on_given_fd(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证使用调用方稳定 FD 的可用块与可用 inode，不读取路径或总空闲块。"""

    seen: list[int] = []

    def observe(descriptor: int) -> SimpleNamespace:
        seen.append(descriptor)
        return SimpleNamespace(f_frsize=4096, f_bavail=90 * _GIB // 4096, f_favail=3_000_000)

    monkeypatch.setattr(os, "fstatvfs", observe, raising=False)
    result = capacity_adapter.observe_directory_capacity_v1(71)
    assert seen == [71]
    assert result == StorageCapacitySnapshotV1(90 * _GIB, 3_000_000)


@pytest.mark.parametrize("failure", ["missing_inodes", "read_error", "invalid_fragment"])
def test_capacity_probe_failure_is_emergency(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    """验证系统调用异常、缺失 inode 和无效块大小均不能形成健康观测。"""

    def observe(_descriptor: int) -> SimpleNamespace:
        if failure == "read_error":
            raise OSError("lost filesystem")
        if failure == "missing_inodes":
            return SimpleNamespace(f_frsize=4096, f_bavail=90 * _GIB)
        return SimpleNamespace(f_frsize=0, f_bavail=90 * _GIB, f_favail=3_000_000)

    monkeypatch.setattr(os, "fstatvfs", observe, raising=False)
    assert capacity_adapter.observe_directory_capacity_v1(71).tier is StorageCapacityTierV1.EMERGENCY


def test_cas_rejects_low_capacity_before_creating_first_digest_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证低容量检查早于新摘要父目录，避免被拒写入留下目录副作用。"""

    def missing(_descriptor: int, _name: str) -> Never:
        raise FileNotFoundError

    def forbid_mkdir(*_args: object, **_kwargs: object) -> Never:
        pytest.fail("低容量不得先创建 CAS 摘要目录")

    monkeypatch.setattr(cas_adapter, "_open_existing_directory", missing)
    monkeypatch.setattr(
        cas_adapter,
        "observe_directory_capacity_v1",
        lambda _descriptor, **_kwargs: StorageCapacitySnapshotV1(60 * _GIB - 1, 3_000_000),
    )
    monkeypatch.setattr(os, "mkdir", forbid_mkdir)
    with (
        pytest.raises(cas_adapter.ContentAddressedStoreUnavailable, match="persistent_writes_blocked"),
        cas_adapter._open_or_create_relative_parent(71, ("aa", "bb")),  # noqa: SLF001
    ):
        pytest.fail("低容量不应进入持久写正文")


def test_cas_unknown_root_capacity_does_not_become_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 CAS 运行环境不可用时不假设存在可用数据容量。"""

    def unavailable() -> Never:
        raise cas_adapter.ContentAddressedStoreUnavailable("filesystem unavailable")

    monkeypatch.setattr(cas_adapter, "_require_posix_runtime", unavailable)
    store = cas_adapter.PosixContentAddressedStore(
        root=Path("/srv/lyraflock-kb/cas/test"),
        path_policy=cas_adapter.Sha256TwoLevelContentAddressedPathPolicyV1(),
    )
    assert store.observe_capacity().tier is StorageCapacityTierV1.EMERGENCY


@pytest.mark.parametrize("root_changed", [False, True])
def test_host_capacity_uses_actual_data_fd_and_rejects_changed_root(
    monkeypatch: pytest.MonkeyPatch,
    root_changed: bool,
) -> None:
    """验证宿主只观测固定 data 根，读取后根名字失稳会推翻已取得的健康结果。"""

    seen: list[Path] = []

    @contextmanager
    def open_parent(path: Path, **_kwargs: object) -> Iterator[tuple[SimpleNamespace, str]]:
        seen.append(path)
        yield SimpleNamespace(descriptor=71), "capacity-observation"
        if root_changed:
            raise OSError("root name changed")

    monkeypatch.setattr(capacity_adapter, "open_trusted_root_parent_v1", open_parent)
    monkeypatch.setattr(
        capacity_adapter,
        "observe_directory_capacity_v1",
        lambda descriptor, **_kwargs: StorageCapacitySnapshotV1(100 * _GIB, 4_000_000) if descriptor == 71 else None,
    )
    result = capacity_adapter.PosixHostDataStorageCapacityV1().observe_capacity()
    assert seen == [Path("/srv/lyraflock-kb/capacity-observation")]
    assert result.tier is (StorageCapacityTierV1.EMERGENCY if root_changed else StorageCapacityTierV1.NORMAL)
