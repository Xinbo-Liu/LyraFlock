"""标准离线包的只读成员、内容与镜像归档核验；不构建或发布制品。"""

from __future__ import annotations

import hashlib
import io
import os
import re
import stat
import sys
import tarfile
import zlib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from agent_contracts.deployment.package import (
    DEPLOYMENT_PACKAGE_DESCRIPTION,
    DeploymentPackage,
    PackageFile,
    decode_deployment_package,
    package_relative_path,
)
from agent_contracts.deployment.release import deployment_file_tree_digest
from agent_contracts.foundation.strict_json import loads_strict_json
from scripts.common.file_identity import is_filesystem_link_or_reparse_point
from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file

_MAX_MEMBER_BYTES = 8 * 1024**3
MAX_DESCRIPTION_BYTES = 16 * 1024**2


class _ArchiveReader(io.RawIOBase):
    """将既有稳定顺序句柄适配给归档库，不增加另一套文件打开逻辑。"""

    def __init__(self, reader: StableFileReader) -> None:
        self.reader = reader

    def read(self, size: int = -1, /) -> bytes:
        if size < 0:
            raise ValueError("archive_read_must_be_bounded")
        return self.reader.read(size) if size else b""


def package_file_identity(
    path: Path, relative: str, *, on_chunk: Callable[[bytes], object] | None = None,
) -> PackageFile:
    """同一稳定句柄生成成员身份，调用方可同步消费已读取块；本函数不写文件。"""

    def consume(reader: StableFileReader) -> PackageFile:
        digest = hashlib.sha256()
        size = 0
        executable = bool(reader.metadata.st_mode & 0o111)
        while block := reader.read(1024 * 1024):
            digest.update(block)
            size += len(block)
            if on_chunk is not None:
                on_chunk(block)
        return PackageFile(relative, digest.hexdigest(), size, executable)

    return consume_stable_regular_file(path, max_bytes=_MAX_MEMBER_BYTES, allow_empty=True, consumer=consume)


def description_bytes(path: Path) -> bytes:
    """有界读取静态描述，不依赖宿主安装包或业务服务。"""

    return consume_stable_regular_file(
        path, max_bytes=MAX_DESCRIPTION_BYTES, allow_empty=False, consumer=StableFileReader.read_all,
    )


def package_snapshot_files(package: DeploymentPackage) -> tuple[str, ...]:
    """包描述与载荷共同进入既有 release 快照，保持确定性路径顺序。"""

    return tuple(sorted([*(item.path for item in package.files), DEPLOYMENT_PACKAGE_DESCRIPTION.as_posix()]))


def validate_package_path_budget(
    *, roots: Sequence[Path], relative_paths: Sequence[str], generated_paths: Sequence[Path] = (),
) -> None:
    """按目标文件系统检查最终、暂存及动态文件路径，不创建目录或读取文件正文。

    调用方提供实际布局生成路径，包括原子写入临时名；包成员仍来自冻结清单。
    Linux 路径以 UTF-8 字节计量，完整路径包含系统调用所需的终止字节。
    本检查不代替安装入口原有的 owner、目录身份和链接校验。
    """

    if sys.platform != "linux":
        raise ValueError("package_path_platform_unsupported")
    relative = tuple(package_relative_path(path) for path in relative_paths)
    paths = [*(root / name for root in roots for name in relative), *roots, *generated_paths]
    cache: dict[Path, tuple[int, int]] = {}

    def limits(directory: Path) -> tuple[int, int]:
        if directory not in cache:
            try:
                values = os.pathconf(directory, "PC_PATH_MAX"), os.pathconf(directory, "PC_NAME_MAX")
            except FileNotFoundError:
                values = limits(directory.parent)
            except (OSError, ValueError) as error:
                raise ValueError(f"package_path_budget_unavailable:{directory}") from error
            if any(value <= 0 for value in values):
                raise ValueError(f"package_path_budget_unavailable:{directory}")
            cache[directory] = values
        return cache[directory]

    for path in paths:
        if not path.is_absolute() or ".." in path.parts or "\0" in str(path):
            raise ValueError("package_path_invalid")
        parent = Path(path.anchor)
        for component in path.parts[1:]:
            path_limit, component_limit = limits(parent)
            current = parent / component
            component_bytes = len(component.encode("utf-8"))
            path_bytes = len(str(current).encode("utf-8")) + 1
            if component_bytes > component_limit:
                raise ValueError(
                    f"package_path_component_limit:{component_bytes}:{component_limit}:{current}"
                )
            if path_bytes > path_limit:
                raise ValueError(f"package_path_full_limit:{path_bytes}:{path_limit}:{current}")
            parent = current


def package_snapshot_digest(package: DeploymentPackage) -> str:
    """计算可复制 release 成员的摘要，原 Git 树身份仍独立保留。"""

    return deployment_file_tree_digest(sorted([
        *((item.path, item.sha256) for item in package.files),
        (DEPLOYMENT_PACKAGE_DESCRIPTION.as_posix(), package.description_digest),
    ]))


def _inventory(root: Path) -> tuple[str, ...]:
    """只枚举无链接普通目录及单链接文件；不跟随符号链接或重解析点。"""

    if not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError("package_root_invalid")
    members = []
    for parent, directories, files in os.walk(root, followlinks=False):
        for name in directories + files:
            path = Path(parent) / name
            metadata = path.lstat()
            if is_filesystem_link_or_reparse_point(path, metadata=metadata):
                raise ValueError("package_member_link_forbidden")
            if stat.S_ISDIR(metadata.st_mode):
                continue
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                raise ValueError("package_member_type_invalid")
            members.append(package_relative_path(path.relative_to(root).as_posix()))
    return tuple(sorted(members))


def _verify_package(
    root: Path, *, expected_description_sha256: str | None, include_image_payload: bool,
) -> DeploymentPackage:
    """共用描述、成员与模式核验；只有明确镜像原件角色可延后到业务输入验收。"""

    before = _inventory(root)
    raw = description_bytes(root / DEPLOYMENT_PACKAGE_DESCRIPTION)
    package = decode_deployment_package(raw)
    if raw != package.canonical_bytes():
        raise ValueError("package_description_not_canonical")
    if expected_description_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_description_sha256:
        raise ValueError("package_description_digest_mismatch")
    if before != package_snapshot_files(package):
        raise ValueError("package_member_inventory_mismatch")
    image_archives = {item["archive"] for item in package.images.values()} if not include_image_payload else set()
    for expected in package.files:
        path = root / expected.path
        if expected.path in image_archives:
            if path.lstat().st_size != expected.size_bytes:
                raise ValueError(f"package_member_size_mismatch:{expected.path}")
        else:
            observed = package_file_identity(path, expected.path)
            if (observed.sha256, observed.size_bytes) != (expected.sha256, expected.size_bytes):
                raise ValueError(f"package_member_content_mismatch:{expected.path}")
        if os.name == "posix" and stat.S_IMODE(path.lstat().st_mode) != (0o755 if expected.executable else 0o644):
            raise ValueError(f"package_member_mode_mismatch:{expected.path}")
    if _inventory(root) != before or description_bytes(root / DEPLOYMENT_PACKAGE_DESCRIPTION) != raw:
        raise ValueError("package_input_changed")
    return package


def verify_package(root: Path, *, expected_description_sha256: str | None = None) -> DeploymentPackage:
    """逐件核验完整包、精确成员与权限，不查询 Git、Docker、网络或宿主 Python。"""

    return _verify_package(root, expected_description_sha256=expected_description_sha256, include_image_payload=True)


def verify_package_management(root: Path, *, expected_description_sha256: str | None = None) -> DeploymentPackage:
    """交接前核验全部管理载荷；镜像 tar 仅核位置/大小/模式，其内容仍由目标业务计划完整验证。"""

    return _verify_package(root, expected_description_sha256=expected_description_sha256, include_image_payload=False)


def verify_image_archive(path: Path, image_id: str) -> None:
    """沿同一稳定句柄核对 Docker 单镜像归档的配置、层内容与精确成员闭集。"""

    consume_stable_regular_file(
        path, max_bytes=_MAX_MEMBER_BYTES, allow_empty=False,
        consumer=lambda reader: verify_image_archive_stream(reader.read, image_id),
    )


def verify_image_archive_stream(read: Callable[[int], bytes], image_id: str) -> None:
    """顺序验真 docker save 的单镜像 tar，不解包、不保留层正文，也不读取外层下一成员。

    支持直接 Docker 清单及其 OCI 引用闭集，层可为原 tar 或 gzip；不接受未被引用的旧附属配置、
    命名 tag、多镜像、未知元数据和其它压缩格式。归档、展开载荷及元数据总量均独立有界。
    调用方提供仅限当前归档的 read；成功前消费到该边界 EOF，尾部只允许 tar 零填充。
    """

    if re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) is None:
        raise ValueError("package_image_archive_identity_mismatch")
    total = expanded = metadata_bytes = 0
    records: dict[str, tuple[str, int, str | None]] = {}
    documents: dict[str, object] = {}
    directories: set[str] = set()
    metadata_names = {"manifest.json", "index.json", "oci-layout", "repositories"}
    config_names = {image_id[7:] + ".json", "blobs/sha256/" + image_id[7:]}

    def take(size: int) -> bytes:
        nonlocal total
        raw = read(min(size, 1024 * 1024))
        if len(raw) > min(size, 1024 * 1024):
            raise ValueError("package_image_archive_reader_invalid")
        total += len(raw)
        if total > _MAX_MEMBER_BYTES:
            raise ValueError("package_image_archive_size_exceeded")
        return raw

    def exact(size: int) -> bytes:
        value = bytearray()
        while len(value) < size:
            block = take(size - len(value))
            if not block:
                raise ValueError("package_image_archive_truncated")
            value.extend(block)
        return bytes(value)

    while True:
        header = exact(tarfile.BLOCKSIZE)
        if header == bytes(tarfile.BLOCKSIZE):
            if exact(tarfile.BLOCKSIZE) != bytes(tarfile.BLOCKSIZE):
                raise ValueError("package_image_archive_trailer_invalid")
            while block := take(1024 * 1024):
                if any(block):
                    raise ValueError("package_image_archive_trailer_invalid")
            if total % tarfile.BLOCKSIZE:
                raise ValueError("package_image_archive_trailer_invalid")
            break
        try:
            member = tarfile.TarInfo.frombuf(header, encoding="utf-8", errors="strict")
        except (tarfile.TarError, UnicodeError) as error:
            raise ValueError("package_image_archive_header_invalid") from error
        name = package_relative_path(member.name.removesuffix("/") if member.isdir() else member.name)
        if (name in records or name in directories or len(records) + len(directories) >= 16_384
                or member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)
                or not 0 <= member.size <= _MAX_MEMBER_BYTES
                or member.linkname or member.uid or member.gid or member.uname not in {"", "root"}
                or member.gname not in {"", "root"}):
            raise ValueError("package_image_archive_member_invalid")
        if member.isdir():
            if member.size:
                raise ValueError("package_image_archive_member_invalid")
            directories.add(name)
            continue
        blob = re.fullmatch(r"blobs/sha256/([0-9a-f]{64})", name)
        if (name not in metadata_names | config_names and not blob
                and re.fullmatch(r"[0-9a-f]{64}(?:\.json|/layer\.tar)", name) is None):
            raise ValueError("package_image_archive_unbound_members")
        remaining = member.size
        digest, diff_digest = hashlib.sha256(), hashlib.sha256()
        chunks: list[bytes] = []
        decoder = None
        decoder_failed = False
        required_metadata = name in metadata_names | config_names
        capture = required_metadata
        if required_metadata:
            metadata_bytes += member.size
            if metadata_bytes > MAX_DESCRIPTION_BYTES:
                raise ValueError("package_image_archive_metadata_too_large")
        first = True
        while remaining:
            block = exact(min(remaining, 1024 * 1024))
            remaining -= len(block)
            digest.update(block)
            if first:
                first = False
                if block.startswith(b"\x1f\x8b"):
                    decoder = zlib.decompressobj(wbits=31)
                # 引用清单可能位于 blob 之后；这里只保留有界候选，角色仍由最终引用闭合确定。
                capture |= bool(blob and member.size <= MAX_DESCRIPTION_BYTES
                                and b"\0" not in block and block.lstrip().startswith((b"{", b"[")))
            if capture:
                chunks.append(block)
            if decoder is None:
                expanded += len(block)
            elif not decoder_failed:
                pending = block
                while pending:
                    try:
                        value = decoder.decompress(pending, 1024 * 1024)
                    except zlib.error:
                        decoder_failed = True
                        break
                    pending = decoder.unconsumed_tail
                    expanded += len(value)
                    diff_digest.update(value)
                    if decoder.unused_data:
                        decoder_failed = True
                        break
                    if expanded > _MAX_MEMBER_BYTES:
                        raise ValueError("package_image_archive_expanded_size_exceeded")
            if expanded > _MAX_MEMBER_BYTES:
                raise ValueError("package_image_archive_expanded_size_exceeded")
        if blob and blob.group(1) != digest.hexdigest():
            raise ValueError("package_image_archive_identity_mismatch")
        if capture:
            try:
                document = loads_strict_json(b"".join(chunks).decode("utf-8"))
            except (UnicodeError, ValueError, RecursionError) as error:
                if required_metadata:
                    raise ValueError("package_image_archive_metadata_invalid") from error
            else:
                if required_metadata or isinstance(document, dict) and document.get("schemaVersion") == 2:
                    if not required_metadata:
                        metadata_bytes += member.size
                        if metadata_bytes > MAX_DESCRIPTION_BYTES:
                            raise ValueError("package_image_archive_metadata_too_large")
                    documents[name] = document
        decoded = diff_digest.hexdigest() if decoder is not None and decoder.eof and not decoder_failed else None
        records[name] = digest.hexdigest(), member.size, decoded
        padding = -member.size % tarfile.BLOCKSIZE
        if exact(padding) != bytes(padding):
            raise ValueError("package_image_archive_padding_invalid")

    manifest = documents.get("manifest.json")
    if not isinstance(manifest, list) or len(manifest) != 1 or not isinstance(manifest[0], dict):
        raise ValueError("package_image_archive_manifest_invalid")
    image = manifest[0]
    config, layers = image.get("Config"), image.get("Layers")
    if (set(image) - {"Config", "RepoTags", "Layers", "LayerSources"} or image.get("LayerSources") not in (None, {})
            or image.get("RepoTags") not in (None, []) or not isinstance(config, str) or config not in config_names
            or config not in records or records[config][0] != image_id[7:]
            or not isinstance(layers, list) or len(layers) > 256
            or any(not isinstance(layer, str) or layer not in records or layer == config for layer in layers)):
        raise ValueError("package_image_archive_identity_mismatch")
    configuration = documents.get(config)
    rootfs = configuration.get("rootfs") if isinstance(configuration, dict) else None
    if (not isinstance(configuration, dict) or configuration.get("os") != "linux"
            or configuration.get("architecture") != "amd64" or not isinstance(rootfs, dict)
            or set(rootfs) != {"type", "diff_ids"} or rootfs["type"] != "layers"):
        raise ValueError("package_image_archive_layer_identity_mismatch")
    allowed = {"manifest.json", config, *layers}
    layer_digests = [records[layer][0] for layer in layers]
    if "repositories" in records:
        if documents.get("repositories") != {}:
            raise ValueError("package_image_archive_named_tags")
        allowed.add("repositories")

    def descriptor(value: object, media_types: set[str]) -> str:
        if not isinstance(value, dict):
            raise ValueError("package_image_archive_oci_invalid")
        digest_value = value.get("digest")
        if (set(value) - {"mediaType", "digest", "size", "platform", "annotations"}
                or not isinstance(value.get("mediaType"), str) or value["mediaType"] not in media_types
                or not isinstance(digest_value, str)
                or re.fullmatch(r"sha256:[0-9a-f]{64}", digest_value) is None
                or type(value.get("size")) is not int or value.get("annotations") not in (None, {})
                or value.get("platform") not in (None, {"os": "linux", "architecture": "amd64"})):
            raise ValueError("package_image_archive_oci_invalid")
        path = "blobs/sha256/" + digest_value[7:]
        if path not in records or records[path][:2] != (digest_value[7:], value["size"]):
            raise ValueError("package_image_archive_oci_identity_mismatch")
        allowed.add(path)
        return path

    if "index.json" in records or "oci-layout" in records:
        if documents.get("oci-layout") != {"imageLayoutVersion": "1.0.0"}:
            raise ValueError("package_image_archive_oci_invalid")
        allowed.update(("index.json", "oci-layout"))
        index_types = {
            "application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
        }
        manifest_types = {
            "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json",
        }
        current = documents.get("index.json")
        for depth in range(3):
            if (not isinstance(current, dict) or set(current) - {"schemaVersion", "mediaType", "manifests"}
                    or current.get("schemaVersion") != 2 or current.get("mediaType") not in (None, *index_types)
                    or not isinstance(current.get("manifests"), list) or len(current["manifests"]) != 1):
                raise ValueError("package_image_archive_oci_invalid")
            selected = current["manifests"][0]
            selected_path = descriptor(selected, index_types | manifest_types)
            current = documents.get(selected_path)
            if selected["mediaType"] in manifest_types:
                break
            if depth == 2:
                raise ValueError("package_image_archive_oci_invalid")
        if (not isinstance(current, dict) or set(current) - {"schemaVersion", "mediaType", "config", "layers"}
                or current.get("schemaVersion") != 2 or current.get("mediaType") not in (None, *manifest_types)
                or not isinstance(current.get("layers"), list)):
            raise ValueError("package_image_archive_oci_invalid")
        config_path = descriptor(current.get("config"), {
            "application/vnd.oci.image.config.v1+json", "application/vnd.docker.container.image.v1+json",
        })
        layer_types = {
            "application/vnd.oci.image.layer.v1.tar", "application/vnd.oci.image.layer.v1.tar+gzip",
            "application/vnd.docker.image.rootfs.diff.tar", "application/vnd.docker.image.rootfs.diff.tar.gzip",
        }
        if config_path != config or [descriptor(item, layer_types) for item in current["layers"]] != layers:
            raise ValueError("package_image_archive_oci_identity_mismatch")
        for index, item in enumerate(current["layers"]):
            if item["mediaType"].endswith(("+gzip", ".gzip")):
                decoded = records[layers[index]][2]
                if decoded is None:
                    raise ValueError("package_image_archive_layer_invalid")
                layer_digests[index] = decoded
    if rootfs["diff_ids"] != ["sha256:" + digest for digest in layer_digests]:
        raise ValueError("package_image_archive_layer_identity_mismatch")
    parents = {parent.as_posix() for name in allowed for parent in Path(name).parents if parent.as_posix() != "."}
    if set(records) != allowed or not directories <= parents:
        raise ValueError("package_image_archive_unbound_members")


def verify_package_archive(
    path: Path, *, expected_description_sha256: str | None = None,
    metadata_consumers: Mapping[str, Callable[[bytes], object]] | None = None,
) -> tuple[DeploymentPackage, str, int]:
    """单遍核验标准 tar.gz 原件、首成员描述及精确载荷，返回描述、归档摘要和大小。

    归档按描述优先、载荷路径排序保存；只接受构建器的规范头部、权限和零填充。
    稳定源句柄同时计算压缩原件摘要，内存只保留有界描述和当前块，不解包或重新扫描。
    metadata_consumers 可只读解释指定小型成员；成员须已在描述中声明，单项仍受描述字节上限约束。
    """
    def inspect(reader: StableFileReader) -> tuple[DeploymentPackage, str, int]:
        original_digest = hashlib.sha256()
        original_size = 0
        compressed = reader.read(10)
        if compressed != b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff":
            raise ValueError("package_archive_gzip_header_invalid")
        original_digest.update(compressed)
        original_size += len(compressed)
        decoder = zlib.decompressobj(wbits=31)

        def read(size: int) -> bytes:
            """仅展开当前所需字节，并拒绝拼接 gzip、尾随数据和截断。"""
            nonlocal compressed, original_size
            output = bytearray()
            while len(output) < size:
                if decoder.eof:
                    if decoder.unused_data or compressed or reader.read(1):
                        raise ValueError("package_archive_trailing_data")
                    break
                if not compressed:
                    compressed = reader.read(64 * 1024)
                    if not compressed:
                        raise ValueError("package_archive_truncated")
                    original_digest.update(compressed)
                    original_size += len(compressed)
                output.extend(decoder.decompress(compressed, size - len(output)))
                compressed = decoder.unconsumed_tail
                if decoder.unused_data:
                    raise ValueError("package_archive_trailing_data")
            return bytes(output)

        first = read(tarfile.BLOCKSIZE)
        try:
            header = tarfile.TarInfo.frombuf(first, encoding="utf-8", errors="strict")
        except (tarfile.TarError, UnicodeError) as error:
            raise ValueError("package_archive_description_missing") from error
        if header.name != DEPLOYMENT_PACKAGE_DESCRIPTION.as_posix() or not 0 < header.size <= MAX_DESCRIPTION_BYTES:
            raise ValueError("package_archive_description_missing")
        expected_header = tarfile.TarInfo(DEPLOYMENT_PACKAGE_DESCRIPTION.as_posix())
        expected_header.size, expected_header.mode = header.size, 0o644
        if first != expected_header.tobuf(format=tarfile.PAX_FORMAT, encoding="utf-8"):
            raise ValueError("package_archive_header_invalid")
        raw = read(header.size)
        if len(raw) != header.size:
            raise ValueError("package_archive_truncated")
        package = decode_deployment_package(raw)
        if raw != package.canonical_bytes():
            raise ValueError("package_description_not_canonical")
        if expected_description_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_description_sha256:
            raise ValueError("package_description_digest_mismatch")
        if sum(item.size_bytes for item in package.files) > _MAX_MEMBER_BYTES:
            raise ValueError("package_archive_payload_size_exceeded")
        metadata = metadata_consumers or {}
        if not metadata.keys() <= {item.path for item in package.files} or any(
            item.size_bytes > MAX_DESCRIPTION_BYTES for item in package.files if item.path in metadata
        ):
            raise ValueError("package_archive_metadata_member_invalid")
        padding = -header.size % tarfile.BLOCKSIZE
        if read(padding) != bytes(padding):
            raise ValueError("package_archive_padding_invalid")
        expanded_size = tarfile.BLOCKSIZE + header.size + padding
        image_ids = {image["archive"]: image["image_id"] for image in package.images.values()}

        def consume_member(item: PackageFile) -> None:
            """在当前成员内统一校验正文、内层镜像和小材料，不改变归档顺序。"""
            digest = hashlib.sha256()
            remaining = item.size_bytes
            chunks: list[bytes] = []

            def member_bytes(size: int) -> bytes:
                """内层镜像和外层摘要消费同一成员范围，读取不能跨入下一 tar 头。"""
                nonlocal remaining
                if size < 0:
                    raise ValueError("package_archive_unbounded_read")
                requested = min(size, remaining)
                block = read(requested)
                if len(block) != requested:
                    raise ValueError("package_archive_truncated")
                digest.update(block)
                if item.path in metadata:
                    chunks.append(block)
                remaining -= len(block)
                return block

            if item.path in image_ids:
                verify_image_archive_stream(member_bytes, image_ids[item.path])
                if remaining:
                    raise ValueError("package_image_archive_incomplete_read")
            else:
                while remaining:
                    member_bytes(min(remaining, 1024 * 1024))
            if digest.hexdigest() != item.sha256:
                raise ValueError("package_archive_member_content_mismatch")
            if item.path in metadata:
                metadata[item.path](b"".join(chunks))

        for item in package.files:
            expected_header = tarfile.TarInfo(item.path)
            expected_header.size = item.size_bytes
            expected_header.mode = 0o755 if item.executable else 0o644
            expected_raw = expected_header.tobuf(format=tarfile.PAX_FORMAT, encoding="utf-8")
            if read(len(expected_raw)) != expected_raw:
                raise ValueError("package_archive_member_header_mismatch")
            consume_member(item)
            padding = -item.size_bytes % tarfile.BLOCKSIZE
            if read(padding) != bytes(padding):
                raise ValueError("package_archive_padding_invalid")
            expanded_size += len(expected_raw) + item.size_bytes + padding
        trailer_size = 2 * tarfile.BLOCKSIZE
        trailer_size += -(expanded_size + trailer_size) % tarfile.RECORDSIZE
        if read(trailer_size) != bytes(trailer_size) or read(1):
            raise ValueError("package_archive_trailer_invalid")
        return package, original_digest.hexdigest(), original_size

    try:
        return consume_stable_regular_file(path, max_bytes=_MAX_MEMBER_BYTES, allow_empty=False, consumer=inspect)
    except zlib.error as error:
        raise ValueError("package_archive_compression_invalid") from error
