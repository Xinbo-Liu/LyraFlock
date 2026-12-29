"""验证共享 OCI 与本机 Docker 镜像身份的纯只读闭环。"""

from __future__ import annotations

import json
from hashlib import sha256

import pytest

from agent_contracts.deployment.oci import (
    ContainerImageIdentityError,
    ContainerImageIdentityFailureCodeV1,
    LinuxAmd64ManifestLockV1,
    LinuxAmd64OciLockV1,
    LocalLinuxAmd64ImageLockV1,
    immutable_reference_from_tag_v1,
    resolve_linux_amd64_oci_export_v1,
    verify_local_linux_amd64_image_v1,
    verify_oci_index_v1,
    verify_oci_manifest_v1,
)

_OTHER_MANIFEST_DIGEST = "sha256:" + "c" * 64
_IMAGE_ID = "sha256:" + "d" * 64


def _json_bytes_v1(value: object) -> bytes:
    """生成无歧义的紧凑 UTF-8 JSON 测试输入。"""

    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode()


def _digest_v1(value: bytes) -> str:
    """生成 Docker/OCI 使用的小写 SHA-256 文本。"""

    return "sha256:" + sha256(value).hexdigest()


def _fixture_v1() -> tuple[LinuxAmd64OciLockV1, LocalLinuxAmd64ImageLockV1, bytes, bytes, str]:
    """构造同一 platform manifest 贯穿 index、RepoDigest 与 inspect 的事实。"""

    manifest = _json_bytes_v1(
        {
            "config": {
                "digest": "sha256:" + "e" * 64,
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "size": 256,
            },
            "layers": [
                {
                    "digest": "sha256:" + "f" * 64,
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "size": 1024,
                }
            ],
            "schemaVersion": 2,
        }
    )
    manifest_digest = _digest_v1(manifest)
    index = _json_bytes_v1(
        {
            "manifests": [
                {
                    "digest": manifest_digest,
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "platform": {"architecture": "amd64", "os": "linux"},
                    "size": len(manifest),
                },
                {
                    "digest": _OTHER_MANIFEST_DIGEST,
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "platform": {"architecture": "arm64", "os": "linux"},
                    "size": len(manifest),
                },
            ],
            "schemaVersion": 2,
        }
    )
    immutable_reference = "postgres@" + manifest_digest
    oci_lock = LinuxAmd64OciLockV1(
        oci_index_digest=_digest_v1(index),
        linux_amd64_manifest_digest=manifest_digest,
    )
    local_lock = LocalLinuxAmd64ImageLockV1(
        immutable_reference=immutable_reference,
        linux_amd64_manifest_digest=manifest_digest,
    )
    inspection = json.dumps(
        [
            {
                "Architecture": "amd64",
                "Id": _IMAGE_ID,
                "Os": "linux",
                "RepoDigests": [immutable_reference],
            }
        ]
    )
    return oci_lock, local_lock, index, manifest, inspection


def test_production_verifiers_close_oci_and_local_linux_amd64_identity() -> None:
    """生产使用的三个窄入口共同核对 index、blob 与本机镜像检查事实。"""

    oci_lock, local_lock, index, manifest, raw_inspection = _fixture_v1()

    assert verify_oci_index_v1(oci_lock, index) == len(manifest)
    verify_oci_manifest_v1(oci_lock, manifest)
    verify_local_linux_amd64_image_v1(local_lock, raw_inspection)


def test_export_resolver_selects_exact_buildx_inner_index() -> None:
    """外层 Buildx index 只作为包装，记录身份取实际包含平台描述符的内层 index。"""

    lock, _, inner, manifest, _ = _fixture_v1()
    outer = _json_bytes_v1(
        {
            "schemaVersion": 2,
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.index.v1+json",
                    "digest": lock.oci_index_digest,
                    "size": len(inner),
                }
            ],
        }
    )
    selected, raw, size = resolve_linux_amd64_oci_export_v1(
        outer,
        read_index_blob=(
            lambda digest, length: inner if (digest, length) == (lock.oci_index_digest, len(inner)) else b""
        ),
    )
    assert selected == lock
    assert raw == inner
    assert size == len(manifest)
    direct, _, _ = resolve_linux_amd64_oci_export_v1(
        inner,
        read_index_blob=lambda _digest, _size: pytest.fail("直接索引不应读取嵌套 blob"),
    )
    assert direct == lock


def test_export_resolver_rejects_ambiguous_linux_amd64_platform() -> None:
    """同一平台出现两次时不能为构建记录挑选其中一项。"""

    _, _, inner, _, _ = _fixture_v1()
    changed = json.loads(inner)
    changed["manifests"].append(dict(changed["manifests"][0]))
    with pytest.raises(ContainerImageIdentityError) as captured:
        resolve_linux_amd64_oci_export_v1(
            _json_bytes_v1(changed),
            read_index_blob=lambda _digest, _size: pytest.fail("直接索引不应读取嵌套 blob"),
        )
    assert captured.value.code is ContainerImageIdentityFailureCodeV1.OCI_LINUX_AMD64_MANIFEST_NOT_UNIQUE


def test_fixed_platform_manifest_lock_does_not_require_or_claim_an_upstream_index() -> None:
    """单平台来源直接核原 manifest 字节，原 index 锁类型仍要求完整双摘要。"""
    original, _, _, manifest, _ = _fixture_v1()
    locked = LinuxAmd64ManifestLockV1(original.linux_amd64_manifest_digest)
    verify_oci_manifest_v1(locked, manifest)
    with pytest.raises(ContainerImageIdentityError):
        verify_oci_manifest_v1(locked, manifest + b"\n")
    with pytest.raises(ContainerImageIdentityError):
        LinuxAmd64OciLockV1("", locked.linux_amd64_manifest_digest)


@pytest.mark.parametrize(
    ("tagged_reference", "expected_repository"),
    [
        ("postgres:18.6-bookworm", "postgres"),
        ("registry.example:5000/platform/postgres:18.6-bookworm", "registry.example:5000/platform/postgres"),
    ],
)
def test_tagged_reference_normalizes_to_docker_repo_digest(
    tagged_reference: str,
    expected_repository: str,
) -> None:
    """Docker RepoDigests 去掉 tag，但 registry port 必须保留。"""

    manifest_digest = "sha256:" + "a" * 64

    assert immutable_reference_from_tag_v1(tagged_reference, manifest_digest=manifest_digest) == (
        f"{expected_repository}@{manifest_digest}"
    )


def test_index_rejects_a_second_linux_amd64_manifest() -> None:
    """即使预期 descriptor 只出现一次，也拒绝第二个 linux/amd64 manifest。"""

    oci_lock, _, index, _, _ = _fixture_v1()
    document = json.loads(index)
    document["manifests"].append(
        {
            "digest": _OTHER_MANIFEST_DIGEST,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "platform": {"architecture": "amd64", "os": "linux"},
            "size": 1,
        }
    )
    changed_index = _json_bytes_v1(document)
    changed_lock = LinuxAmd64OciLockV1(
        oci_index_digest=_digest_v1(changed_index),
        linux_amd64_manifest_digest=oci_lock.linux_amd64_manifest_digest,
    )

    with pytest.raises(ContainerImageIdentityError) as failure:
        verify_oci_index_v1(changed_lock, changed_index)

    assert failure.value.code is ContainerImageIdentityFailureCodeV1.OCI_LINUX_AMD64_MANIFEST_NOT_UNIQUE


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("mediaType", "application/octet-stream"),
        ("size", 0),
    ),
)
def test_index_rejects_invalid_linux_amd64_manifest_descriptor(field: str, value: object) -> None:
    """选中的 platform descriptor 必须携带精确媒体类型和正有界字节数。"""

    oci_lock, _, index, _, _ = _fixture_v1()
    document = json.loads(index)
    document["manifests"][0][field] = value
    changed_index = _json_bytes_v1(document)
    changed_lock = LinuxAmd64OciLockV1(
        oci_index_digest=_digest_v1(changed_index),
        linux_amd64_manifest_digest=oci_lock.linux_amd64_manifest_digest,
    )

    with pytest.raises(ContainerImageIdentityError) as failure:
        verify_oci_index_v1(changed_lock, changed_index)

    assert failure.value.code is ContainerImageIdentityFailureCodeV1.OCI_INDEX_INVALID


def test_verifier_rejects_unlocked_index_bytes_before_manifest_or_local_facts() -> None:
    """index 原始字节与锁不一致时立即失败关闭。"""

    oci_lock, _, index, _, _ = _fixture_v1()

    with pytest.raises(ContainerImageIdentityError) as failure:
        verify_oci_index_v1(oci_lock, index + b"\n")

    assert failure.value.code is ContainerImageIdentityFailureCodeV1.OCI_INDEX_DIGEST_MISMATCH


def test_manifest_rejects_unlocked_bytes() -> None:
    """platform manifest 原始字节与锁不一致时立即失败关闭。"""

    oci_lock, _, _, manifest, _ = _fixture_v1()

    with pytest.raises(ContainerImageIdentityError) as failure:
        verify_oci_manifest_v1(oci_lock, manifest + b"\n")

    assert failure.value.code is ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_DIGEST_MISMATCH


@pytest.mark.parametrize(
    ("field", "value", "failure_code"),
    [
        ("Id", "not-a-digest", ContainerImageIdentityFailureCodeV1.LOCAL_IMAGE_ID_INVALID),
        ("Os", "windows", ContainerImageIdentityFailureCodeV1.LOCAL_PLATFORM_MISMATCH),
        ("Architecture", "arm64", ContainerImageIdentityFailureCodeV1.LOCAL_PLATFORM_MISMATCH),
        (
            "RepoDigests",
            ["postgres@" + _OTHER_MANIFEST_DIGEST],
            ContainerImageIdentityFailureCodeV1.LOCAL_REPO_DIGEST_MISMATCH,
        ),
    ],
)
def test_verifier_rejects_mismatched_local_image_inspection(
    field: str,
    value: object,
    failure_code: ContainerImageIdentityFailureCodeV1,
) -> None:
    """本机 Image ID、OS、架构与 RepoDigest 任一不一致均失败关闭。"""

    _, local_lock, _, _, raw_inspection = _fixture_v1()
    rows = json.loads(raw_inspection)
    rows[0][field] = value

    with pytest.raises(ContainerImageIdentityError) as failure:
        verify_local_linux_amd64_image_v1(local_lock, json.dumps(rows))

    assert failure.value.code is failure_code


def test_manifest_preserves_repeated_layers_but_rejects_conflicting_blob_size() -> None:
    """有序层可重复引用同一物理 blob；同一摘要声明不同尺寸仍拒绝。"""
    original_lock, _, _, manifest, _ = _fixture_v1()
    document = json.loads(manifest)
    document["layers"].append(dict(document["layers"][0]))
    raw = _json_bytes_v1(document)
    lock = LinuxAmd64OciLockV1(original_lock.oci_index_digest, _digest_v1(raw))
    verify_oci_manifest_v1(lock, raw)
    assert json.loads(raw)["layers"] == document["layers"]
    assert len(document["layers"]) == 2
    document["layers"][1]["size"] += 1
    conflicting = _json_bytes_v1(document)
    lock = LinuxAmd64OciLockV1(original_lock.oci_index_digest, _digest_v1(conflicting))
    with pytest.raises(ContainerImageIdentityError) as failure:
        verify_oci_manifest_v1(lock, conflicting)
    assert failure.value.code is ContainerImageIdentityFailureCodeV1.OCI_MANIFEST_INVALID
