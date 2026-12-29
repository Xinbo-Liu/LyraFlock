"""使用有状态 API 替身验证产品发行闭合与失败恢复，不连接 GitHub 或 Registry。"""

from __future__ import annotations

import hashlib
import io
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import parse_qs, urlsplit

import pytest

from agent_contracts.deployment.package import PackageFile, decode_deployment_package
from agent_contracts.deployment.release import PRODUCT_VERIFICATION_SCHEMA
from scripts.assets import distribution, package_inputs, publication
from scripts.assets.files import AssetResult
from scripts.assets.groups import AssetFile, AssetGroup, AssetReference
from scripts.assets.locked_inputs import AssetPreparationError, decode_json
from tests.unit.deployment.artifacts.asset_test_support import _package
from tests.unit.deployment.package_test_support import package_archive_bytes

_VERSION = ".".join(("7", "8", "9"))
_SOURCE = "a" * 40


@pytest.fixture(autouse=True)
def product_origin_precondition(monkeypatch: pytest.MonkeyPatch) -> None:
    """状态机、归档及摘要用例固定来源前提；Git/原锁来源另由真实小型输入边界验证。"""
    from scripts.release import standard_package

    monkeypatch.setattr(standard_package, "verify_package_sources", lambda *_args, **_kwargs: None)


class ReleaseServer(distribution.GitHub):
    """保留服务端实际状态；响应丢失不撤销已经完成的发布或上传。"""

    def __init__(self, fault: str = "", *, provide_digest: bool = False) -> None:
        self.repository = "example/project"
        self.fault = fault
        self.provide_digest = provide_digest
        self.release: dict[str, Any] | None = None
        self.tag: str | None = None
        self.assets: dict[int, tuple[dict[str, Any], bytes]] = {}
        self.writes: list[tuple[str, str]] = []
        self.published_reads = 0
        self.upload_attempts: dict[str, int] = {}

    def metadata(self) -> dict[str, Any]:
        assert self.release is not None
        return {**self.release, "assets": [dict(item) for item, _raw in self.assets.values()]}

    def require_private(self, *, allow_missing_package: bool = False) -> bool:
        """此状态机替身使用已授权的私有仓库；API 可见性边界另有真实客户端测试。"""
        return True

    def json(self, path: str, *, method: str = "GET", document: Any = None) -> dict[str, Any]:
        if method != "GET":
            self.writes.append((method, path))
        if path.startswith("/commits/"):
            return {"sha": self.tag if path == f"/commits/v{_VERSION}" else _SOURCE}
        if path == f"/git/ref/tags/v{_VERSION}":
            if self.tag is None:
                raise package_inputs.DistributionError("release_not_found_or_not_authorized")
            return {"object": {"type": [] if self.fault == "tag_type" else "commit", "sha": self.tag}}
        if path == "/git/refs" and method == "POST":
            assert document == {"ref": f"refs/tags/v{_VERSION}", "sha": _SOURCE}
            self.tag = _SOURCE
            if self.fault == "tag_creation_reply_lost":
                raise package_inputs.DistributionError("release_http_422")
            return {"object": {"type": "commit", "sha": self.tag}}
        if path == "/releases" and method == "POST":
            self.release = {
                **document, "id": 3, "prerelease": False,
                "html_url": f"https://github.com/{self.repository}/releases/tag/v{_VERSION}",
            }
            if self.fault == "release_creation_reply_lost":
                raise package_inputs.DistributionError("release_http_422")
            return self.metadata()
        if path.startswith("/releases/assets/"):
            identifier = int(path.rsplit("/", 1)[1])
            if method == "DELETE":
                del self.assets[identifier]
                return {}
            if self.fault == "starter_became_uploaded":
                self.assets[identifier] = ({**self.assets[identifier][0], "state": "uploaded", "size": 4}, b"tool")
            return dict(self.assets[identifier][0])
        if path == f"/releases/tags/v{_VERSION}" or (path == "/releases/3" and method == "GET"):
            if self.release is None or (path.startswith("/releases/tags/") and self.release["draft"]):
                raise package_inputs.DistributionError("release_not_found_or_not_authorized")
            if not self.release["draft"]:
                self.published_reads += 1
                if self.fault in {"published_read_denied", "publish_reply_lost_then_read_denied"}:
                    raise package_inputs.DistributionError("authentication_denied")
            return self.metadata()
        assert path == "/releases/3" and method == "PATCH" and document == {"draft": False}
        assert self.release is not None
        self.release["draft"] = False
        if self.fault in {"publish_reply_lost", "publish_reply_lost_then_read_denied"}:
            raise package_inputs.DistributionError("release_network_failed")
        if self.fault == "published_member_missing":
            self.assets = {key: row for key, row in self.assets.items() if row[0]["name"] == "index.json"}
        return self.metadata()

    def request(self, path: str, **kwargs: Any) -> bytes:
        method = kwargs.get("method", "GET")
        if path.startswith("/releases?per_page="):
            return distribution.canonical_bytes([] if self.release is None else [self.metadata()])
        if method == "DELETE":
            self.writes.append((method, path))
            identifier = int(path.rsplit("/", 1)[1])
            assert self.assets[identifier][0]["state"] == "starter"
            assert self.assets[identifier][1] == b""
            del self.assets[identifier]
            return b""
        if method == "POST":
            self.writes.append((method, path))
            query = parse_qs(urlsplit(path).query)
            assert urlsplit(path).path == "/releases/3/assets"
            name = query["name"][0]
            payload = kwargs["payload"]
            if not isinstance(payload, bytes):
                payload = b"".join(payload)
                assert len(payload) == kwargs["payload_size"]
            identifier = max(self.assets, default=0) + 1
            self.assets[identifier] = ({
                "id": identifier, "name": name, "state": "uploaded", "size": len(payload),
                "label": query.get("label", [None])[0],
            }, payload)
            self.upload_attempts[name] = self.upload_attempts.get(name, 0) + 1
            if self.fault == "upload_reply_lost":
                raise package_inputs.DistributionError("release_network_failed")
            if self.fault == "upload_starter" and self.upload_attempts[name] == 1:
                self.assets[identifier] = ({**self.assets[identifier][0], "state": "starter", "size": 0}, b"")
                raise package_inputs.DistributionError("release_http_502")
            return distribution.canonical_bytes(self.assets[identifier][0])
        if path.startswith("/releases/3/assets?"):
            query = parse_qs(urlsplit(path).query)
            page, size = int(query["page"][0]), int(query["per_page"][0])
            items = [{**item, **({"digest": "sha256:" + hashlib.sha256(raw).hexdigest()}
                                if self.provide_digest else {})} for item, raw in self.assets.values()]
            return distribution.canonical_bytes(items[(page - 1) * size:page * size])
        assert path.startswith("/releases/assets/")
        if self.release is not None and not self.release["draft"]:
            if self.fault == "published_download_failed":
                raise package_inputs.DistributionError("release_network_failed")
            if self.fault == "published_content_differs":
                return b"x" + self.assets[int(path.rsplit("/", 1)[1])][1][1:]
            if self.fault == "tag_changed_during_final_download":
                self.tag = "b" * 40
            elif self.fault == "release_changed_during_final_download":
                self.release["id"] = 4
            elif self.fault == "member_changed_during_final_download":
                self.assets[99] = ({"id": 99, "name": "onsite.log", "state": "uploaded", "size": 1}, b"x")
        return self.assets[int(path.rsplit("/", 1)[1])][1]

    @contextmanager
    def _response(self, path: str, **kwargs: Any) -> Iterator[BinaryIO]:
        """下载沿真实客户端分块计算摘要；只替换返回 HTTP 正文的边界。"""
        with io.BytesIO(self.request(path, **kwargs)) as response:
            yield response


def package_archive(tmp_path: Path, groups: tuple[AssetGroup, ...] = ()) -> Path:
    """生成真实标准归档结构；管理载荷是静态样本，不将本测试解释为运行时验收。"""

    archive = tmp_path / "local-private-name.tar.gz"
    if not archive.exists():
        root = tmp_path / "package"
        package = replace(_package(root, groups), release_version=_VERSION)
        (root / "deploy/package.json").write_bytes(package.canonical_bytes())
        archive.write_bytes(package_archive_bytes(package, {
            item.path: (root / item.path).read_bytes() for item in package.files
        }))
        archive.with_name("local-private-name.json").write_bytes(package.canonical_bytes())
    return archive


@lru_cache(maxsize=128)
def product(tmp_path: Path, groups: tuple[AssetGroup, ...] = ()) -> publication.ProductArtifacts:
    """同一状态机恢复复用一次冻结对象，不为 HTTP 故障重复展开来源或扫描原件。"""
    return publication.freeze_product_artifacts((package_archive(tmp_path, groups),),
                                                source=_SOURCE, release_version=_VERSION,
                                                source_root=tmp_path / "source", asset_root=tmp_path)


def publish(client: ReleaseServer, tmp_path: Path, **options: Any) -> dict[str, Any]:
    """交付固定标准包和合成引导原件；远端状态由有状态 API 替身实际保留。"""
    attachment = tmp_path / "bootstrap.zip"
    if not attachment.exists():
        attachment.write_bytes(b"tool")
    return publication.publish_index(
        client, _SOURCE, options.pop("entries", []), release_version=_VERSION,
        attachments=[(attachment, hashlib.sha256(b"tool").hexdigest())], asset_root=tmp_path,
        product=options.pop("product", None) or product(tmp_path),
        **options,
    )


@pytest.mark.parametrize("fault", ("", "publish_reply_lost", "tag_creation_reply_lost", "release_creation_reply_lost"))
def test_release_completion_reads_actual_state_after_mutation_response(fault: str, tmp_path: Path) -> None:
    """创建或最终响应丢失时以同一对象完整回读决定结果，不重复生成发行。"""
    client = ReleaseServer(fault)
    result = publish(client, tmp_path)
    assert result["draft"] is False and client.published_reads > 0
    names = {item["name"] for item, _raw in client.assets.values()}
    assert {"bootstrap.zip", "index.json"} < names and len(names) == 4
    assert all("local-private-name" not in name for name in names)
    assert sum(path == "/releases" for _method, path in client.writes) == 1
    writes = list(client.writes)
    assert publish(client, tmp_path)["draft"] is False
    assert client.writes == writes


@pytest.mark.parametrize("scenario", ("fresh", "draft", "upload_reply_lost", "publish_reply_lost"))
def test_service_digest_closes_upload_resume_and_formal_retry_without_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    """服务端摘要闭合固定成员，上传或发布响应丢失也不下载相同大包。"""
    client = ReleaseServer(scenario if scenario.endswith("lost") else "", provide_digest=True)
    if scenario == "draft":
        _draft(client, tmp_path, complete=True)

    def unexpected_download(*_args: Any, **_kwargs: Any) -> str:
        pytest.fail("服务端摘要齐备时不应下载附件正文")

    monkeypatch.setattr(client, "download_digest", unexpected_download)
    assert publish(client, tmp_path)["draft"] is False
    writes = list(client.writes)
    assert publish(client, tmp_path)["draft"] is False
    assert client.writes == writes


@pytest.mark.parametrize("value", ("wrong", "sha256:bad", "sha512:" + "a" * 128, 1, {}, []))
def test_present_invalid_service_digest_is_a_conflict_without_download_or_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: Any,
) -> None:
    """摘要存在但格式或内容矛盾时失败，不以正确 label 或正文回退掩盖服务端冲突。"""
    client = ReleaseServer()
    _draft(client, tmp_path, complete=True)
    client.assets[1][0]["digest"] = value

    def unexpected_download(*_args: Any, **_kwargs: Any) -> str:
        pytest.fail("矛盾摘要必须直接拒绝")

    monkeypatch.setattr(client, "download_digest", unexpected_download)
    with pytest.raises(package_inputs.DistributionError, match="^release_already_exists_with_different_inputs$"):
        publish(client, tmp_path)
    assert client.writes == [] and client.release is not None and client.release["draft"] is True


@pytest.mark.parametrize("digest_field", (False, True), ids=("absent", "null"))
def test_missing_service_digest_retains_full_download_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, digest_field: bool,
) -> None:
    """摘要缺失或显式为空时，草稿、发布前和正式后均完整读取原正文。"""
    client = ReleaseServer()
    _draft(client, tmp_path, complete=True)
    if digest_field:
        for metadata, _raw in client.assets.values():
            metadata["digest"] = None
    downloads: list[str] = []
    original = client.download_digest

    def download(path: str, *, expected_size: int) -> str:
        downloads.append(path)
        return original(path, expected_size=expected_size)

    monkeypatch.setattr(client, "download_digest", download)
    assert publish(client, tmp_path)["draft"] is False
    assert len(downloads) == 3 * len(client.assets)  # 草稿、发布前、正式后三个现有边界。


@pytest.mark.parametrize("field", ("digest", "digest_removed", "id"))
def test_final_metadata_readback_rejects_service_digest_or_asset_identity_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str,
) -> None:
    """即使无需下载，最后一次成员回读仍拒绝摘要撤回、内容改变及同名对象替换。"""
    client = ReleaseServer(provide_digest=True)
    request = client.request
    formal_lists = 0

    def changed(path: str, **kwargs: Any) -> bytes:
        nonlocal formal_lists
        raw = request(path, **kwargs)
        if path.startswith("/releases/3/assets?") and client.release and not client.release["draft"]:
            formal_lists += 1
            if formal_lists == 2:
                rows = decode_json(b'{"rows":' + raw + b'}')["rows"]
                if field == "digest_removed":
                    del rows[0]["digest"]
                else:
                    rows[0][field] = 99 if field == "id" else "sha256:" + "b" * 64
                return distribution.canonical_bytes(rows)
        return raw

    monkeypatch.setattr(client, "request", changed)
    with pytest.raises(package_inputs.DistributionError, match="^release_already_exists_with_different_inputs$"):
        publish(client, tmp_path)
    assert client.release is not None and client.release["draft"] is False


@pytest.mark.parametrize("case", ("later_page", "duplicate_tag", "denied", "malformed", "incomplete", "changed"))
def test_draft_lookup_requires_complete_unique_authorized_listing(case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """列表格式、身份、唯一性或读取完整性不满足合同时拒绝，不把失败当作没有草稿或附件。"""
    client = ReleaseServer()
    client.release = {"id": 3, "tag_name": f"v{_VERSION}", "draft": True}
    unrelated = [{"id": i + 100, "tag_name": f"old-{i}", "draft": False} for i in range(100)]
    requests: list[str] = []
    malformed_response = b'{}'

    def listing(path: str, **_kwargs: Any) -> bytes:
        requests.append(path)
        if case == "denied":
            raise package_inputs.DistributionError("authentication_denied")
        if case == "malformed":
            return malformed_response
        if case == "incomplete" or (case == "later_page" and len(requests) == 1):
            return distribution.canonical_bytes(unrelated)
        rows = [dict(client.release or {})]
        if case == "duplicate_tag":
            rows.append({**rows[0], "id": 4})
        if case == "changed":
            assert client.release is not None
            client.release["tag_name"] = "another-tag"
        return distribution.canonical_bytes(rows)

    monkeypatch.setattr(client, "request", listing)
    if case == "incomplete":
        monkeypatch.setattr(publication, "_MAX_RELEASE_PAGES", 1)
    if case == "malformed":
        for raw in (b'{}', b'[],"unexpected":0'):
            malformed_response = raw
            with pytest.raises(package_inputs.DistributionError, match="release_response_invalid"):
                publication._read_release(client, f"v{_VERSION}")
            with pytest.raises(package_inputs.DistributionError, match="release_response_invalid"):
                publication.release_assets(client, 3, 0)
    elif case == "later_page":
        assert publication._read_release(client, f"v{_VERSION}") == client.metadata()
        assert len(requests) == 2
    else:
        reason = {"denied": "authentication_denied",
                  "incomplete": "release_listing_incomplete"}.get(case, "release_already_exists_with_different_inputs")
        with pytest.raises(package_inputs.DistributionError, match=reason):
            publication._read_release(client, f"v{_VERSION}")
    assert client.writes == []


@pytest.mark.parametrize("fault, status, moment", (
    ("published_read_denied", "published_verification_pending", None),
    ("publish_reply_lost_then_read_denied", "publication_unconfirmed", None),
    ("published_download_failed", "published_verification_pending", "before_upload"),
    ("published_download_failed", "published_verification_pending", "after_upload_reply_lost"),
    ("published_download_failed", "published_verification_pending", "before_starter_cleanup"),
    ("published_download_failed", "published_verification_pending", "before_starter_retry"),
    ("published_download_failed", "published_verification_pending", "before_final_check"),
    ("published_content_differs", "conflict", "before_starter_cleanup"),
))
def test_published_release_with_failed_readback_is_not_reported_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, status: str, moment: str | None,
) -> None:
    """观察到正式发布后只核验；网络失败保留发布事实，完整异内容仍报冲突。"""
    client = ReleaseServer(fault if moment is None else "")
    writes_at_publication: list[tuple[str, str]] | None = None
    if moment is not None:
        _draft(client, tmp_path, complete=True)
        complete_assets = dict(client.assets)
        pending_id = next(identifier for identifier, (metadata, _raw) in client.assets.items()
                          if metadata["name"] in product(tmp_path).payloads)
        if moment in {"before_upload", "after_upload_reply_lost", "before_starter_retry"}:
            del client.assets[pending_id]
        elif moment == "before_starter_cleanup":
            client.assets[pending_id] = ({**client.assets[pending_id][0], "state": "starter", "size": 0}, b"")
        if moment in {"after_upload_reply_lost", "before_starter_retry"}:
            client.fault = "upload_reply_lost" if moment == "after_upload_reply_lost" else "upload_starter"

        def complete_elsewhere() -> None:
            """同源发布者补齐冻结成员并正式发布，保留本调用至此的写操作。"""
            nonlocal writes_at_publication
            assert client.release is not None
            if moment != "after_upload_reply_lost":
                client.assets = dict(complete_assets)
            client.release["draft"] = False
            client.fault = fault
            writes_at_publication = list(client.writes)

        if moment in {"before_upload", "before_starter_cleanup", "before_starter_retry"}:
            operation_name = "_upload" if moment == "before_upload" else "_remove_starter"
            operation = getattr(publication, operation_name)

            def observe_formal_release(*args: Any, **kwargs: Any) -> Any:
                """在目标操作实际回读前改变服务端状态，保留该操作的真实身份检查。"""
                complete_elsewhere()
                return operation(*args, **kwargs)

            monkeypatch.setattr(publication, operation_name, observe_formal_release)
        elif moment == "after_upload_reply_lost":
            request = client.request

            def lose_upload_reply(path: str, **kwargs: Any) -> bytes:
                """上传已落地而响应丢失时，由外部发布者提交同一草稿。"""
                try:
                    return request(path, **kwargs)
                except package_inputs.DistributionError:
                    if kwargs.get("method") == "POST":
                        complete_elsewhere()
                    raise

            monkeypatch.setattr(client, "request", lose_upload_reply)
        else:
            read = client.json

            def publish_before_final_check(path: str, **kwargs: Any) -> dict[str, Any]:
                """成员齐备后的最终状态回读观察到外部正式发布。"""
                if path == "/releases/3" and kwargs.get("method", "GET") == "GET":
                    assert client.release is not None
                    if client.release["draft"]:
                        complete_elsewhere()
                return read(path, **kwargs)

            monkeypatch.setattr(client, "json", publish_before_final_check)

    expected = "release_already_exists_with_different_inputs" if status == "conflict" else f"release_{status}"
    with pytest.raises(package_inputs.DistributionError, match=f"^{expected}$") as raised:
        publish(client, tmp_path)
    if status == "conflict":
        assert not isinstance(raised.value, publication.PublicationPending)
    else:
        assert isinstance(raised.value, publication.PublicationPending)
        assert raised.value.status == status
    assert client.release is not None and client.release["draft"] is False
    if moment is not None:
        assert writes_at_publication is not None and client.writes == writes_at_publication
    writes = list(client.writes)
    client.fault = ""
    assert publish(client, tmp_path)["draft"] is False
    assert client.writes == writes


def _draft(
    client: ReleaseServer, tmp_path: Path, *, state: str = "uploaded", payload: bytes = b"tool", complete: bool = False,
    entries: Sequence[Mapping[str, str]] = (),
) -> None:
    """以固定产物清单构造草稿，不调用发布状态机生成待恢复现场。"""
    digest = hashlib.sha256(b"tool").hexdigest()
    raw = distribution.canonical_bytes({
        "schema": package_inputs.INDEX_SCHEMA, "repository": client.repository, "source_commit": _SOURCE,
        "release_version": _VERSION, "groups": list(entries), "artifacts": sorted([*product(tmp_path).records, {
            "name": "bootstrap.zip", "kind": "bootstrap", "size_bytes": 4, "sha256": digest,
        }], key=lambda item: item["name"]),
    })
    client.tag = _SOURCE
    client.release = {
        "id": 3, "tag_name": f"v{_VERSION}", "name": f"lyraflock {_VERSION}",
        "body": "产品索引固定源码、平台制品及资源摘要。\n\n索引 SHA-256: " + hashlib.sha256(raw).hexdigest(),
        "draft": True, "prerelease": False,
        "html_url": f"https://github.com/{client.repository}/releases/tag/v{_VERSION}",
    }
    client.assets[1] = ({
        "id": 1, "name": "bootstrap.zip", "label": digest, "state": state, "size": len(payload),
    }, payload)
    if complete:
        sources = {name: member.source for name, member in product(tmp_path).payloads.items()}
        sources[package_inputs.INDEX_NAME] = raw
        for name, source in sources.items():
            content = source if isinstance(source, bytes) else source.read_bytes()
            identifier = len(client.assets) + 1
            client.assets[identifier] = ({
                "id": identifier, "name": name, "label": hashlib.sha256(content).hexdigest(),
                "state": "uploaded", "size": len(content),
            }, content)


def test_draft_resume_uploads_only_missing_frozen_member(tmp_path: Path) -> None:
    """已上传同字节成员保持原对象，只补缺少的包、描述与索引后正式发布。"""
    client = ReleaseServer()
    _draft(client, tmp_path)
    assert publish(client, tmp_path)["draft"] is False
    assert "bootstrap.zip" not in client.upload_attempts
    assert len(client.upload_attempts) == 3 and set(client.upload_attempts.values()) == {1}
    assert client.assets[1][1] == b"tool"


@pytest.mark.parametrize("conflict", (
    "bytes", "same_size_bytes", "body", "tag", "unknown_member", "foreign_starter", "empty_uploaded", "uploaded_label",
    "asset_state", "tag_type",
))
def test_conflicting_draft_is_preserved_without_remote_write(tmp_path: Path, conflict: str) -> None:
    """异字节、异意图、非法元数据和来源不明的占位均不能被恢复路径覆盖或删除。"""
    client = ReleaseServer()
    _draft(client, tmp_path)
    assert client.release is not None
    if conflict == "bytes":
        client.assets[1] = ({**client.assets[1][0], "size": 5}, b"other")
    elif conflict == "same_size_bytes":
        client.assets[1] = (client.assets[1][0], b"evil")
    elif conflict == "body":
        client.release["body"] = "another intent"
    elif conflict == "tag":
        client.tag = "b" * 40
    elif conflict == "tag_type":
        client.fault = "tag_type"
    elif conflict == "unknown_member":
        client.assets[1][0]["name"] = "onsite.log"
    elif conflict == "asset_state":
        client.assets[1][0]["state"] = []
    elif conflict == "foreign_starter":
        client.assets[1] = ({**client.assets[1][0], "state": "starter", "size": 0, "label": None}, b"")
    elif conflict == "uploaded_label":
        client.assets[1][0]["label"] = "onsite note"
    else:
        client.assets[1] = ({**client.assets[1][0], "size": 0}, b"")
    with pytest.raises(package_inputs.DistributionError, match="release_(source_mismatch|already_exists)"):
        publish(client, tmp_path)
    assert client.writes == []


@pytest.mark.parametrize("fault", ("upload_reply_lost", "upload_starter"))
def test_upload_recovery_uses_observed_state_and_only_removes_owned_empty_starter(tmp_path: Path, fault: str) -> None:
    """丢失上传响应复用原对象；502 的已证明空占位只在同版本互斥中删除后再传一次。"""
    client = ReleaseServer(fault)
    assert publish(client, tmp_path)["draft"] is False
    attempts = 2 if fault == "upload_starter" else 1
    assert len(client.upload_attempts) == 4 and set(client.upload_attempts.values()) == {attempts}
    assert sum(method == "DELETE" for method, _path in client.writes) == (4 if attempts == 2 else 0)


def test_starter_changed_to_uploaded_between_observations_cannot_be_deleted(tmp_path: Path) -> None:
    """同一附件对象已经产生字节时，即便原来是空占位，也保留现场并停止。"""
    client = ReleaseServer("starter_became_uploaded")
    _draft(client, tmp_path, state="starter", payload=b"")
    with pytest.raises(package_inputs.DistributionError, match="release_already_exists_with_different_inputs"):
        publish(client, tmp_path)
    assert all(method not in {"DELETE", "PATCH"} for method, _path in client.writes)
    assert client.assets[1][1] == b"tool"


def test_publication_lock_rejects_overlap_before_remote_mutations(tmp_path: Path) -> None:
    """共享协调资产根中的另一发布持有者不能并发恢复同一产品版本。"""
    client = ReleaseServer()
    with (
        publication._publication_lock(tmp_path, client.repository, f"v{_VERSION}"),
        pytest.raises(package_inputs.DistributionError, match="^publication_in_progress$"),
    ):
        publish(client, tmp_path)
    assert client.writes == []


def test_published_release_missing_a_frozen_member_remains_a_conflict(tmp_path: Path) -> None:
    """成功发布响应不能替代附件闭合；正式对象缺成员时禁止补写。"""
    client = ReleaseServer("published_member_missing")
    with pytest.raises(package_inputs.DistributionError, match="release_already_exists_with_different_inputs"):
        publish(client, tmp_path)
    writes = list(client.writes)
    client.fault = ""
    with pytest.raises(package_inputs.DistributionError, match="release_already_exists_with_different_inputs"):
        publish(client, tmp_path)
    assert client.writes == writes


@pytest.mark.parametrize("fault", (
    "tag_changed_during_final_download", "release_changed_during_final_download",
    "member_changed_during_final_download",
))
def test_final_download_cannot_hide_changed_source_release_or_member_set(tmp_path: Path, fault: str) -> None:
    """下载期间的远端漂移必须在成功前重闭合身份和成员元数据，不再次下载大附件。"""
    client = ReleaseServer(fault)
    with pytest.raises(package_inputs.DistributionError, match="release_(source_mismatch|already_exists)"):
        publish(client, tmp_path)


@pytest.mark.parametrize("moment", (
    "before_upload",
    pytest.param("after_send_lost", marks=pytest.mark.skipif(
        os.name != "posix", reason="本例须实际改写已打开原件；Windows 排他句柄禁止该漂移",
    )),
))
def test_local_attachment_drift_cannot_be_recovered_as_a_lost_upload_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str,
) -> None:
    """本地输入漂移即使已产生远端字节也停止草稿，不套用网络失联的成功恢复路径。"""
    client = ReleaseServer("upload_reply_lost" if moment == "after_send_lost" else "")
    if moment == "before_upload":
        upload = client.upload_file

        def changed(path: str, source: Path, *, size: int, digest: str) -> None:
            source.write_bytes(b"evil")
            upload(path, source, size=size, digest=digest)

        monkeypatch.setattr(client, "upload_file", changed)
    else:
        request = client.request

        def changed_after_send(path: str, **kwargs: Any) -> bytes:
            try:
                return request(path, **kwargs)
            except package_inputs.DistributionError:
                if kwargs.get("method") == "POST" and "name=bootstrap.zip" in path:
                    (tmp_path / "bootstrap.zip").write_bytes(b"evil")
                raise

        monkeypatch.setattr(client, "request", changed_after_send)
    with pytest.raises(package_inputs.DistributionError, match="release_attachment_changed"):
        publish(client, tmp_path)
    assert client.release is not None and client.release["draft"] is True
    assert all(method != "PATCH" for method, _path in client.writes)


class ResourceRegistry(distribution.Oras):
    """保留 manifest、blob 与可变产品标签，提供真实固定摘要关系的微型 OCI 服务。"""

    def __init__(self, *, lose_tag_reply: bool = False, group: Mapping[str, str] | None = None) -> None:
        self.group = dict(group or {"platform": "linux/amd64", "module": "toolchain/sample", "input_id": "f" * 64})
        self.blobs = {"sha256:" + hashlib.sha256(raw).hexdigest(): raw for raw in (b"{}", b"resource")}
        self.layer = "sha256:" + hashlib.sha256(b"resource").hexdigest()
        self.manifest = distribution.canonical_bytes({
            "schemaVersion": 2, "artifactType": distribution.ARTIFACT_TYPE,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {"mediaType": "application/vnd.oci.empty.v1+json",
                       "digest": "sha256:" + hashlib.sha256(b"{}").hexdigest(), "size": 2},
            "layers": [{"mediaType": distribution.LAYER_TYPE, "digest": self.layer, "size": 8,
                        "annotations": {"org.opencontainers.image.title": name, "io.lyraflock.asset.mode": "0644"}}
                       for name in ("one", "two")],
            "annotations": {
                **{f"io.lyraflock.asset.{key}": self.group[field] for key, field in
                   (("platform", "platform"), ("module", "module"), ("input", "input_id"))},
                "org.opencontainers.image.source": "https://github.com/example/project",
            },
        })
        self.digest = "sha256:" + hashlib.sha256(self.manifest).hexdigest()
        self.reference = "ghcr.io/example/project-assets@" + self.digest
        self.tags: dict[str, str] = {}
        self.writes: list[tuple[str, ...]] = []
        self.blob_reads: list[str] = []
        self.lose_tag_reply = lose_tag_reply
        self.denied = False

    def raw(self, arguments: Sequence[str], **_kwargs: Any) -> bytes:
        if self.denied:
            raise package_inputs.DistributionError("registry_authentication_denied")
        if arguments[0] == "tag":
            self.writes.append(tuple(arguments))
            assert arguments[1] == self.reference
            self.tags[arguments[2]] = self.digest
            if self.lose_tag_reply:
                raise package_inputs.DistributionError("registry_operation_failed")
            return b""
        if arguments[0] == "manifest":
            reference = arguments[-1]
            digest = self.digest if reference == self.reference else self.tags.get(reference.rsplit(":", 1)[1])
            if digest is None:
                raise package_inputs.DistributionError("registry_artifact_missing")
            if "--descriptor" in arguments:
                return distribution.canonical_bytes({"digest": digest, "size": len(self.manifest)})
            assert reference == self.reference
            return self.manifest
        assert arguments[:3] == ["blob", "fetch", "--descriptor"]
        digest = arguments[-1].rsplit("@", 1)[1]
        self.blob_reads.append(digest)
        if digest not in self.blobs:
            raise package_inputs.DistributionError("registry_artifact_missing")
        return distribution.canonical_bytes({"digest": digest, "size": len(self.blobs[digest])})


def _resource_options(
    registry: ResourceRegistry, prepare: Callable[[], None],
) -> dict[str, Any]:
    return {"registry": registry, "prepare_resources": prepare,
            "entries": [{**registry.group, "artifact": registry.reference}]}


@pytest.mark.parametrize("field", ("source", "version", "description"))
def test_package_publication_refuses_mismatched_product_inputs_before_remote_access(
    tmp_path: Path, field: str,
) -> None:
    product(tmp_path)
    archive = tmp_path / "local-private-name.tar.gz"
    source, version = _SOURCE, _VERSION
    if field == "source":
        source = "b" * 40
    elif field == "version":
        version = "8.0.0"
    else:
        description = tmp_path / "local-private-name.json"
        document = decode_json(description.read_bytes())
        document["recipe_digest"] = "e" * 64
        description.write_bytes(distribution.canonical_bytes(document) + b"\n")
    with pytest.raises((ValueError, package_inputs.DistributionError), match="(identity|digest)_mismatch"):
        publication.freeze_product_artifacts((archive,), source=source, release_version=version,
                                             source_root=tmp_path / "source", asset_root=tmp_path)


@pytest.mark.parametrize("mutation", ("none", "source", "private_field"))
def test_release_verification_summary_keeps_source_scope_and_only_positive_fields(
    tmp_path: Path, mutation: str,
) -> None:
    product(tmp_path)
    canary = "site-private-host-fixture"
    summary = {
        "schema": PRODUCT_VERIFICATION_SCHEMA, "purpose": "product_release", "source_commit": _SOURCE,
        "outcome": "failure", "exit_code": 1, "coverage_mode": "none", "validation_complete": False,
        "gate_counts": {"passed": 0, "failed": 1, "skipped": 0}, "checks": {}, "missing_reports": [],
        "reason_codes": ["VALIDATION_FAILED"],
    }
    if mutation == "source":
        summary["source_commit"] = "b" * 40
    elif mutation == "private_field":
        summary["hostname"] = canary
    path = tmp_path / f"{canary}.json"
    path.write_bytes(distribution.canonical_bytes(summary))
    if mutation != "none":
        with pytest.raises((ValueError, package_inputs.DistributionError), match="(verification|fields)"):
            publication.freeze_product_artifacts((tmp_path / "local-private-name.tar.gz",), source=_SOURCE,
                                                 release_version=_VERSION, verification_summary=path,
                                                 source_root=tmp_path / "source", asset_root=tmp_path)
        return
    prepared = publication.freeze_product_artifacts(
        (tmp_path / "local-private-name.tar.gz",), source=_SOURCE,
        release_version=_VERSION, verification_summary=path,
        source_root=tmp_path / "source", asset_root=tmp_path,
    )
    client = ReleaseServer()
    assert publish(client, tmp_path, product=prepared)["draft"] is False
    contents = {item["name"]: raw for item, raw in client.assets.values()}
    assert decode_json(contents["product-verification.json"]) == summary
    assert all(canary.encode() not in raw for raw in contents.values())
    assert not any(canary in name for name in contents)


@pytest.mark.parametrize("mutation", ("input", "source"))
def test_product_archive_validates_frozen_requirements_in_the_same_archive_pass(
    tmp_path: Path, mutation: str,
) -> None:
    references = (AssetReference.from_value("git", "source_commit", "b" * 40),) if mutation == "source" else (
        AssetReference.from_value("release/supply-chain.lock.json", "sample", "fixed"),
    )
    group = AssetGroup.from_inputs("linux/amd64", "toolchain/sample", (
        AssetFile("member", hashlib.sha256(b"resource").hexdigest()),
    ), references)
    archive = package_archive(tmp_path, (group,))
    if mutation == "input":
        description = tmp_path / "local-private-name.json"
        package = decode_deployment_package(description.read_bytes())
        relative = package.resources[0]["requirements"]
        path = tmp_path / "package" / relative
        requirement = decode_json(path.read_bytes())
        requirement["files"][0]["digest"] = "e" * 64
        raw = distribution.canonical_bytes(requirement) + b"\n"
        path.write_bytes(raw)
        member = PackageFile(relative, hashlib.sha256(raw).hexdigest(), len(raw), False)
        package = replace(package, files=tuple(member if item.path == relative else item for item in package.files))
        description.write_bytes(package.canonical_bytes())
        (tmp_path / "package/deploy/package.json").write_bytes(package.canonical_bytes())
        archive.write_bytes(package_archive_bytes(package, {
            item.path: (tmp_path / "package" / item.path).read_bytes() for item in package.files
        }))
    with pytest.raises(AssetPreparationError, match=f"package_resource_{mutation}_mismatch"):
        publication.freeze_product_artifacts((archive,), source=_SOURCE, release_version=_VERSION,
                                             source_root=tmp_path / "source", asset_root=tmp_path)


@pytest.mark.parametrize("available", (False, True))
def test_package_resources_must_match_the_same_product_index_before_oci_writes(
    tmp_path: Path, available: bool,
) -> None:
    group = AssetGroup.from_inputs("linux/amd64", "toolchain/sample", tuple(
        AssetFile(name, hashlib.sha256(b"resource").hexdigest(), maximum_bytes=8) for name in ("one", "two")
    ), (AssetReference.from_value("release/supply-chain.lock.json", "sample", "fixed"),))
    prepared = product(tmp_path, (group,))
    client = ReleaseServer()
    if not available:
        with pytest.raises(package_inputs.DistributionError, match="release_package_resource_missing"):
            publish(client, tmp_path, product=prepared)
        assert client.writes == []
        return
    registry = ResourceRegistry(group={"platform": group.platform, "module": group.module, "input_id": group.input_id})
    assert publish(client, tmp_path, product=prepared, **_resource_options(registry, lambda: None))["draft"] is False
    assert len(registry.writes) == 1


@pytest.mark.parametrize("available", (False, True))
def test_publish_preview_requires_the_same_package_resource_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], available: bool,
) -> None:
    """此处仅隔离源码/包预审前提；实际 CLI 选择与预览必须执行同一覆盖判断。"""
    from scripts.assets import __main__ as cli

    required = AssetGroup.from_inputs("linux/amd64", "toolchain/sample", (
        AssetFile("member", hashlib.sha256(b"resource").hexdigest()),
    ), (AssetReference.from_value("release/supply-chain.lock.json", "sample", "fixed"),))
    prepared = product(tmp_path, (required,))
    selected = required if available else replace(required, module="toolchain/another")
    monkeypatch.setattr(distribution, "source_identity", lambda *_args, **_kwargs: _SOURCE)
    monkeypatch.setattr(distribution, "repository_identity", lambda *_args: "example/project")
    monkeypatch.setattr(distribution, "product_release_version", lambda *_args: _VERSION)
    monkeypatch.setattr(cli, "read_catalog", lambda *_args: {
        "platforms": {"linux/amd64": {}}, "modules": {selected.module: {}},
    })
    monkeypatch.setattr(cli, "plan_groups", lambda *_args, **_kwargs: (selected,))
    monkeypatch.setattr(cli.Preparation, "observe", lambda _self, group: (group, (AssetResult("member", "ready"),)))
    monkeypatch.setattr(publication, "freeze_product_artifacts", lambda *_args, **_kwargs: prepared)
    assert cli.main([
        "publish", "--source-root", str(tmp_path / "source"), "--asset-root", str(tmp_path / "assets"),
        "--platform", "linux/amd64", "--module", selected.module,
        "--package", str(tmp_path / "local-private-name.tar.gz"), "--dry-run",
    ]) == (0 if available else 1)
    report = decode_json(capsys.readouterr().out.encode())
    if not available:
        assert report["reason"] == "release_package_resource_missing"
    assert not (tmp_path / "assets").exists()


@pytest.mark.parametrize("lose_tag_reply", (False, True))
def test_resource_publication_is_inside_frozen_draft_and_formal_retry_is_read_only(
    tmp_path: Path, lose_tag_reply: bool,
) -> None:
    client, registry = ReleaseServer(), ResourceRegistry(lose_tag_reply=lose_tag_reply)
    preparations: list[bool] = []

    def prepare() -> None:
        assert client.release is not None and client.release["draft"] is True
        preparations.append(True)
        verification = distribution.BlobVerification(registry, "ghcr.io/example/project-assets")
        verification.require_many({digest: len(raw) for digest, raw in registry.blobs.items()})

    options = _resource_options(registry, prepare)
    assert publish(client, tmp_path, **options)["draft"] is False
    assert preparations == [True]
    assert len(registry.writes) == 1
    assert registry.tags == {publication.product_resource_tag(_VERSION, registry.group): registry.digest}
    # 准备、发布前和正式后分别核验；同组重复层在各阶段只查询一次。
    assert registry.blob_reads.count(registry.layer) == 3
    writes = (list(client.writes), list(registry.writes))
    assert publish(client, tmp_path, **options)["draft"] is False
    assert registry.blob_reads.count(registry.layer) == 4  # 新调用不能沿用上次成功结果。
    assert preparations == [True] and (client.writes, registry.writes) == writes
    options["entries"] = [{**options["entries"][0], "input_id": "e" * 64}]
    with pytest.raises(package_inputs.DistributionError, match="release_already_exists_with_different_inputs"):
        publish(client, tmp_path, **options)
    assert preparations == [True] and (client.writes, registry.writes) == writes


def test_resource_preparation_cannot_hide_deleted_blob_before_publication(tmp_path: Path) -> None:
    """准备中验真的 blob 随后被删除时保持草稿，不能等正式发布后才发现缺件。"""
    client, registry = ReleaseServer(), ResourceRegistry()

    def prepare() -> None:
        verification = distribution.BlobVerification(registry, "ghcr.io/example/project-assets")
        verification.require_many({digest: len(raw) for digest, raw in registry.blobs.items()})
        del registry.blobs[registry.layer]

    with pytest.raises(package_inputs.DistributionError, match="^release_resource_incomplete$"):
        publish(client, tmp_path, **_resource_options(registry, prepare))
    assert client.release is not None and client.release["draft"] is True
    assert not client.assets and not registry.writes
    assert all(method != "PATCH" for method, _path in client.writes)


@pytest.mark.parametrize("state", ("complete", "missing_tag", "changed_identity"))
def test_resource_preparation_rechecks_release_before_creating_product_tags(tmp_path: Path, state: str) -> None:
    """资源准备期间远端转为正式状态时只读核验，不能补写产品标签或沿用另一发行身份。"""
    client, registry = ReleaseServer(), ResourceRegistry()
    entries = [{**registry.group, "artifact": registry.reference}]
    writes_at_publication: list[tuple[str, str]] = []

    def prepare() -> None:
        """模拟外部发布者完成相同附件，产品标签按各分支保留实际完整或缺失状态。"""
        _draft(client, tmp_path, complete=True, entries=entries)
        assert client.release is not None
        client.release["draft"] = False
        if state == "complete":
            registry.tags[publication.product_resource_tag(_VERSION, registry.group)] = registry.digest
        elif state == "changed_identity":
            client.release["id"] = 4
        writes_at_publication.extend(client.writes)

    options = _resource_options(registry, prepare)
    if state == "complete":
        assert publish(client, tmp_path, **options)["draft"] is False
    else:
        reason = ("release_resource_incomplete" if state == "missing_tag"
                  else "release_already_exists_with_different_inputs")
        with pytest.raises(package_inputs.DistributionError, match=f"^{reason}$"):
            publish(client, tmp_path, **options)
    assert writes_at_publication and client.writes == writes_at_publication
    assert registry.writes == []


@pytest.mark.parametrize("fault", ("missing_blob", "missing_tag", "wrong_tag", "authentication"))
def test_formal_release_requires_resource_closure_and_never_repairs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    client, registry = ReleaseServer(), ResourceRegistry()
    preparations: list[bool] = []
    request = client.json

    def after_publish(path: str, **kwargs: Any) -> dict[str, Any]:
        result = request(path, **kwargs)
        if kwargs.get("method") == "PATCH":
            if fault == "missing_blob":
                del registry.blobs[registry.layer]
            elif fault == "missing_tag":
                registry.tags.clear()
            elif fault == "wrong_tag":
                registry.tags[publication.product_resource_tag(_VERSION, registry.group)] = "sha256:" + "b" * 64
            else:
                registry.denied = True
        return result

    monkeypatch.setattr(client, "json", after_publish)
    options = _resource_options(registry, lambda: preparations.append(True))
    reason = "release_published_verification_pending" if fault == "authentication" else "release_resource_"
    with pytest.raises(package_inputs.DistributionError, match=reason):
        publish(client, tmp_path, **options)
    assert client.release is not None and client.release["draft"] is False
    writes = (list(client.writes), list(registry.writes))
    with pytest.raises(package_inputs.DistributionError, match=reason):
        publish(client, tmp_path, **options)
    assert preparations == [True] and (client.writes, registry.writes) == writes


def test_conflicting_product_resource_tag_stops_before_upload_callback(tmp_path: Path) -> None:
    client, registry = ReleaseServer(), ResourceRegistry()
    registry.tags[publication.product_resource_tag(_VERSION, registry.group)] = "sha256:" + "b" * 64
    prepared: list[bool] = []
    with pytest.raises(package_inputs.DistributionError, match="release_resource_conflict"):
        publish(client, tmp_path, **_resource_options(registry, lambda: prepared.append(True)))
    assert not prepared and not registry.writes
