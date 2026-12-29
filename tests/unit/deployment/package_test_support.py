"""标准包与镜像归档测试共用的微型字节构造，不运行工具或容器。"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile

from agent_contracts.deployment.package import DeploymentPackage


def image_archive_members(*, compressed: bool = False) -> tuple[dict[str, bytes], str]:
    """构造一层真实 tar 与 Docker/OCI 引用关系；只验证归档，不运行容器。"""

    raw_layer = io.BytesIO()
    with tarfile.open(fileobj=raw_layer, mode="w") as archive:
        content = b"synthetic layer member\n"
        info = tarfile.TarInfo("{fixture}.txt")
        info.size = len(content)
        archive.addfile(info, io.BytesIO(content))
    layer = raw_layer.getvalue()
    config = json.dumps({"architecture": "amd64", "os": "linux", "rootfs": {
        "type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(layer).hexdigest()],
    }}).encode()
    members: dict[str, bytes] = {}

    def blob(raw: bytes, media_type: str) -> dict[str, object]:
        digest = hashlib.sha256(raw).hexdigest()
        members["blobs/sha256/" + digest] = raw
        return {"mediaType": media_type, "digest": "sha256:" + digest, "size": len(raw)}

    configuration = blob(config, "application/vnd.oci.image.config.v1+json")
    payload = blob(gzip.compress(layer, mtime=0) if compressed else layer,
                   "application/vnd.oci.image.layer.v1.tar" + ("+gzip" if compressed else ""))
    manifest = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "config": configuration, "layers": [payload]}
    reference = blob(json.dumps(manifest).encode(), "application/vnd.oci.image.manifest.v1+json")
    members.update({
        "index.json": json.dumps({"schemaVersion": 2, "manifests": [reference]}).encode(),
        "oci-layout": b'{"imageLayoutVersion":"1.0.0"}',
        "manifest.json": json.dumps([{
            "Config": "blobs/sha256/" + str(configuration["digest"])[7:], "RepoTags": None,
            "Layers": ["blobs/sha256/" + str(payload["digest"])[7:]],
        }]).encode(),
    })
    return members, str(configuration["digest"])


def package_archive_bytes(package: DeploymentPackage, payloads: dict[str, bytes], mutation: str = "") -> bytes:
    """按静态描述生成微型协议样本；成员模式不依赖测试宿主文件系统的执行位。"""

    executables = {item.path for item in package.files if item.executable}
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as archive:
        names = ["deploy/package.json", *payloads]
        if mutation == "description_not_first":
            names[0], names[1] = names[1], names[0]
        elif mutation == "missing":
            names.pop()
        elif mutation == "extra":
            names.append("onsite.txt")
        elif mutation == "reordered":
            names[-1], names[-2] = names[-2], names[-1]
        for name in names:
            member = tarfile.TarInfo(name)
            content = package.canonical_bytes() if name == "deploy/package.json" else payloads.get(name, b"site")
            member.mode = 0o755 if name in executables else 0o644
            if name == "deploy/deploy.py":
                if mutation == "content":
                    content = b"other"
                elif mutation == "mode":
                    member.mode = 0o755
                elif mutation == "owner":
                    member.uname = "private-operator"
                elif mutation == "pax_note":
                    member.pax_headers = {"comment": "private-host"}
                elif mutation == "link":
                    member.type, member.linkname, content = tarfile.SYMTYPE, "../private", b""
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    if mutation == "tar_tail":
        raw.write(b"private-tail")
    compressed = io.BytesIO()
    with gzip.GzipFile(fileobj=compressed, mode="wb", filename="private-host" if mutation == "gzip_name" else "",
                       mtime=0) as output:
        output.write(raw.getvalue())
    result = compressed.getvalue()
    if mutation == "concatenated_gzip":
        result += gzip.compress(b"", mtime=0)
    elif mutation == "truncated":
        result = result[:-3]
    elif mutation == "gzip_crc":
        result = result[:-8] + bytes([result[-8] ^ 1]) + result[-7:]
    return result
