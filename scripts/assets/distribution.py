"""以产品 Release 索引绑定源码和制品，以固定摘要消费资源；网络仅由显式操作启用。"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import shutil
import stat
import subprocess
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Any, BinaryIO
from urllib.parse import quote, urlsplit

from scripts.assets.files import (
    _copy_source,
    asset_path,
    checked_root,
    find_previous_file,
    previous_group_roots,
    read_bytes,
)
from scripts.assets.groups import AssetFile, AssetGroup, AssetManifest
from scripts.assets.locked_inputs import (
    AssetPreparationError,
    decode_json,
    safe_relative_path,
)
from scripts.assets.package_inputs import (
    _COMMIT,
    _REPOSITORY,
    _SHA,
    INDEX_NAME,
    INDEX_SCHEMA,
    MAX_INDEX_BYTES,
    MAX_RELEASE_ASSET_BYTES,
    DistributionError,
    load_package_index,
    package_index_path,
    validate_index,
)
from scripts.common.install_source_identity import git_hidden_entries_match_commit, git_source_environment
from scripts.common.release_identity import load_release_identity, require_document_contract_version
from scripts.common.source_urls import parse_https_source
from scripts.common.stable_file_input import StableFileInputError, StableFileReader, consume_stable_regular_file

if TYPE_CHECKING:
    from agent_contracts.deployment.package import DeploymentPackage
    from scripts.assets.project_images import ProjectContext

__all__ = [
    "ARTIFACT_TYPE", "MAX_LAYER_BYTES", "BlobVerification", "GitHub", "Oras", "authenticated_oras", "canonical_bytes",
    "credential", "file_layers", "freeze_group_manifest", "group_manifest", "load_index", "manifest_descriptor",
    "product_release_version", "pull_group", "push_group", "release_transfer_failed", "repository_identity",
    "retain_package_index", "selected_release", "source_identity",
]

ARTIFACT_TYPE = "application/vnd.lyraflock.offline-assets.raw.v1"
LAYER_TYPE = "application/vnd.lyraflock.offline-assets.file.v1.raw"
MAX_LAYER_BYTES = 8 * 1024**3


def release_transfer_failed(error: DistributionError) -> bool:
    """只有远端传输结果可由对象回读恢复；本地输入失败不能套用该路径。"""
    return str(error) in {"release_network_failed", "authentication_denied"} or str(error).startswith("release_http_")


def _asset_git_identity_command(root: Path, arguments: tuple[str, ...]) -> tuple[str, ...]:
    """只构造源码、仓库和明确标签的身份读取，不接受写入、历史猜测或任意 Git 参数。"""
    if arguments not in {
        ("rev-parse", "HEAD"),
        ("status", "--porcelain", "--untracked-files=all"),
        ("remote", "get-url", "origin"),
        ("ls-files", "-v", "-z", "--", "."),
        ("config", "--type=bool", "--default=true", "--get", "core.symlinks"),
        ("config", "--type=bool", "--default=true", "--get", "core.filemode"),
    } and not (
        len(arguments) == 2 and arguments[0] == "rev-parse"
        and re.fullmatch(
            r"refs/tags/v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\."
            r"(?:0|[1-9][0-9]*)\^\{commit\}", arguments[1],
        ) is not None
    ) and not (
        len(arguments) == 5 and arguments[:4] == ("ls-tree", "-r", "-z", "--full-tree")
        and _COMMIT.fullmatch(arguments[4]) is not None
    ) and not (
        len(arguments) == 4 and arguments[0] == "hash-object" and arguments[2] == "--"
        and (arguments[1] == "--no-filters" or arguments[1].startswith("--path="))
    ):
        raise DistributionError("git_identity_command_invalid")
    return ("git", "-C", str(root), *arguments)


def _git(root: Path, *arguments: str) -> str:
    """按 UTF-8 解码原始输出并保留路径与 NUL；命令失败不回显可能含凭据的配置。"""
    command = _asset_git_identity_command(root, arguments)
    result = subprocess.run(
        command,
        capture_output=True,
        check=False,
        env=git_source_environment(root, os.environ),
    )
    if result.returncode:
        raise DistributionError("git_identity_unavailable")
    return result.stdout.decode("utf-8")


def source_identity(root: Path, *, clean: bool = False) -> str:
    """发布核对真实工作树及索引隐藏条目；普通读取仅固定当前完整提交。

    参数:
        root（Path）表示当前命令指定的源码检出根。
        clean（bool）表示为真时拒绝任何已跟踪或未跟踪的源码变更。

    返回:
        str: 当前完整的 40 位源码提交 SHA。
    """
    commit = _git(root, "rev-parse", "HEAD").removesuffix("\n")
    if _COMMIT.fullmatch(commit) is None:
        raise DistributionError("source_commit_invalid")
    if clean and (
        _git(root, "status", "--porcelain", "--untracked-files=all")
        or not git_hidden_entries_match_commit(
            root.absolute(), commit, read_git=lambda arguments: _git(root, *arguments),
        )
    ):
        raise DistributionError("source_not_clean")
    return commit


def repository_identity(root: Path, explicit: str | None = None) -> str:
    """从当前检出的 GitHub origin 推导发布归属，显式选择也必须与之相同。

    参数:
        root（Path）表示当前命令指定的源码检出根。
        explicit（str | None）表示显式指定的 GitHub owner/name；必须匹配 origin。

    返回:
        str: 与当前来源绑定的规范 GitHub owner/name。
    """
    remote = _git(root, "remote", "get-url", "origin").removesuffix("\n")
    if remote.startswith("git@github.com:"):
        repository = remote.removeprefix("git@github.com:").removesuffix(".git")
    else:
        parsed = urlsplit(remote)
        if parsed.scheme != "https" or parsed.netloc != "github.com" or parsed.query or parsed.fragment:
            raise DistributionError("repository_invalid")
        repository = parsed.path.removeprefix("/").removesuffix(".git")
    if _REPOSITORY.fullmatch(repository) is None:
        raise DistributionError("repository_invalid")
    if explicit is not None:
        if _REPOSITORY.fullmatch(explicit) is None:
            raise DistributionError("repository_invalid")
        if explicit.casefold() != repository.casefold():
            raise DistributionError("repository_mismatch")
    return repository.lower()


def product_release_version(root: Path) -> str:
    """从所选源码的唯一发布身份读取产品版本，不独立维护资源版本。"""
    try:
        return load_release_identity(root / "release/current.json", repository_root=root).release_version
    except (OSError, ValueError) as error:
        raise DistributionError("release_identity_invalid") from error


def selected_release(root: Path, explicit: str | None = None) -> tuple[str, str]:
    """选择声明的产品版本；显式标签须使用规范产品版本，不搜索分支历史。

    参数:
        root（Path）表示当前命令指定的源码检出根。
        explicit（str | None）表示明确的规范产品标签；为空时读取源码发布身份。

    返回:
        tuple[str, str]: 唯一发行标签及其绑定的完整源码提交。
    """
    tag = explicit if explicit is not None else f"v{product_release_version(root)}"
    try:
        require_document_contract_version(tag)
    except ValueError as error:
        raise DistributionError("release_tag_invalid") from error
    source = _git(root, "rev-parse", f"refs/tags/{tag}^{{commit}}").removesuffix("\n")
    if _COMMIT.fullmatch(source) is None:
        raise DistributionError("release_source_mismatch")
    return tag, source


def credential() -> str:
    """只从受控环境或正常工具授权读取凭据，既不输出也不加入子进程参数。

    返回:
        str: 只供当前工具认证使用、不得记录的令牌。
    """
    for key in ("LYRAFLOCK_ASSET_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        value = os.environ.get(key)
        if value:
            return value
    if shutil.which("gh"):
        result = subprocess.run(["gh", "auth", "token", "--hostname", "github.com"], capture_output=True, check=False)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.decode().strip()
    git_result = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        text=True,
        capture_output=True,
        check=False,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"},
    )
    if git_result.returncode == 0:
        values = dict(line.split("=", 1) for line in git_result.stdout.splitlines() if "=" in line)
        if values.get("password"):
            return values["password"]
    raise DistributionError("authentication_required")


class _ReleaseRedirect(urllib.request.HTTPRedirectHandler):
    """附件只转向 GitHub HTTPS CDN，跨主机不传 Authorization。"""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        """重建无凭据请求，拒绝响应指定任意新来源或降级到 HTTP。"""
        target = parse_https_source(newurl)
        if (target is None or target.hostname not in {"api.github.com", "release-assets.githubusercontent.com"}
                or target.port not in (None, 443)):
            fp.close()
            raise DistributionError("release_redirect_rejected")
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if request is not None and target.hostname != "api.github.com":
            request.remove_header("Authorization")
        return request


class GitHub:
    """只访问指定仓库的 GitHub API；不存在、无权限和网络失败分别报告。"""

    def __init__(self, repository: str, token: str) -> None:
        """凭据仅在对象生命期内用于 HTTPS Header。

        参数:
            repository（str）表示已校验的 GitHub owner/name，同时确定 Release 与 GHCR 归属。
            token（str）表示正常工具授权取得的令牌，仅在内存中用于请求头。
        """
        if _REPOSITORY.fullmatch(repository) is None:
            raise DistributionError("repository_invalid")
        self.repository, self._token = repository, token
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _ReleaseRedirect())

    @contextmanager
    def _response(
        self, path: str, *, method: str = "GET", payload: bytes | Iterable[bytes] | None = None,
        payload_size: int | None = None, binary: bool = False, upload: bool = False, package: bool = False,
    ) -> Iterator[BinaryIO]:
        """统一 URL、认证、跳转和网络错误边界；调用者有界读完正文后核对声明长度。"""
        base = "https://uploads.github.com" if upload else "https://api.github.com"
        if not path.startswith("/") or "\\" in path or ".." in path.split("/"):
            raise DistributionError("release_path_invalid")
        if package:
            owner = self.json("/")["owner"]
            owner_kind = "orgs" if owner["type"] == "Organization" else "users"
            owner_name, repository_name = self.repository.split("/")
            package_name = quote(repository_name.lower() + "-assets")
            endpoint = f"{base}/{owner_kind}/{quote(owner_name)}/packages/container/{package_name}"
        else:
            endpoint = f"{base}/repos/{self.repository}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "User-Agent": "lyraflock-offline-assets",
            "Accept": "application/octet-stream" if binary else "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/octet-stream" if upload else "application/json",
        }
        if payload_size is not None:
            if type(payload_size) is not int or not 0 < payload_size <= MAX_RELEASE_ASSET_BYTES:
                raise DistributionError("release_upload_size_invalid")
            headers["Content-Length"] = str(payload_size)
        elif payload is not None and not isinstance(payload, bytes):
            raise DistributionError("release_upload_size_required")
        request = urllib.request.Request(
            endpoint if path == "/" else f"{endpoint}{path}", data=payload, method=method, headers=headers,
        )
        try:
            with self._opener.open(request, timeout=30) as response:
                yield response
                remaining = getattr(response, "length", None)
                if remaining is not None and remaining > 0:
                    raise DistributionError("release_network_failed")
        except urllib.error.HTTPError as error:
            code = error.code
            error.close()
            if code in {401, 403}:
                raise DistributionError("authentication_denied") from error
            if code == 404:
                raise DistributionError("release_not_found_or_not_authorized") from error
            raise DistributionError(f"release_http_{code}") from error
        except (OSError, http.client.HTTPException) as error:
            raise DistributionError("release_network_failed") from error

    def request(
        self, path: str, *, method: str = "GET", payload: bytes | Iterable[bytes] | None = None,
        payload_size: int | None = None, binary: bool = False, upload: bool = False,
        maximum_bytes: int = MAX_INDEX_BYTES, package: bool = False,
    ) -> bytes:
        """在同一传输边界读取小型有界响应；流式上传须提供精确 Content-Length。"""
        with self._response(path, method=method, payload=payload, payload_size=payload_size,
                            binary=binary, upload=upload, package=package) as response:
            result = response.read(maximum_bytes + 1)
            if not isinstance(result, bytes):
                raise DistributionError("release_response_invalid")
            if len(result) > maximum_bytes:
                raise DistributionError("release_size_exceeded")
            return result

    def download_digest(self, path: str, *, expected_size: int) -> str:
        """逐块核验附件下载的精确大小与 SHA-256，不保留完整二进制正文。"""
        if type(expected_size) is not int or not 0 < expected_size <= MAX_RELEASE_ASSET_BYTES:
            raise DistributionError("release_download_size_invalid")
        digest, received = hashlib.sha256(), 0
        with self._response(path, binary=True) as response:
            while block := response.read(min(64 * 1024, expected_size - received + 1)):
                if not isinstance(block, bytes):
                    raise DistributionError("release_response_invalid")
                received += len(block)
                if received > expected_size:
                    raise DistributionError("release_size_exceeded")
                digest.update(block)
        if received != expected_size:
            raise DistributionError("release_size_mismatch")
        return digest.hexdigest()

    def upload_file(self, path: str, source: Path, *, size: int, digest: str) -> None:
        """从同一稳定文件句柄发送固定大小原件，发送期同时核对锁摘要。"""
        if type(size) is not int or not 0 < size <= MAX_RELEASE_ASSET_BYTES or _SHA.fullmatch(digest) is None:
            raise DistributionError("release_upload_identity_invalid")

        def consume(reader: StableFileReader) -> DistributionError | None:
            if reader.metadata.st_size != size:
                raise DistributionError("release_attachment_changed")
            observed = hashlib.sha256()

            def chunks() -> Iterator[bytes]:
                while True:
                    try:
                        block = reader.read(64 * 1024)
                    except OSError as error:
                        raise StableFileInputError("发行附件无法完成稳定读取") from error
                    if not block:
                        return
                    observed.update(block)
                    yield block

            failure = None
            try:
                self.request(path, method="POST", payload=chunks(), payload_size=size, upload=True)
            except DistributionError as error:
                if not release_transfer_failed(error):
                    raise
                failure = error
                # 响应丢失仍须闭合原件；输入变化优先于可恢复的传输错误。
                for _block in chunks():
                    pass
            if not reader.reached_eof or observed.hexdigest() != digest:
                raise DistributionError("release_attachment_changed")
            return failure

        try:
            failure = consume_stable_regular_file(source, max_bytes=size, allow_empty=False, consumer=consume)
        except StableFileInputError as error:
            raise DistributionError("release_attachment_changed") from error
        if failure is not None:
            raise failure

    def json(self, path: str, *, method: str = "GET", document: Any = None) -> dict[str, Any]:
        """以同一 API 边界读写小型 JSON，拒绝损坏响应。

        参数:
            path（str）表示固定 API 归属内的相对路径，不接受任意外部 URL。
            method（str）表示本次显式 HTTP 方法，不触发隐式重试。
            document（Any）表示要编码为请求体的 JSON 文档；为空时只读取。

        返回:
            dict[str, Any]: 严格解析且不含重复键的响应对象。
        """
        payload = None if document is None else canonical_bytes(document)
        try:
            return decode_json(self.request(path, method=method, payload=payload))
        except (ValueError, AssetPreparationError) as error:
            raise DistributionError("release_json_invalid") from error

    def require_private(self, *, allow_missing_package: bool = False) -> bool:
        """发布前后核实仓库、包的可见性及真实关联；同名私有包不能替代源仓库归属。

        参数:
            allow_missing_package（bool）表示仅首次上传前允许包尚不存在，不允许已有包变成公开。

        返回:
            bool: 包已存在、私有且关联当前仓库时为真，仅允许的首次缺失返回假。
        """
        repository = self.json("/")
        if repository.get("private") is not True:
            raise DistributionError("repository_not_private")
        try:
            metadata = decode_json(self.request("/", package=True))
        except DistributionError as error:
            if allow_missing_package and str(error) == "release_not_found_or_not_authorized":
                return False
            raise
        if metadata.get("visibility") != "private":
            raise DistributionError("package_not_private")
        linked_repository = metadata.get("repository")
        if not isinstance(linked_repository, dict) or not isinstance(linked_repository.get("full_name"), str):
            raise DistributionError("package_repository_unlinked")
        if linked_repository["full_name"].casefold() != self.repository.casefold():
            raise DistributionError("package_repository_mismatch")
        return True


def canonical_bytes(value: Any) -> bytes:
    """形成跨平台稳定的分发字节，不把取得结果写回源码锁。

    参数:
        value（Any）表示要编码为排序、紧凑 UTF-8 JSON 的分发记录。

    返回:
        bytes: 无非有限数值、排序且紧凑的 UTF-8 JSON 字节。
    """
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _cached_index(asset_root: Path, repository: str, source: str) -> Path:
    """按产品索引合同和源码身份定位固定原字节，不扫描其他缓存。"""
    root = asset_root / ".releases" / repository / source
    return root / INDEX_SCHEMA.replace("/", "-") / INDEX_NAME


def load_index(
    source_root: Path,
    asset_root: Path,
    *,
    repository: str,
    release: str | None,
    online: bool,
    github: GitHub | None = None,
) -> dict[str, Any]:
    """固定一个 Release；在线也核对已存在索引，损坏不会当缺件替换。

    参数:
        source_root（Path）表示持有原依赖锁及选择声明的源码根。
        asset_root（Path）表示本机持久资产根，不含业务数据。
        repository（str）表示已校验的 GitHub owner/name，同时确定 Release 与 GHCR 归属。
        release（str | None）表示显式发行标签；为空时选择源码身份中的产品标签。
        online（bool）表示仅为真时允许取得所选 Release 的索引。
        github（GitHub | None）表示调用者提供的同仓库 API 客户端；缺省时按既有授权创建。

    返回:
        dict[str, Any]: 同一明确来源的已核分发索引。
    """
    tag, source = selected_release(source_root, release)
    version = tag.removeprefix("v")
    path = _cached_index(asset_root, repository, source)
    if path.exists() or path.is_symlink():
        raw = read_bytes(path, max_bytes=MAX_INDEX_BYTES)
    elif not online:
        raise DistributionError("release_index_missing")
    else:
        client = github or GitHub(repository, credential())
        commit = client.json(f"/commits/{quote(tag)}")["sha"]
        if commit != source:
            raise DistributionError("release_source_mismatch")
        metadata = client.json(f"/releases/tags/{quote(tag)}")
        if (metadata.get("draft") is not False or metadata.get("prerelease") is not False
                or metadata.get("tag_name") != tag):
            raise DistributionError("release_not_published")
        assets = [item for item in metadata["assets"] if item["name"] == INDEX_NAME]
        if len(assets) != 1:
            raise DistributionError("release_index_invalid")
        raw = client.request(f"/releases/assets/{int(assets[0]['id'])}", binary=True)
        index = validate_index(raw, repository=repository, source=source, release_version=version)
        from scripts.assets.files import prepare_files

        with tempfile.TemporaryDirectory(prefix="index-", dir=_staging(asset_root)) as temporary:
            stage = Path(temporary)
            (stage / INDEX_NAME).write_bytes(raw)
            result = prepare_files(
                [AssetFile(path.relative_to(asset_root).as_posix(), hashlib.sha256(raw).hexdigest())],
                asset_root=asset_root,
                source_roots=(),
                run_root=stage,
                allow_download=False,
                source_group_roots={path.parent.relative_to(asset_root).as_posix(): (stage,)},
            )
            if any(item.status not in {"ready", "imported"} for item in result):
                raise DistributionError("release_index_publish_failed")
        return index
    return validate_index(raw, repository=repository, source=source, release_version=version)


def retain_package_index(
    package: DeploymentPackage, asset_root: Path, path: Path, *, repository: str | None = None,
    reader: Callable[[Path], bytes] | None = None,
) -> dict[str, Any]:
    """准备时保存已绑定的索引原字节；相同原件复用，已占用位置绝不覆盖。"""
    from scripts.assets.files import _publish

    raw = read_bytes(path, max_bytes=MAX_INDEX_BYTES, reader=reader)
    index = load_package_index(package, asset_root, path=path, repository=repository, reader=lambda asset_path: raw)
    checked_root(asset_root, create=True)
    target = package_index_path(package, asset_root)
    try:
        retained = read_bytes(target, max_bytes=MAX_INDEX_BYTES, reader=reader)
    except FileNotFoundError:
        with tempfile.TemporaryDirectory(prefix="package-index-", dir=_staging(asset_root)) as temporary:
            staged = Path(temporary) / INDEX_NAME
            with staged.open("xb") as output:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
            with suppress(FileExistsError):
                _publish(staged, asset_root, target.relative_to(asset_root).as_posix())
            retained = read_bytes(target, max_bytes=MAX_INDEX_BYTES, reader=reader)
    if retained != raw:
        raise DistributionError("release_package_index_conflict")
    return index


def _staging(asset_root: Path) -> Path:
    """暂存与最终根同文件系统，避免跨卷复制被伪装成原子发布。"""
    checked_root(asset_root)
    return asset_path(asset_root, ".staging/entry", create_parent=True).parent


def _readonly_registry_eof(arguments: Sequence[str], error: str) -> bool:
    """只识别锁定 ORAS 对本次远端只读请求保留的 Go URL EOF，不接收本地或认证请求错误。

    参数:
        arguments（Sequence[str]）表示本次 ORAS 原参数，不包含认证配置参数或秘密。
        error（str）表示工具标准错误，仅在内存中与本次请求完整格式比较。

    返回:
        bool: 错误是否精确来自同一远端描述符或 manifest 标准输出读取。
    """
    descriptor = (
        len(arguments) == 4 and arguments[0] in {"blob", "manifest"}
        and list(arguments[1:3]) == ["fetch", "--descriptor"]
    )
    if not descriptor and not (len(arguments) == 3 and list(arguments[:2]) == ["manifest", "fetch"]):
        return False
    reference = arguments[-1]
    # 仅接受可直接绑定 HTTPS API 路径的 registry 引用；布局、查询串和认证跳转均不推测。
    match = re.fullmatch(
        r"([a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]+)?)/"
        r"([a-z0-9]+(?:(?:[._-]+|/)[a-z0-9]+)*)"
        r"(?:@(sha256:[0-9a-f]{64})|:([A-Za-z0-9_][A-Za-z0-9_.-]{0,127}))", reference,
    )
    if match is None or (arguments[0] == "blob" and match[3] is None):
        return False
    registry, repository, digest, tag = match.groups()
    endpoint = f"https://{registry}/v2/{repository}/{arguments[0]}s/{digest or tag}"
    prefix = "Error: "
    if arguments[0] == "manifest":
        action = "find" if descriptor else "fetch the content of"
        prefix += f'failed to {action} "{reference}": '
    methods = ("Head",) if descriptor else ("Head", "Get")
    return any(error.rstrip("\r\n") == f'{prefix}{method} "{endpoint}": EOF' for method in methods)


class Oras:
    """使用已校验工具和独占临时认证配置，凭据只经 stdin 进入 ORAS。"""

    def __init__(
        self, binary: Path, *, configuration: Path | None = None, transfer_timeout: float = 300
    ) -> None:
        """调用方负责把供应链归档校验后的可执行文件交给本适配器。

        参数:
            binary（Path）表示已按供应链锁核验的本机 ORAS 可执行文件。
            configuration（Path | None）表示仅本次命令使用的 ORAS 认证配置路径。
            transfer_timeout（float）表示单次 ORAS 操作的总秒数预算，包含远端只读 EOF 的至多一次恢复。
        """
        if not math.isfinite(transfer_timeout) or transfer_timeout <= 0:
            raise DistributionError("transfer_timeout_invalid")
        self.binary, self.configuration = binary, configuration
        self.transfer_timeout = transfer_timeout

    def raw(self, arguments: Sequence[str], *, cwd: Path | None = None, stdin: str | None = None) -> bytes:
        """保留 OCI 原始字节；同预算内仅恢复一次精确远端只读 EOF，错误不回显响应或凭据。

        参数:
            arguments（Sequence[str]）表示已经按当前分发操作构造的 ORAS 参数序列，不包含秘密。
            cwd（Path | None）表示本次子进程的工作目录。
            stdin（str | None）表示只经标准输入传递的内容；为空时不写入输入流。

        返回:
            bytes: 保留原始内容身份的标准输出字节。
        """
        command = [str(self.binary), *arguments]
        if self.configuration is not None:
            # ORAS copy 分别声明来源和目标 registry；两端仍使用同一本次独占配置。
            flags = (
                ("--from-registry-config", "--to-registry-config")
                if arguments and arguments[0] in {"copy", "cp"} else ("--registry-config",)
            )
            for flag in flags:
                command.extend([flag, str(self.configuration)])
        started = monotonic()
        remaining = self.transfer_timeout
        retried = False
        while True:
            try:
                result = subprocess.run(
                    command, cwd=cwd, input=None if stdin is None else stdin.encode(), capture_output=True,
                    check=False, timeout=remaining,
                )
            except subprocess.TimeoutExpired:
                # run 已终止并回收本次直接启动的 ORAS；异常可能带原输出，不能回显或保留为错误原因。
                raise DistributionError("registry_transfer_timeout") from None
            if not result.returncode:
                return result.stdout
            error = result.stderr.decode("utf-8", errors="replace")
            # 先识别 registry 的结构错误码或 HTTP 状态；摘要、路径和本地错误不是远端观察。
            codes = set(re.findall(
                r'(?i)\bcode["\x27]?\s*[:=]\s*["\x27]?'
                r'(UNAUTHORIZED|DENIED|MANIFEST_UNKNOWN|BLOB_UNKNOWN)(?=["\x27]?\s*[:,;}]|$)', error,
            ))
            codes.update(re.findall(
                r'(?:^|[\s:])(UNAUTHORIZED|DENIED|MANIFEST_UNKNOWN|BLOB_UNKNOWN)(?=\s*[:,;}]|$)', error,
            ))
            codes = {code.upper() for code in codes}
            statuses = set(re.findall(
                r'(?i)\b(?:HTTP(?:/[0-9.]+)?(?:\s+status(?:\s+code)?)?|'
                r'(?:unexpected|response)\s+status(?:\s+code)?)\s*[:=]?\s*(401|403|404)\b', error,
            ))
            if codes & {"UNAUTHORIZED", "DENIED"} or statuses & {"401", "403"}:
                raise DistributionError("registry_authentication_denied")
            descriptor_missing = False
            if (
                len(arguments) == 4 and arguments[0] in {"manifest", "blob"}
                and list(arguments[1:3]) == ["fetch", "--descriptor"]
            ):
                # 锁定 ORAS 将远端 404 转成 ErrNotFound；只认本次请求的完整格式，排除本地布局和其它操作。
                reference = arguments[3]
                detail = f"{reference}: not found"
                if arguments[0] == "manifest":
                    detail = f'failed to find "{reference}": {detail}'
                descriptor_missing = error.rstrip("\r\n") == f"Error response from registry: {detail}"
            if codes & {"MANIFEST_UNKNOWN", "BLOB_UNKNOWN"} or "404" in statuses or descriptor_missing:
                raise DistributionError("registry_artifact_missing")
            if retried or result.returncode != 1 or stdin is not None or not _readonly_registry_eof(arguments, error):
                raise DistributionError("registry_operation_failed")
            retried = True
            remaining = self.transfer_timeout - (monotonic() - started)
            if remaining <= 0:
                raise DistributionError("registry_transfer_timeout")

    def run(self, arguments: Sequence[str], *, cwd: Path | None = None, stdin: str | None = None) -> str:
        """只有人可读输出才解码和去末尾空白，不能用此结果计算制品摘要。

        参数:
            arguments（Sequence[str]）表示已经按当前分发操作构造的 ORAS 参数序列，不包含秘密。
            cwd（Path | None）表示本次子进程的工作目录。
            stdin（str | None）表示只经标准输入传递的内容；为空时不写入输入流。

        返回:
            str: 去除首尾空白的人可读输出，不能用于原件摘要。
        """
        return self.raw(arguments, cwd=cwd, stdin=stdin).decode("utf-8").strip()


@contextmanager
def authenticated_oras(
    binary: Path, asset_root: Path, repository: str, *, transfer_timeout: float = 300
) -> Iterator[Oras]:
    """认证材料在临时目录中仅存活于一次显式网络操作，不随制品保留。

    参数:
        binary（Path）表示已按供应链锁核验的本机 ORAS 可执行文件。
        asset_root（Path）表示本机持久资产根，不含业务数据。
        repository（str）表示已校验的 GitHub owner/name，同时确定 Release 与 GHCR 归属。
        transfer_timeout（float）表示单次 ORAS 操作的总秒数预算，包含远端只读 EOF 的至多一次恢复。

    产出:
        Oras: 使用临时配置完成认证的客户端；退出上下文后删除该配置。
    """
    with tempfile.TemporaryDirectory(prefix="registry-auth-", dir=_staging(asset_root)) as temporary:
        client = Oras(binary, configuration=Path(temporary) / "config.json", transfer_timeout=transfer_timeout)
        client.run(["login", "ghcr.io", "--username", repository.split("/")[0], "--password-stdin"], stdin=credential())
        yield client


def manifest_descriptor(client: Oras, reference: str) -> dict[str, Any]:
    """取得实际 OCI descriptor，以其摘要和大小作为传输身份。"""
    try:
        descriptor = decode_json(client.run(["manifest", "fetch", "--descriptor", reference]).encode())
        if (not isinstance(descriptor.get("digest"), str)
                or re.fullmatch(r"sha256:[0-9a-f]{64}", descriptor["digest"]) is None
                or type(descriptor.get("size")) is not int or not 0 < descriptor["size"] <= MAX_INDEX_BYTES):
            raise ValueError
        return descriptor
    except (ValueError, KeyError, TypeError, AssetPreparationError) as error:
        raise DistributionError("registry_descriptor_invalid") from error


@dataclass(frozen=True, slots=True)
class _FileLayer:
    """原文件的运输摘要和位置；依赖资格仍由当前源锁决定。"""

    relative_path: str
    digest: str
    size: int
    executable: bool = False

    def item(self) -> AssetFile:
        """把运输摘要交给已有稳定文件边界，允许合法空文件。"""
        return AssetFile(self.relative_path, self.digest[7:], maximum_bytes=max(1, self.size),
                         executable=self.executable)

    def descriptor(self) -> dict[str, object]:
        """编码确定性的逐文件 descriptor，不编码第二份依赖版本。"""
        return {
            "mediaType": LAYER_TYPE, "digest": self.digest, "size": self.size,
            "annotations": {"org.opencontainers.image.title": self.relative_path,
                            "io.lyraflock.asset.mode": "0755" if self.executable else "0644"},
        }


def file_layers(value: dict[str, Any]) -> tuple[_FileLayer, ...]:
    """拒绝不规范路径、重复名字和同摘要异尺寸；同字节的不同合法位置仍可运输。"""
    try:
        if not isinstance(value["layers"], list) or not value["layers"]:
            raise ValueError
        result = []
        names: set[str] = set()
        sizes: dict[str, int] = {}
        for row in value["layers"]:
            if set(row) != {"mediaType", "digest", "size", "annotations"}:
                raise ValueError
            annotation = row["annotations"]
            if set(annotation) != {"org.opencontainers.image.title", "io.lyraflock.asset.mode"}:
                raise ValueError
            name, mode, digest, size = (
                annotation["org.opencontainers.image.title"], annotation["io.lyraflock.asset.mode"],
                row["digest"], row["size"],
            )
            if (
                not isinstance(name, str) or not safe_relative_path(name)
                or os.path.normcase(name) in names or mode not in {"0644", "0755"}
                or row["mediaType"] != LAYER_TYPE or not isinstance(digest, str)
                or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
                or type(size) is not int or not 0 <= size <= MAX_LAYER_BYTES
                or (digest in sizes and sizes[digest] != size)
            ):
                raise ValueError
            names.add(os.path.normcase(name))
            sizes[digest] = size
            result.append(_FileLayer(name, digest, size, mode == "0755"))
        return tuple(result)
    except (KeyError, TypeError, ValueError) as error:
        raise DistributionError("registry_manifest_invalid") from error


def group_manifest(group: AssetGroup, layers: Sequence[_FileLayer], repository: str) -> dict[str, Any]:
    """组 manifest 只绑定原输入和运输映射，空 config 不保存另一份锁。"""
    return {
        "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "artifactType": ARTIFACT_TYPE,
        "config": {"mediaType": "application/vnd.oci.empty.v1+json",
                   "digest": "sha256:" + hashlib.sha256(b"{}").hexdigest(), "size": 2},
        "annotations": {"io.lyraflock.asset.input": group.input_id, "io.lyraflock.asset.platform": group.platform,
                        "io.lyraflock.asset.module": group.module,
                        "org.opencontainers.image.source": "https://github.com/" + repository.lower()},
        "layers": [layer.descriptor() for layer in layers],
    }


def verify_manifest(client: Oras, reference: str, group: AssetGroup) -> dict[str, Any]:
    """从固定摘要读取有界 manifest，核组身份及逐文件映射。

    参数:
        client（Oras）表示本次明确网络操作的客户端。
        reference（str）表示含完整摘要的原 OCI 引用。
        group（AssetGroup）表示接收端从当前源锁重算的组。
    返回:
        dict[str, Any]: 已核运输清单；实际文件仍须通过原锁资格验证。
    """
    raw = client.raw(["manifest", "fetch", reference])
    if len(raw) > MAX_INDEX_BYTES:
        raise DistributionError("registry_manifest_size_exceeded")
    if reference.rpartition("@sha256:")[2] != hashlib.sha256(raw).hexdigest():
        raise DistributionError("registry_manifest_hash_mismatch")
    try:
        value = decode_json(raw)
        layers = file_layers(value)
        registry = reference.rpartition("@")[0]
        repository = registry.removeprefix("ghcr.io/").removesuffix("-assets")
        if (not registry.startswith("ghcr.io/") or not registry.endswith("-assets")
                or _REPOSITORY.fullmatch(repository) is None
                or value != group_manifest(group, layers, repository)):
            raise ValueError
        return value
    except (ValueError, KeyError, TypeError, AssetPreparationError) as error:
        raise DistributionError("registry_manifest_invalid") from error


def _transport_files(group: AssetGroup, root: Path) -> tuple[_FileLayer, ...]:
    """原锁摘要、运输 SHA256 和尺寸消费同次稳定字节，不复制或打包原件。"""
    def read(item: AssetFile) -> _FileLayer:
        """单个原锁成员在同次读取中产生两种摘要。"""
        original, transport, size = hashlib.new(item.hash_algorithm), hashlib.sha256(), 0

        def consume(reader: StableFileReader) -> int:
            nonlocal size
            while block := reader.read(1024 * 1024):
                original.update(block)
                transport.update(block)
                size += len(block)
            return reader.metadata.st_mode

        mode = consume_stable_regular_file(asset_path(root, item.relative_path), max_bytes=item.maximum_bytes,
                                           allow_empty=True, consumer=consume)
        if original.hexdigest() != item.digest:
            raise DistributionError("asset_hash_mismatch")
        if os.name == "posix" and item.executable and stat.S_IMODE(mode) != 0o755:
            raise DistributionError("asset_mode_mismatch")
        return _FileLayer(item.relative_path, "sha256:" + transport.hexdigest(), size, item.executable)

    layers = [read(item) for item in sorted(group.files, key=lambda row: row.relative_path)]
    if not layers:
        raise DistributionError("asset_group_empty")
    file_layers({"layers": [layer.descriptor() for layer in layers]})
    return tuple(layers)


def _require_file(
    path: Path, layer: _FileLayer, *, require_mode: bool = False, original: AssetFile | None = None,
) -> None:
    """同次稳定读取核运输及可选原锁摘要；已有目标损坏不能回退网络修复。"""
    path.lstat()
    digest, size = hashlib.sha256(), 0
    original_digest = (hashlib.new(original.hash_algorithm)
                       if original is not None and original.hash_algorithm != "sha256" else digest)

    def consume(reader: StableFileReader) -> int:
        nonlocal size
        while block := reader.read(1024 * 1024):
            digest.update(block)
            if original_digest is not digest:
                original_digest.update(block)
            size += len(block)
        return reader.metadata.st_mode

    mode = consume_stable_regular_file(path, max_bytes=max(1, layer.size), allow_empty=True, consumer=consume)
    if digest.hexdigest() != layer.digest[7:] or size != layer.size:
        raise DistributionError("registry_layer_hash_mismatch")
    if original is not None and original_digest.hexdigest() != original.digest:
        raise DistributionError("asset_hash_mismatch")
    if require_mode and os.name == "posix" and layer.executable and stat.S_IMODE(mode) != 0o755:
        raise DistributionError("asset_mode_mismatch")


def _receive_files(
    client: Oras, reference: str, group: AssetGroup, asset_root: Path, destination: Path,
    layers: Sequence[_FileLayer],
) -> None:
    """先核所有已存目标，再复用当前或旧组原件；每个缺失摘要只取得一次。"""
    previous = previous_group_roots(group, asset_root)
    originals = {item.relative_path: item for item in group.files}
    sources: dict[str, Path] = {}
    # 第一轮必须在任何 payload 下载之前检查全部现存叶，包含迟物化组的 partial target。
    for layer in layers:
        path = asset_path(asset_root, f"{group.relative_root}/{layer.relative_path}")
        try:
            _require_file(path, layer, require_mode=True, original=originals.get(layer.relative_path))
        except FileNotFoundError:
            previous_path = find_previous_file(originals.get(layer.relative_path, layer.item()), previous)
            if previous_path is not None:
                _require_file(previous_path, layer, require_mode=True)
                sources[layer.digest] = previous_path
        else:
            sources[layer.digest] = path
    # 共享父目录先由本线程创建；worker 只处理已核且互不重叠的普通文件位置。
    targets = {
        layer.relative_path: asset_path(destination, layer.relative_path, create_parent=True) for layer in layers
    }
    by_digest: dict[str, list[_FileLayer]] = {}
    for layer in layers:
        by_digest.setdefault(layer.digest, []).append(layer)
    registry = reference.rpartition("@")[0]

    def receive(layer: _FileLayer) -> None:
        """同摘要仅取得一次，随后逐位置复制并保留各自原模式核验。"""
        source = sources.get(layer.digest)
        for member in by_digest[layer.digest]:
            target = targets[member.relative_path]
            if source is None:
                client.run(["blob", "fetch", "--output", str(target), f"{registry}@{member.digest}"])
            else:
                _copy_source(source, target, maximum_bytes=max(1, member.size))
            _require_file(target, member)
            if os.name == "posix":
                target.chmod(0o755 if member.executable else 0o644)
            source = target

    _run_blob_transfers(tuple(members[0] for members in by_digest.values()), receive)


def _require_mapping(group: AssetGroup, layers: Sequence[_FileLayer]) -> None:
    """已知文件组先按当前锁拒绝额外位置、错模式及 SHA256，SHA512 由实际原件回核。"""
    expected = {item.relative_path: item for item in group.files}
    if set(expected) != {layer.relative_path for layer in layers}:
        raise DistributionError("registry_payload_input_mismatch")
    for layer in layers:
        item = expected[layer.relative_path]
        if (layer.size > item.maximum_bytes or layer.executable != item.executable
                or (item.hash_algorithm == "sha256" and layer.digest[7:] != item.digest)):
            raise DistributionError("registry_payload_input_mismatch")


def pull_group(
    client: Oras, reference: str, group: AssetGroup, asset_root: Path, *,
    source_root: Path | None = None, project_context: ProjectContext | None = None,
    published_manifest: str | None = None, reader: Callable[[Path], bytes] | None = None,
) -> AssetGroup:
    """只取得本地缺失的原文件，完整原锁验真后才发布当前输入组。

    参数:
        client（Oras）表示本次明确网络操作的客户端。
        reference（str）表示固定 OCI manifest 摘要引用。
        group（AssetGroup）表示从当前源锁独立规划的组。
        asset_root（Path）表示本机持久资产根。
        source_root（Path | None）供迟物化组回读原锁。
        project_context（ProjectContext | None）仅项目镜像核原完整构建输入。
        published_manifest（str | None）由标准包绑定的产品索引提供，固定项目镜像原输出。
        reader（Callable[[Path], bytes] | None）复用本次已固定的包输入及持久元数据。
    返回:
        AssetGroup: 已在实际目标根逐件核验的展开组，可直接形成同次准备结果。
    """
    from scripts.assets.files import prepare_files
    from scripts.assets.materialization import materialize_group

    if any(ref.source_lock == "git" and ref.selector == "source_commit" for ref in group.references):
        if source_root is None:
            raise DistributionError("project_image_source_required")
        if project_context is not None and published_manifest is not None:
            raise DistributionError("project_image_identity_ambiguous")
        if project_context is None and published_manifest is None:
            raise DistributionError("project_build_context_missing")
        if published_manifest is not None and reference.rpartition("@")[2] != published_manifest:
            raise DistributionError("project_image_manifest_mismatch")
        return _pull_project_image(
            client, reference, group, asset_root, source_root, project_context,
            published_manifest=published_manifest, reader=reader,
        )
    planned = group
    layers = file_layers(verify_manifest(client, reference, group))
    if group.files:
        _require_mapping(group, layers)
    with tempfile.TemporaryDirectory(prefix="pull-", dir=_staging(asset_root)) as temporary:
        stage = Path(temporary)
        received = stage / "files"
        received.mkdir()
        _receive_files(client, reference, group, asset_root, received, layers)
        if not group.files:
            if source_root is None:
                raise DistributionError("component_source_required")
            group = materialize_group(group, source_root, received, reader=_source_reader(source_root, reader))
        _require_mapping(group, layers)
        if _transport_files(group, received) != tuple(sorted(layers, key=lambda row: row.relative_path)):
            raise DistributionError("registry_payload_input_mismatch")
        root = asset_root / group.relative_root
        root.mkdir(parents=True, exist_ok=True)
        results = prepare_files(group.files, asset_root=root, source_roots=(received,),
                                run_root=stage, allow_download=False)
        if any(item.status not in {"ready", "imported"} for item in results):
            raise DistributionError("asset_publish_failed")
        if not planned.files:
            assert source_root is not None
            return materialize_group(planned, source_root, root, reader=reader)
        return group


def _push_blob(
    client: Oras, registry: str, path: Path, layer: _FileLayer, media_type: str, verification: BlobVerification,
) -> None:
    """核对本阶段的摘要证明，仅确切缺失才上传；固定目标摘要防原文件检查后漂移。"""
    reference = f"{registry}@{layer.digest}"
    verification.require(layer.digest, layer.size, upload=lambda: client.raw(
        ["blob", "push", "--descriptor", "--media-type", media_type, reference, str(path)],
    ))
    _require_file(path, layer)


def _require_remote_blob(client: Oras, registry: str, digest: str, size: int) -> None:
    """核对远端 blob 描述符的摘要与整数尺寸；manifest 存在不能替代成员检查。"""
    descriptor = decode_json(client.raw(["blob", "fetch", "--descriptor", f"{registry}@{digest}"]))
    if descriptor.get("digest") != digest or type(descriptor.get("size")) is not int or descriptor["size"] != size:
        raise DistributionError("registry_blob_identity_mismatch")


class BlobVerification:
    """同一核验阶段内复用成功检查；绑定客户端和 registry，不持久化或跨发布阶段复用。"""

    def __init__(self, client: Oras, registry: str) -> None:
        """为当前阶段建立空记录；资源准备、发布前和正式回读分别持有自己的记录。"""
        self._client, self._registry = client, registry
        self._verified: dict[str, int] = {}
        self._lock = Lock()

    def require_scope(self, client: Oras, registry: str) -> None:
        """不同认证客户端或仓库不能消费原检查结果。"""
        if self._client is not client or self._registry != registry:
            raise DistributionError("registry_publication_input_mismatch")

    def require(self, digest: str, size: int, *, upload: Callable[[], bytes] | None = None) -> None:
        """只记录完整摘要和尺寸已通过的对象；确切缺失才允许调用原上传路径。"""
        with self._lock:
            if digest in self._verified:
                if self._verified[digest] != size:
                    raise DistributionError("registry_blob_identity_mismatch")
                return
        try:
            _require_remote_blob(self._client, self._registry, digest, size)
        except DistributionError as error:
            if str(error) != "registry_artifact_missing" or upload is None:
                raise
            descriptor = decode_json(upload())
            if (descriptor.get("digest") != digest
                    or type(descriptor.get("size")) is not int or descriptor["size"] != size):
                raise DistributionError("registry_blob_identity_mismatch") from error
        with self._lock:
            if self._verified.setdefault(digest, size) != size:
                raise DistributionError("registry_blob_identity_mismatch")

    def require_many(self, members: Mapping[str, int]) -> None:
        """复用现有四路有界执行器，失败后等待在途检查退出，不调度剩余成员。"""
        def check(member: tuple[str, int]) -> None:
            self.require(*member)

        _run_blob_transfers(tuple(members.items()), check)


def _run_blob_transfers[T](layers: Sequence[T], action: Callable[[T], None]) -> None:
    """最多四个独立 blob 在途；首错停止领取，全部在途退出后再交还临时资源。

    参数:
        layers（Sequence[T]）表示已按摘要去重且前置校验完成的成员。
        action（Callable[[T], None]）表示单个成员原有的传输与身份核验。
    """
    if len(layers) < 2:
        for layer in layers:
            action(layer)
        return
    pending = iter(layers)
    lock = Lock()
    first_error: BaseException | None = None

    def worker() -> None:
        """只在未失败时领取一个成员，不把整个组预先提交进执行器队列。"""
        nonlocal first_error
        while True:
            with lock:
                if first_error is not None:
                    return
                layer = next(pending, None)
                if layer is None:
                    return
            try:
                action(layer)
            except BaseException as error:
                with lock:
                    if first_error is None:
                        first_error = error
                return

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="asset-blob") as pool:
        try:
            workers = [pool.submit(worker) for _ in range(min(4, len(layers)))]
            for future in workers:
                future.result()
        except BaseException as error:
            with lock:
                if first_error is None:
                    first_error = error
            # 上下文仍等待已领取操作完成；未开始的 worker 会在领取前看见首错。
    if first_error is not None:
        raise first_error


def freeze_group_manifest(
    repository: str, group: AssetGroup, asset_root: Path, *,
    source_root: Path | None = None, project_context: ProjectContext | None = None,
) -> AssetManifest:
    """在任何远端写入前固定原件与 manifest；后续传输复用该次输入核验。"""

    if any(ref.source_lock == "git" and ref.selector == "source_commit" for ref in group.references):
        from scripts.assets.project_images import verify_project_image

        if source_root is None:
            raise DistributionError("project_image_source_required")
        if project_context is None:
            raise DistributionError("project_build_context_missing")
        return verify_project_image(group, source_root, asset_root / group.relative_root, project_context)
    raw = canonical_bytes(group_manifest(group, _transport_files(group, asset_root / group.relative_root), repository))
    if len(raw) > MAX_INDEX_BYTES:
        raise DistributionError("registry_manifest_size_exceeded")
    return AssetManifest(group, "sha256:" + hashlib.sha256(raw).hexdigest(), raw)


def push_group(
    client: Oras, repository: str, group: AssetGroup, asset_root: Path, *,
    source_root: Path | None = None, project_context: ProjectContext | None = None,
    frozen: AssetManifest | None = None, verification: BlobVerification | None = None,
) -> str:
    """复用独立 blob，只上传缺件，最后发布绑定本组的小 manifest。

    参数:
        client（Oras）表示本次明确网络操作的客户端。
        repository（str）表示已校验的 GitHub owner/name。
        group（AssetGroup）表示当前原锁派生的资产组。
        asset_root（Path）表示本机持久资产根。
        source_root（Path | None）仅项目镜像回核当前源码。
        project_context（ProjectContext | None）仅项目镜像核完整构建输入。
        frozen（AssetManifest | None）表示发布器在远端写入前已冻结的同组输入，不重复预扫原件。
        verification（BlobVerification | None）仅复用本次草稿准备的同客户端 blob 检查。
    返回:
        str: 本组实际 manifest 的固定摘要引用。
    """
    registry = f"ghcr.io/{repository.lower()}-assets"
    verification = verification or BlobVerification(client, registry)
    verification.require_scope(client, registry)
    observed = frozen or freeze_group_manifest(
        repository, group, asset_root, source_root=source_root, project_context=project_context,
    )
    if (
        (observed.group.platform, observed.group.module, observed.group.input_id)
        != (group.platform, group.module, group.input_id)
        or observed.manifest_digest != "sha256:" + hashlib.sha256(observed.manifest).hexdigest()
    ):
        raise DistributionError("registry_publication_input_mismatch")
    if any(ref.source_lock == "git" and ref.selector == "source_commit" for ref in group.references):
        if source_root is None:
            raise DistributionError("project_image_source_required")
        if project_context is None:
            raise DistributionError("project_build_context_missing")
        return _push_project_image(
            client, repository, group, asset_root, source_root, project_context, observed, verification,
        )
    root = asset_root / group.relative_root
    manifest = decode_json(observed.manifest)
    expected = file_layers(manifest)
    if manifest != group_manifest(group, expected, repository):
        raise DistributionError("registry_publication_input_mismatch")
    unique = tuple({layer.digest: layer for layer in expected}.values())
    reference = f"{registry}:input-{group.input_id}"
    try:
        descriptor = manifest_descriptor(client, reference)
    except DistributionError as error:
        if str(error) != "registry_artifact_missing":
            raise
    else:
        if descriptor["digest"] != observed.manifest_digest or descriptor["size"] != len(observed.manifest):
            raise DistributionError("registry_manifest_hash_mismatch")
        immutable = f"{registry}@{descriptor['digest']}"
        if verify_manifest(client, immutable, group) != manifest:
            raise DistributionError("registry_payload_input_mismatch")
        def require_blob(layer: _FileLayer) -> None:
            """逐 blob 保持远端完整摘要与尺寸核验。"""
            verification.require(layer.digest, layer.size)

        _run_blob_transfers(unique, require_blob)
        verification.require(manifest["config"]["digest"], 2)
        return immutable
    with tempfile.TemporaryDirectory(prefix="push-", dir=_staging(asset_root)) as temporary:
        stage = Path(temporary)
        def push_blob(layer: _FileLayer) -> None:
            """独立成员仍沿缺件判定、原字节复核和指定摘要上传。"""
            _push_blob(client, registry, asset_path(root, layer.relative_path), layer, LAYER_TYPE, verification)

        _run_blob_transfers(unique, push_blob)
        config_path = stage / "config.json"
        config_path.write_bytes(b"{}")
        _push_blob(client, registry, config_path, _FileLayer("config.json", manifest["config"]["digest"], 2),
                   manifest["config"]["mediaType"], verification)
        raw = observed.manifest
        path = stage / "manifest.json"
        path.write_bytes(raw)
        descriptor = decode_json(client.raw(["manifest", "push", "--descriptor", reference, str(path)]))
        if (descriptor.get("digest") != observed.manifest_digest
                or type(descriptor.get("size")) is not int or descriptor["size"] != len(raw)):
            raise DistributionError("registry_manifest_hash_mismatch")
        immutable = f"{registry}@{descriptor['digest']}"
        if verify_manifest(client, immutable, group) != manifest or _transport_files(group, root) != expected:
            raise DistributionError("registry_payload_input_mismatch")
        return immutable


def _source_reader(
    source_root: Path, reader: Callable[[Path], bytes] | None,
) -> Callable[[Path], bytes] | None:
    """临时接收目录随调用清理；只把包内输入交给外层持久元数据范围。"""
    if reader is None:
        return None

    def read(path: Path) -> bytes:
        return reader(path) if path.is_relative_to(source_root) else read_bytes(path)

    return read


def _pull_project_image(
    client: Oras, reference: str, group: AssetGroup, asset_root: Path,
    source_root: Path, context: ProjectContext | None,
    *, published_manifest: str | None = None, reader: Callable[[Path], bytes] | None = None,
) -> AssetGroup:
    """保留原生有序 manifest；逐 blob 复用旧文件，按构建 context 或已绑定发行身份回核。"""
    from agent_contracts.deployment.oci import LinuxAmd64OciLockV1
    from scripts.assets.files import prepare_files
    from scripts.assets.oci_components import component_blobs
    from scripts.assets.project_images import verify_project_image, verify_published_project_image

    raw = client.raw(["manifest", "fetch", reference])
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    if len(raw) > MAX_INDEX_BYTES or reference.rpartition("@")[2] != digest:
        raise DistributionError("registry_manifest_hash_mismatch")
    descriptor = {
        "mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": digest, "size": len(raw),
        "platform": {"os": "linux", "architecture": "amd64"},
    }
    # 接收端 index 只定位已固定的原平台 manifest；不声称重建了发布端 index 的原字节。
    index = canonical_bytes({"schemaVersion": 2, "manifests": [descriptor]})
    metadata = {"index.json": index, "oci-layout": b'{"imageLayoutVersion":"1.0.0"}',
                "blobs/sha256/" + digest[7:]: raw}
    for name in metadata:
        path = asset_path(asset_root, group.relative_root + "/" + name)
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        retained = read_bytes(path, max_bytes=MAX_INDEX_BYTES, reader=reader)
        if name == "index.json":
            value = decode_json(retained)
            selected = value.get("manifests")
            if value.get("schemaVersion") != 2 or not isinstance(selected, list) or len(selected) != 1:
                raise DistributionError("project_image_manifest_mismatch")
            row = selected[0]
            if (not isinstance(row, dict) or row.get("digest") != digest or row.get("size") != len(raw)
                    or row.get("mediaType") != descriptor["mediaType"]
                    or (row.get("platform") is not None and row["platform"] != descriptor["platform"])):
                raise DistributionError("project_image_manifest_mismatch")
        elif name == "oci-layout":
            if decode_json(retained) != {"imageLayoutVersion": "1.0.0"}:
                raise DistributionError("oci_layout_invalid")
        elif retained != raw:
            raise DistributionError("registry_manifest_hash_mismatch")
        metadata[name] = retained
    index = metadata["index.json"]
    config, blobs = component_blobs(LinuxAmd64OciLockV1("sha256:" + hashlib.sha256(index).hexdigest(), digest), raw)
    layers = tuple(_FileLayer("blobs/sha256/" + item.digest[7:], item.digest, item.size) for item in (config, *blobs))
    with tempfile.TemporaryDirectory(prefix="image-", dir=_staging(asset_root)) as temporary:
        stage = Path(temporary)
        layout = stage / "layout"
        layout.mkdir()
        _receive_files(client, reference, group, asset_root, layout, layers)
        for name, payload in metadata.items():
            asset_path(layout, name, create_parent=True).write_bytes(payload)
        if published_manifest is None:
            assert context is not None
            observed = verify_project_image(group, source_root, layout, context)
        else:
            observed = verify_published_project_image(
                group, source_root, layout, published_manifest, reader=_source_reader(source_root, reader),
            )
        root = asset_root / group.relative_root
        root.mkdir(parents=True, exist_ok=True)
        results = prepare_files(observed.group.files, asset_root=root, source_roots=(layout,),
                                run_root=stage, allow_download=False)
        if any(item.status not in {"ready", "imported"} for item in results):
            raise DistributionError("asset_publish_failed")
        if published_manifest is None:
            assert context is not None
            return verify_project_image(group, source_root, root, context).group
        return verify_published_project_image(group, source_root, root, published_manifest, reader=reader).group


def _push_project_image(
    client: Oras, repository: str, group: AssetGroup, asset_root: Path,
    source_root: Path, context: ProjectContext, observed: AssetManifest, verification: BlobVerification,
) -> str:
    """只复制原生镜像 manifest/config/layers；依赖层由 registry 原生摘要去重，不生成 tar 包。"""
    from scripts.assets.project_images import verify_project_image

    root = asset_root / group.relative_root
    registry = f"ghcr.io/{repository.lower()}-assets"
    reference = f"{registry}:input-{group.input_id}"
    try:
        descriptor = manifest_descriptor(client, reference)
    except DistributionError as error:
        if str(error) != "registry_artifact_missing":
            raise
        client.run(["copy", "--from-oci-layout", f"{root}@{observed.manifest_digest}", reference])
        descriptor = manifest_descriptor(client, reference)
    if descriptor["digest"] != observed.manifest_digest or descriptor["size"] != len(observed.manifest):
        raise DistributionError("project_image_output_conflict")
    immutable = f"{registry}@{observed.manifest_digest}"
    if client.raw(["manifest", "fetch", immutable]) != observed.manifest:
        raise DistributionError("registry_manifest_hash_mismatch")
    # 原生镜像与文件组共用有界描述符检查，仍独立回核本地构建来源。
    manifest = decode_json(observed.manifest)
    verification.require_many({row["digest"]: row["size"] for row in [manifest["config"], *manifest["layers"]]})
    verified = verify_project_image(group, source_root, root, context)
    if verified.manifest_digest != observed.manifest_digest:
        raise DistributionError("project_image_changed_during_transfer")
    return immutable
