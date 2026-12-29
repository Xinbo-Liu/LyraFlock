"""按同一产品身份冻结发行成员，以远端完整回读确认发布和恢复结果。"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import cached_property, partial
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from agent_contracts.deployment.package import DeploymentPackage, decode_deployment_package
from agent_contracts.deployment.release import parse_product_verification
from agent_contracts.foundation.strict_json import loads_strict_json
from scripts.assets.distribution import (
    ARTIFACT_TYPE,
    MAX_LAYER_BYTES,
    BlobVerification,
    GitHub,
    Oras,
    canonical_bytes,
    file_layers,
    group_manifest,
    manifest_descriptor,
    release_transfer_failed,
)
from scripts.assets.files import asset_path
from scripts.assets.groups import AssetGroup
from scripts.assets.locked_inputs import (
    AssetPreparationError,
    canonical_digest,
    decode_json,
    read_bytes,
    regular_digest,
)
from scripts.assets.package_inputs import (
    INDEX_NAME,
    INDEX_SCHEMA,
    MAX_INDEX_BYTES,
    MAX_RELEASE_ASSET_BYTES,
    DistributionError,
    decode_package_resource,
    validate_index,
)
from scripts.common.deployment_package import verify_package_archive
from scripts.common.release_identity import require_document_contract_version

if TYPE_CHECKING:
    from deploy.control_plane.contracts import CommandRunner

_CONFLICT = "release_already_exists_with_different_inputs"
_NOT_FOUND = "release_not_found_or_not_authorized"
_MAX_RELEASE_PAGES = 100


class PublicationPending(DistributionError):
    """保存已观察到的发布事实；远端回读核验失败不能改报未发布或成功。"""

    def __init__(self, *, published: bool) -> None:
        self.status = "published_verification_pending" if published else "publication_unconfirmed"
        super().__init__(f"release_{self.status}")


@dataclass(frozen=True)
class _Payload:
    """小型机器文档保留字节，大型原件仅冻结路径、精确大小和摘要。"""

    source: Path | bytes
    size: int
    digest: str


@dataclass(frozen=True)
class ProductArtifacts:
    """本次已验真的包归档及小型描述；同一组固定字节可供预览和正式发布使用。"""

    source: str
    version: str
    packages: tuple[DeploymentPackage, ...]
    payloads: Mapping[str, _Payload]
    records: tuple[Mapping[str, Any], ...]


def require_product_resources(product: ProductArtifacts, entries: Sequence[Mapping[str, str]]) -> None:
    """预览与提交使用同一资源覆盖关系；只比较已冻结身份，不重读包或资产正文。"""

    identities = {(entry["platform"], entry["module"], entry["input_id"]) for entry in entries}
    if any((resource["platform"], resource["module"], resource["input_id"]) not in identities
           for package in product.packages for resource in package.resources):
        raise DistributionError("release_package_resource_missing")


def freeze_product_artifacts(
    packages: Sequence[Path], *, source: str, release_version: str, source_root: Path, asset_root: Path,
    verification_summary: Path | None = None, runner: CommandRunner | None = None,
) -> ProductArtifacts:
    """逐包闭合原始来源、归档与独立描述，验证摘要只投影受控源码事实。"""

    from scripts.release.standard_package import verify_package_sources

    if not packages:
        raise DistributionError("release_package_required")
    payloads: dict[str, _Payload] = {}
    descriptions = []
    originals: list[tuple[Path, bytes, DeploymentPackage]] = []
    records: list[Mapping[str, Any]] = []
    variants = set()

    def include(name: str, payload: _Payload, kind: str, **fields: Any) -> None:
        if name in payloads or name == INDEX_NAME:
            raise DistributionError("release_attachment_name_conflict")
        payloads[name] = payload
        records.append({"name": name, "kind": kind, "size_bytes": payload.size, "sha256": payload.digest, **fields})

    if verification_summary is not None:
        summary = parse_product_verification(decode_json(read_bytes(verification_summary, max_bytes=MAX_INDEX_BYTES)))
        if summary["source_commit"] != source:
            raise DistributionError("release_verification_source_mismatch")
        raw = canonical_bytes(summary) + b"\n"
        include("product-verification.json", _Payload(raw, len(raw), hashlib.sha256(raw).hexdigest()),
                "verification-summary")
    for archive in packages:
        archive = archive.absolute()
        if archive.suffixes[-2:] != [".tar", ".gz"]:
            raise DistributionError("release_package_archive_invalid")
        if not 0 < archive.lstat().st_size <= MAX_RELEASE_ASSET_BYTES:
            raise DistributionError("release_attachment_size_invalid")
        description = archive.with_name(archive.name.removesuffix(".tar.gz") + ".json")
        raw = read_bytes(description, max_bytes=MAX_INDEX_BYTES)
        package = decode_deployment_package(raw)
        if raw != package.canonical_bytes():
            raise DistributionError("release_package_description_invalid")
        if package.source["commit"] != source or package.release_version != release_version:
            raise DistributionError("release_package_identity_mismatch")
        platform = package.platform
        variant = (platform["os"], platform["architecture"], platform["runtime_mode"], tuple(sorted(package.modules)))
        if variant in variants:
            raise DistributionError("release_package_variant_duplicate")
        variants.add(variant)
        originals.append((archive, raw, package))
    verify_package_sources(tuple(package for _archive, _raw, package in originals),
                           source_root=source_root, asset_root=asset_root, runner=runner)
    for archive, raw, package in originals:
        platform = package.platform
        consumers = {
            resource["requirements"]: partial(decode_package_resource, resource=resource, source_commit=source)
            for resource in package.resources
        }
        observed, digest, size = verify_package_archive(
            archive, expected_description_sha256=package.description_digest, metadata_consumers=consumers,
        )
        if observed != package or size > MAX_RELEASE_ASSET_BYTES:
            raise DistributionError("release_package_description_invalid")
        # 名称仅由产品身份派生，发行描述不带入本机文件名或目录。
        stem = (f"lyraflock-{release_version}-{platform['os']}-{platform['architecture']}-{platform['runtime_mode']}-"
                f"{canonical_digest(sorted(package.modules))[:16]}")
        include(stem + ".json", _Payload(raw, len(raw), package.description_digest), "package-description")
        include(stem + ".tar.gz", _Payload(archive, size, digest), "runtime-package",
                platform=dict(platform), modules=list(package.modules), description_sha256=package.description_digest)
        descriptions.append(package)
    return ProductArtifacts(source, release_version, tuple(descriptions), MappingProxyType(payloads), tuple(records))


@dataclass(frozen=True)
class _Intent:
    """本次提交的固定字节；草稿正文绑定根索引摘要，不包含现场说明。"""

    source: str
    version: str
    payloads: Mapping[str, _Payload]
    groups: Sequence[Mapping[str, str]]
    registry: Oras | None
    prepare_resources: Callable[[], None] | None

    @property
    def tag(self) -> str:
        return f"v{self.version}"

    @cached_property
    def fields(self) -> dict[str, str]:
        digest = self.payloads[INDEX_NAME].digest
        return {
            "tag_name": self.tag,
            "name": f"lyraflock {self.version}",
            "body": "产品索引固定源码、平台制品及资源摘要。\n\n索引 SHA-256: " + digest,
        }


def product_resource_tag(version: str, group: Mapping[str, str]) -> str:
    """资源标签只从产品版本和组身份派生；下载仍固定不可变摘要。"""
    version = require_document_contract_version(f"v{version}")
    suffix = canonical_digest({"platform": group["platform"], "module": group["module"]})
    tag = f"{version}-{suffix}"
    if len(tag) > 128:
        raise DistributionError("release_resource_tag_invalid")
    return tag


def _check_existing_resource_tags(client: GitHub, intent: _Intent) -> None:
    """上传前拒绝已被其它内容占用的产品标签；缺失标签由草稿完整验真后创建。"""
    if intent.registry is None:
        return
    registry = f"ghcr.io/{client.repository.lower()}-assets"
    for group in intent.groups:
        tag = product_resource_tag(intent.version, group)
        try:
            binding = manifest_descriptor(intent.registry, f"{registry}:{tag}")
        except DistributionError as error:
            if str(error) == "registry_artifact_missing":
                continue
            raise
        if f"{registry}@{binding['digest']}" != group["artifact"]:
            raise DistributionError("release_resource_conflict")


def _verify_resources(client: GitHub, intent: _Intent, *, create_tags: bool) -> None:
    """核对原 manifest、必需 blob 和产品标签；正式发行仅执行只读命令。"""
    if not intent.groups:
        return
    registry_client = intent.registry
    if registry_client is None:
        raise DistributionError("release_resource_client_required")
    registry = f"ghcr.io/{client.repository.lower()}-assets"
    verification = BlobVerification(registry_client, registry)
    blobs: dict[str, int] = {}
    tags: dict[str, tuple[str, str, int]] = {}
    try:
        client.require_private()
        for group in intent.groups:
            reference = group["artifact"]
            descriptor = manifest_descriptor(registry_client, reference)
            raw = registry_client.raw(["manifest", "fetch", reference])
            digest = "sha256:" + hashlib.sha256(raw).hexdigest()
            if (len(raw) > MAX_INDEX_BYTES or reference != f"{registry}@{digest}"
                    or descriptor.get("digest") != digest or type(descriptor.get("size")) is not int
                    or descriptor["size"] != len(raw)):
                raise DistributionError("release_resource_conflict")
            manifest = decode_json(raw)
            if manifest.get("schemaVersion") != 2 or not isinstance(manifest.get("layers"), list):
                raise DistributionError("release_resource_conflict")
            if manifest.get("artifactType") == ARTIFACT_TYPE:

                identity = AssetGroup(group["platform"], group["module"], group["input_id"], (), ())
                if manifest != group_manifest(identity, file_layers(manifest), client.repository):
                    raise DistributionError("release_resource_conflict")
            for blob in [manifest.get("config"), *manifest["layers"]]:
                if (not isinstance(blob, dict) or not isinstance(blob.get("digest"), str)
                        or re.fullmatch(r"sha256:[0-9a-f]{64}", blob["digest"]) is None
                        or type(blob.get("size")) is not int or not 0 <= blob["size"] <= MAX_LAYER_BYTES):
                    raise DistributionError("release_resource_conflict")
                if blob["digest"] in blobs:
                    if blobs[blob["digest"]] != blob["size"]:
                        raise DistributionError("release_resource_conflict")
                    continue
                blobs[blob["digest"]] = blob["size"]
            tag = product_resource_tag(intent.version, group)
            if tag in tags:
                raise DistributionError("release_resource_conflict")
            tags[tag] = (reference, digest, len(raw))
        # 所有 manifest 和成员尺寸先闭合；发布前后各自重新核验，避免准备后的删除被缓存掩盖。
        verification.require_many(blobs)
        for tag, (reference, digest, size) in tags.items():
            tagged = f"{registry}:{tag}"
            try:
                binding = manifest_descriptor(registry_client, tagged)
            except DistributionError as error:
                if str(error) != "registry_artifact_missing" or not create_tags:
                    raise
                # 标签写入响应丢失时只回读同一标签，不覆盖或重新推送 manifest。
                with suppress(DistributionError):
                    registry_client.run(["tag", reference, tag])
                binding = manifest_descriptor(registry_client, tagged)
            if binding.get("digest") != digest or binding.get("size") != size:
                raise DistributionError("release_resource_conflict")
    except (AssetPreparationError, ValueError, KeyError, TypeError) as error:
        raise DistributionError("release_resource_conflict") from error
    except DistributionError as error:
        if str(error) == "registry_artifact_missing":
            raise DistributionError("release_resource_incomplete") from error
        if str(error) in {
            "registry_descriptor_invalid", "registry_blob_identity_mismatch", "registry_manifest_invalid",
        }:
            raise DistributionError("release_resource_conflict") from error
        raise


@contextmanager
def _publication_lock(asset_root: Path, repository: str, tag: str) -> Iterator[None]:
    """同一协调资产根内按仓库和产品版本互斥；进程退出由内核释放。"""
    path = asset_path(asset_root, f".releases/{repository}/publish-{tag}.lock", create_parent=True)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        identity = os.fstat(descriptor)
        if not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1:
            raise DistributionError("publication_lock_invalid")
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise DistributionError("publication_in_progress") from error
        if not os.path.samestat(identity, path.stat(follow_symlinks=False)):
            raise DistributionError("publication_lock_changed")
        yield
    finally:
        os.close(descriptor)


def _read_release(client: GitHub, tag: str) -> dict[str, Any] | None:
    """已发布版本按 tag 快速读取；草稿由有界列表定位并按唯一 ID 回读。"""
    try:
        return client.json(f"/releases/tags/{tag}")
    except DistributionError as error:
        if str(error) != _NOT_FOUND:
            raise
    # GitHub 的按 tag 接口只返回正式发行，404 不能证明同名草稿不存在。
    match: dict[str, Any] | None = None
    identifiers: set[int] = set()
    for page in range(1, _MAX_RELEASE_PAGES + 1):
        raw = client.request(f"/releases?per_page=100&page={page}")
        try:
            rows = loads_strict_json(raw.decode("utf-8"))
        except ValueError as error:
            raise DistributionError("release_response_invalid") from error
        if not isinstance(rows, list) or len(rows) > 100:
            raise DistributionError("release_response_invalid")
        for row in rows:
            if (not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0
                    or row["id"] in identifiers or not isinstance(row.get("tag_name"), str)
                    or type(row.get("draft")) is not bool):
                raise DistributionError("release_response_invalid")
            identifiers.add(row["id"])
            if row["tag_name"] == tag:
                if match is not None:
                    raise DistributionError(_CONFLICT)
                match = row
        if len(rows) < 100:
            if match is None:
                return None
            current = client.json(f"/releases/{match['id']}")
            if current.get("id") != match["id"] or current.get("tag_name") != tag:
                raise DistributionError(_CONFLICT)
            return current
    # 未读完列表时不能猜测不存在，否则可能创建第二个同名草稿。
    raise DistributionError("release_listing_incomplete")


def _require_identity(release: Mapping[str, Any], intent: _Intent, expected_id: int | None = None) -> int:
    if (
        any(release.get(key) != value for key, value in intent.fields.items())
        or type(release.get("id")) is not int or release["id"] <= 0
        or (expected_id is not None and release["id"] != expected_id)
        or type(release.get("draft")) is not bool or release.get("prerelease") is not False
    ):
        raise DistributionError(_CONFLICT)
    return int(release["id"])


def _require_tag(client: GitHub, intent: _Intent, *, create: bool) -> None:
    try:
        binding = client.json(f"/git/ref/tags/{intent.tag}")
    except DistributionError as error:
        if str(error) != _NOT_FOUND or not create:
            raise
        try:
            client.json("/git/refs", method="POST", document={"ref": f"refs/tags/{intent.tag}", "sha": intent.source})
        except DistributionError as creation_error:
            binding = client.json(f"/git/ref/tags/{intent.tag}")
            if not binding:
                raise creation_error
        else:
            binding = client.json(f"/git/ref/tags/{intent.tag}")
    target = binding.get("object")
    if not isinstance(target, dict) or target.get("type") not in ("commit", "tag"):
        raise DistributionError("release_source_mismatch")
    commit = target.get("sha") if target["type"] == "commit" else client.json(f"/commits/{intent.tag}").get("sha")
    if commit != intent.source:
        raise DistributionError("release_source_mismatch")


def release_assets(client: GitHub, release_id: int, limit: int) -> dict[str, dict[str, Any]]:
    """分页读取实际成员；重复、额外或无法识别的附件均不由发布器覆盖。"""
    result: dict[str, dict[str, Any]] = {}
    identifiers: set[int] = set()
    page = 1
    while True:
        raw = client.request(f"/releases/{release_id}/assets?per_page=100&page={page}")
        try:
            rows = loads_strict_json(raw.decode("utf-8"))
        except ValueError as error:
            raise DistributionError("release_response_invalid") from error
        if not isinstance(rows, list) or len(rows) > 100:
            raise DistributionError("release_response_invalid")
        for row in rows:
            if (
                not isinstance(row, dict) or not isinstance(row.get("name"), str)
                or type(row.get("id")) is not int or row["id"] <= 0 or row["id"] in identifiers
                or row["name"] in result or type(row.get("size")) is not int or row["size"] < 0
                or row.get("state") not in ("starter", "uploaded")
            ):
                raise DistributionError(_CONFLICT)
            result[row["name"]] = row
            identifiers.add(row["id"])
            if len(result) > limit:
                raise DistributionError(_CONFLICT)
        if len(rows) < 100:
            return result
        page += 1


def _verify_members(
    client: GitHub, release: Mapping[str, Any], intent: _Intent, *, complete: bool,
) -> dict[str, dict[str, Any]]:
    release_id = _require_identity(release, intent)
    members = release_assets(client, release_id, len(intent.payloads))
    if not set(members) <= set(intent.payloads) or (complete and set(members) != set(intent.payloads)):
        raise DistributionError(_CONFLICT)
    for name, asset in members.items():
        payload = intent.payloads[name]
        if asset.get("label") != payload.digest:
            raise DistributionError(_CONFLICT)
        if asset["state"] == "starter":
            if complete or asset["size"] != 0:
                raise DistributionError(_CONFLICT)
            continue
        if asset["size"] != payload.size:
            raise DistributionError(_CONFLICT)
        # digest 是 GitHub 计算的内容证明；label 仍只用于确认本发布意图，不能替代它。
        remote_digest = asset.get("digest")
        if remote_digest is not None:
            if not isinstance(remote_digest, str) or remote_digest != "sha256:" + payload.digest:
                raise DistributionError(_CONFLICT)
            continue
        # 缺少服务端摘要时完整核验正文，不能仅凭大小或上传响应推断成功。
        try:
            observed = client.download_digest(f"/releases/assets/{asset['id']}", expected_size=payload.size)
        except DistributionError as error:
            if str(error) in {"release_size_exceeded", "release_size_mismatch"}:
                raise DistributionError(_CONFLICT) from error
            raise
        if observed != payload.digest:
            raise DistributionError(_CONFLICT)
    return members


def _remove_starter(client: GitHub, release_id: int, intent: _Intent, asset: Mapping[str, Any]) -> bool:
    """仅清理本草稿的空占位；已正式发布时返回 True，交由调用者停止写入并核验。"""
    current = client.json(f"/releases/{release_id}")
    _require_identity(current, intent, release_id)
    if not current["draft"]:
        return True
    observed = client.json(f"/releases/assets/{asset['id']}")
    keys = ("id", "name", "size", "state", "label")
    if any(observed.get(key) != asset.get(key) for key in keys) or observed.get("state") != "starter":
        raise DistributionError(_CONFLICT)
    client.request(f"/releases/assets/{asset['id']}", method="DELETE")
    return False


def _upload(client: GitHub, release_id: int, intent: _Intent, name: str) -> bool:
    """上传固定成员并返回是否观察到正式发布；草稿只重试一次已确认的空占位。"""
    payload = intent.payloads[name]
    path = f"/releases/{release_id}/assets?name={quote(name)}&label={payload.digest}"
    retried = False
    while True:
        current = client.json(f"/releases/{release_id}")
        _require_identity(current, intent, release_id)
        if not current["draft"]:
            return True
        try:
            if isinstance(payload.source, bytes):
                client.request(path, method="POST", payload=payload.source, upload=True)
            else:
                client.upload_file(path, payload.source, size=payload.size, digest=payload.digest)
            return False
        except DistributionError as error:
            if not release_transfer_failed(error):
                raise
            current = client.json(f"/releases/{release_id}")
            _require_identity(current, intent, release_id)
            if not current["draft"]:
                return True
            members = _verify_members(client, current, intent, complete=False)
            asset = members.get(name)
            if asset is None:
                raise
            if asset["state"] == "uploaded":
                return False
            if retried:
                raise
            if _remove_starter(client, release_id, intent, asset):
                return True
            retried = True


def _finish(
    client: GitHub, intent: _Intent, release_id: int, *, published: bool,
    mutation_error: DistributionError | None = None,
) -> dict[str, Any]:
    """最终读取不再写远端；已正式发布的未知结果只恢复核验。"""
    try:
        release = _read_release(client, intent.tag)
        if release is None:
            raise DistributionError(_NOT_FOUND)
        _require_identity(release, intent, release_id)
        published = published or not release["draft"]
        if release["draft"]:
            raise DistributionError("release_publish_not_completed") from mutation_error
        _require_tag(client, intent, create=False)
        members = _verify_members(client, release, intent, complete=True)
        _verify_resources(client, intent, create_tags=False)
        current = client.json(f"/releases/{release_id}")
        _require_identity(current, intent, release_id)
        if current["draft"]:
            raise DistributionError(_CONFLICT)
        observed = release_assets(client, release_id, len(intent.payloads))
        keys = ("id", "name", "size", "state", "label", "digest")
        if set(observed) != set(members) or any(
            tuple(asset.get(key) for key in keys) != tuple(observed[name].get(key) for key in keys)
            for name, asset in members.items()
        ):
            raise DistributionError(_CONFLICT)
        _require_tag(client, intent, create=False)
        return current
    except DistributionError as error:
        if str(error) in {
            _CONFLICT, "release_source_mismatch", "release_publish_not_completed",
            "release_resource_conflict", "release_resource_incomplete",
        }:
            raise
        raise PublicationPending(published=published) from error


def _publish(client: GitHub, intent: _Intent) -> dict[str, Any]:
    if client.json(f"/commits/{intent.source}").get("sha") != intent.source:
        raise DistributionError("source_commit_unavailable")
    release = _read_release(client, intent.tag)
    if release is not None:
        release_id = _require_identity(release, intent)
        if not release["draft"]:
            return _finish(client, intent, release_id, published=True)
    _require_tag(client, intent, create=True)
    if release is None:
        try:
            client.json("/releases", method="POST", document={
                **intent.fields, "target_commitish": intent.source, "draft": True, "prerelease": False,
            })
        except DistributionError:
            release = _read_release(client, intent.tag)
            if release is None:
                raise
        else:
            release = _read_release(client, intent.tag)
        if release is None:
            raise DistributionError("release_creation_unconfirmed")
    release_id = _require_identity(release, intent)
    if not release["draft"]:
        return _finish(client, intent, release_id, published=True)
    members = _verify_members(client, release, intent, complete=False)
    _check_existing_resource_tags(client, intent)
    if intent.prepare_resources is not None:
        intent.prepare_resources()
    current = client.json(f"/releases/{release_id}")
    _require_identity(current, intent, release_id)
    if not current["draft"]:
        return _finish(client, intent, release_id, published=True)
    _verify_resources(client, intent, create_tags=True)
    for name in intent.payloads:
        asset = members.get(name)
        if asset is not None:
            if asset["state"] == "uploaded":
                continue
            if _remove_starter(client, release_id, intent, asset):
                return _finish(client, intent, release_id, published=True)
        if _upload(client, release_id, intent, name):
            return _finish(client, intent, release_id, published=True)
    current = client.json(f"/releases/{release_id}")
    _require_identity(current, intent, release_id)
    if not current["draft"]:
        return _finish(client, intent, release_id, published=True)
    _verify_members(client, current, intent, complete=True)
    _require_tag(client, intent, create=False)
    published = False
    mutation_error = None
    try:
        response = client.json(f"/releases/{release_id}", method="PATCH", document={"draft": False})
        published = response.get("id") == release_id and response.get("draft") is False
    except DistributionError as error:
        mutation_error = error
    return _finish(client, intent, release_id, published=published, mutation_error=mutation_error)


def publish_index(
    client: GitHub,
    source: str,
    entries: Sequence[Mapping[str, str]],
    *,
    release_version: str,
    asset_root: Path,
    product: ProductArtifacts,
    attachments: Sequence[tuple[Path, str]] = (),
    registry: Oras | None = None,
    prepare_resources: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """冻结全部成员后创建或恢复草稿；正式对象仅在逐项回读相同后幂等返回。

    同一版本的所有发布进程须共用协调资产根。产品包来自同次冻结，额外引导原件只接受原锁摘要，
    同版本异源码、异成员或异字节均停止，不修改正式发行来补齐缺失内容。
    """
    tag = require_document_contract_version(f"v{release_version}")
    if (product.source, product.version) != (source, release_version):
        raise DistributionError("release_package_identity_mismatch")
    require_product_resources(product, entries)
    if entries and registry is None:
        raise DistributionError("release_resource_client_required")
    payloads: dict[str, _Payload] = dict(product.payloads)
    records = list(product.records)
    if len(attachments) + len(payloads) >= 1000:
        raise DistributionError("release_attachment_count_exceeded")
    for attachment, digest in attachments:
        if attachment.name in payloads or attachment.name == INDEX_NAME:
            raise DistributionError("release_attachment_name_conflict")
        size = attachment.lstat().st_size
        if not 0 < size <= MAX_RELEASE_ASSET_BYTES:
            raise DistributionError("release_attachment_size_invalid")
        if regular_digest(attachment, maximum_bytes=MAX_RELEASE_ASSET_BYTES, expected_bytes=size) != digest:
            raise DistributionError("release_attachment_hash_mismatch")
        payloads[attachment.name] = _Payload(attachment, size, digest)
        records.append({"name": attachment.name, "kind": "bootstrap", "size_bytes": size, "sha256": digest})
    document: dict[str, Any] = {
        "schema": INDEX_SCHEMA,
        "repository": client.repository,
        "source_commit": source,
        "release_version": release_version,
        "groups": sorted(entries, key=lambda entry: (entry["platform"], entry["module"], entry["input_id"])),
        "artifacts": sorted(records, key=lambda item: item["name"]),
    }
    raw = canonical_bytes(document)
    document = validate_index(raw, repository=client.repository, source=source, release_version=release_version)
    payloads[INDEX_NAME] = _Payload(raw, len(raw), hashlib.sha256(raw).hexdigest())
    with _publication_lock(asset_root, client.repository, tag):
        intent = _Intent(source, release_version, payloads, document["groups"], registry, prepare_resources)
        return _publish(client, intent)
