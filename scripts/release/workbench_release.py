"""离线核对工作台的最终 OCI 内容，并生成或复核同一批次的公开附件。"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any

from agent_contracts.deployment.oci import LinuxAmd64ManifestLockV1, verify_oci_manifest_v1
from scripts.assets.locked_inputs import decode_json, read_bytes, read_json, regular_digest
from scripts.common.release_identity import load_release_identity
from scripts.common.repository_layout import REPOSITORY_ROOT

REPOSITORY = "Xinbo-Liu/LyraFlock"
_ROLES = {"setup": "workbench-setup", "workbench": "workbench"}
_DOCUMENTS = {
    "LICENSE": "LICENSE", "THIRD_PARTY_NOTICES.md": "THIRD_PARTY_NOTICES.md",
    "maintain.sh": "deploy/standalone/maintain.sh",
}
_REPORTS = ("workbench.cdx.json", "setup.cdx.json", "postgres.cdx.json")


def installation_guide(root: Path = REPOSITORY_ROOT) -> bytes:
    """为正式附件与离线包保留同一份安装正文，只移除仓库自动生成的目录导航。"""
    # 公开复核运行器仅有标准库，不引入 Markdown 渲染器。按独占行识别导航边界。
    source = read_bytes(root / "deploy/standalone/README.md", max_bytes=8 * 1024**2)
    lines = source.splitlines(keepends=True)
    begin = b"<!-- BEGIN GENERATED: scripts.docs.sync_repository_responsibilities -->"
    end = b"<!-- END GENERATED: scripts.docs.sync_repository_responsibilities -->"
    markers = [(i, marker) for i, line in enumerate(lines) if (marker := line.rstrip(b"\r\n")) in (begin, end)]
    if not markers:
        return source
    if [marker for _, marker in markers] != [begin, end]:
        raise ValueError("安装手册的仓库导航边界不完整或重复")
    first, last = markers[0][0], markers[1][0]
    if first and lines[first - 1] in (b"\n", b"\r\n"):
        first -= 1
    return b"".join(lines[:first] + lines[last + 1:])


def _render(template: bytes, **values: str) -> bytes:
    """只替换单机发行模板中唯一的具名占位符，保留 Bash 和 Compose 自身的变量。"""
    for key, value in values.items():
        token = f"@@{key}@@".encode("ascii")
        if template.count(token) != 1:
            raise ValueError(f"单机发行模板必须恰好包含一个 {key} 占位符")
        template = template.replace(token, value.encode("ascii"))
    if b"@@" in template:
        raise ValueError("单机发行模板仍有未识别的占位符")
    return template


def render_compose(root: Path, images: dict[str, str], postgres: str | None = None, *, public: bool = False) -> bytes:
    """只替换模板里的三个镜像引用，保留 Compose 的环境变量及原始字节布局。"""
    locked = read_json(root / "release/supply-chain.lock.json")["container_images"]["application_postgres"]
    if postgres in images.values():
        raise ValueError("数据库镜像标签不能与待构建目标重复")
    template = read_bytes(root / "deploy/standalone/compose.template.yaml", max_bytes=128 * 1024)
    if public:
        if postgres is not None or not re.fullmatch(r"postgres@sha256:[0-9a-f]{64}", locked):
            raise ValueError("公开单机发行只能引用锁定数据库镜像")
        for role in ("workbench", "setup"):
            prefix = f"ghcr.io/{REPOSITORY.lower()}-{role}@"
            if not re.fullmatch(rf"{re.escape(prefix)}sha256:[0-9a-f]{{64}}", images[role]):
                raise ValueError("公开单机镜像必须使用对应项目的完整仓库摘要")
        template = template.replace(b"pull_policy: never", b"pull_policy: missing")
    return _render(template, WEB=images["workbench"], SETUP=images["setup"], POSTGRES=postgres or locked)


def _hash(path: Path) -> str:
    """对常规文件进行有界读取，签名和归档不接受链接。"""
    return regular_digest(path, maximum_bytes=2**31 - 1)


def _blob(layout: Path, descriptor: dict[str, Any]) -> Path:
    """只从 OCI 目录读取已声明大小且摘要相等的内容。"""
    digest = descriptor["digest"]
    if ("urls" in descriptor or "data" in descriptor or not isinstance(digest, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)):
        raise ValueError("OCI 内容须使用本地摘要引用")
    path = layout / "blobs/sha256" / digest[7:]
    if path.resolve() != path or path.stat().st_size != descriptor["size"] or _hash(path) != digest[7:]:
        raise ValueError("OCI 内容和描述符不一致")
    return path


def inspect_image(layout: Path, role: str, commit: str, version: str) -> dict[str, str]:
    """单一平台输出的仓库摘要取自实际 manifest，不能用本机配置 ID 代替。"""
    index = read_json(layout / "index.json")
    if read_json(layout / "oci-layout") != {"imageLayoutVersion": "1.0.0"} or index["schemaVersion"] != 2:
        raise ValueError("单机镜像 OCI 布局无效")
    descriptor, = index["manifests"]
    if descriptor["mediaType"] == "application/vnd.oci.image.index.v1+json":
        nested = read_json(_blob(layout, descriptor))
        if nested.get("schemaVersion") != 2:
            raise ValueError("单机镜像 OCI 索引无效")
        descriptor, = nested["manifests"]
    platform = descriptor.get("platform", {})
    if (descriptor["mediaType"] != "application/vnd.oci.image.manifest.v1+json"
            or platform.get("os", "linux") != "linux" or platform.get("architecture", "amd64") != "amd64"):
        raise ValueError("单机镜像清单无效")
    raw = read_bytes(_blob(layout, descriptor))
    verify_oci_manifest_v1(LinuxAmd64ManifestLockV1(descriptor["digest"]), raw)
    manifest = decode_json(raw)
    for layer in manifest["layers"]:
        _blob(layout, layer)
    config = read_json(_blob(layout, manifest["config"]))
    runtime = config["config"]
    labels = runtime["Labels"]
    expected = {
        "org.opencontainers.image.source": f"https://github.com/{REPOSITORY}",
        "org.opencontainers.image.revision": commit, "org.opencontainers.image.version": version,
        "com.lyraflock.image.role": _ROLES[role],
    }
    module = "lyraflock_server.oci.standalone" if role == "workbench" else "scripts.operations.workbench_compose.setup"
    if ((config["os"], config["architecture"]) != ("linux", "amd64")
            or runtime["Entrypoint"] != ["python", "-B", "-m", module]
            or any(labels.get(key) != value for key, value in expected.items())
            or (role == "workbench" and runtime["User"] != "10001:10001")):
        raise ValueError(f"{role} 镜像平台、角色或源码身份不一致")
    return {
        "reference": f"ghcr.io/{REPOSITORY.lower()}-{role}@{descriptor['digest']}",
        "config": manifest["config"]["digest"],
    }


def _json(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode()


def freeze(batch: Path, commit: str, tag: str, *, verify: bool) -> None:
    """发行前后用同一套规则核对来源、镜像、配套材料和清单，不修改已冻结的文件。"""
    root = REPOSITORY_ROOT
    release = load_release_identity(root / "release/current.json")
    if not re.fullmatch("[0-9a-f]{40}", commit) or tag != "v" + release.release_version:
        raise ValueError("发布标签与源码选择的版本不一致")
    files = batch / "files"

    def materialize(name: str, payload: bytes) -> None:
        path = files / name
        if verify:
            if read_bytes(path, max_bytes=8 * 1024**2) != payload:
                raise ValueError(f"冻结内容不一致 {name}")
        else:
            with path.open("xb") as stream:
                stream.write(payload)

    images = {role: inspect_image(batch / "images" / role, role, commit, release.release_version) for role in _ROLES}
    refs = {name: image["reference"] for name, image in images.items()}
    materialize("compose.yaml", render_compose(root, refs, public=True))
    installer = read_bytes(root / "deploy/standalone/install.sh", max_bytes=128 * 1024)
    materialize("install.sh", _render(installer, REPO=REPOSITORY, TAG=tag, COMMIT=commit))
    materialize("workbench-guide.md", installation_guide(root))
    for filename, source in _DOCUMENTS.items():
        materialize(filename, read_bytes(root / source, max_bytes=8 * 1024**2))
    for report in _REPORTS:
        sbom = json.loads(read_bytes(files / report, max_bytes=128 * 1024**2))
        if sbom.get("bomFormat") != "CycloneDX" or not sbom.get("components"):
            raise ValueError(f"缺少有效的镜像物料清单 {report}")
    locks = ("release/current.json", "release/supply-chain.lock.json", "deploy/system-packages.lock.json",
             "uv.lock", "frontend/package-lock.json", "deploy/workbench-compose.Dockerfile")
    postgres = read_json(root / "release/supply-chain.lock.json")["container_images"]["application_postgres"]
    names = {*_DOCUMENTS, *_REPORTS, "source.tar.gz", "compose.yaml", "install.sh", "workbench-guide.md"}
    manifest = {
        "schema": "lyraflockWorkbenchRelease/v1", "repository": REPOSITORY, "commit": commit, "tag": tag,
        **asdict(release), "platform": "linux/amd64", "images": {**images, "postgres": {"reference": postgres}},
        "support": {"engine": "29.1.3", "compose": release.toolchain_versions.compose,
                    "postgres_major": 18, "install": "fresh", "upgrade": False,
                    "restore": "same-release", "restore_requires_same_engine": True,
                    "restore_requires_unchanged_source": True},
        "inputs": {name: _hash(root / name) for name in locks},
        "files": {name: _hash(files / name) for name in names},
    }
    materialize("release-manifest.json", _json(manifest))
    names.add("release-manifest.json")
    materialize("SHA256SUMS", "".join(f"{_hash(files / name)}  {name}\n" for name in sorted(names)).encode())
    if {entry.name for entry in files.iterdir()} != names | {"SHA256SUMS"}:
        raise ValueError("公开目录包含未登记的附件")
    print(hashlib.sha256((files / "SHA256SUMS").read_bytes()).hexdigest())


def check_compose(config: dict[str, Any], manifest: dict[str, Any]) -> None:
    """检查 Compose 真实展开后的服务、镜像、存储与监听范围。"""
    images = manifest["images"]
    services = config["services"]
    roles = {"prepare": "setup", "setup": "setup", "web": "workbench", "db": "postgres", "maintenance": "setup"}
    if (set(services) != set(roles) or not config["networks"]["data"]["internal"]
            or services["prepare"].get("network_mode") != "none"
            or services["maintenance"].get("network_mode") != "none"
            or services["maintenance"].get("profiles") != ["admin"]
            or services["setup"].get("profiles") != ["admin"]
            or services["web"].get("user") != "10001:10001"):
        raise ValueError("展开的工作台服务或隔离配置不一致")
    for service, role in roles.items():
        spec = services[service]
        if (spec.get("image") != images[role]["reference"] or spec.get("pull_policy") != "missing"
                or spec.get("security_opt") != ["no-new-privileges=true"]
                or "build" in spec or spec.get("privileged") or not spec.get("read_only")
                or "ALL" not in spec.get("cap_drop", []) or (service != "web" and spec.get("ports"))
                or any(mount["type"] != "volume" for mount in spec.get("volumes", []))):
            raise ValueError(f"展开的服务配置不符合单机发行合同 {service}")
    port, = services["web"]["ports"]
    if (port.get("host_ip"), str(port["published"]), port["target"]) != ("127.0.0.1", "8443", 8443):
        raise ValueError("工作台默认端口必须仅发布到 IPv4 回环地址")


def main() -> None:
    """只在构建时写入新文件，上传前重新计算全部内容。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("freeze", "verify", "config"))
    parser.add_argument("batch", type=Path)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--commit", required=True)
    args = parser.parse_args()
    batch = args.batch.absolute()
    if args.operation == "config":
        manifest = read_json(batch / "files/release-manifest.json")
        if (manifest["tag"], manifest["commit"]) != (args.tag, args.commit):
            raise ValueError("工作台发布身份不一致")
        check_compose(read_json(batch / "config.json"), manifest)
    else:
        freeze(batch, args.commit, args.tag, verify=args.operation == "verify")


if __name__ == "__main__":
    main()
