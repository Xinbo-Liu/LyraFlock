"""安装制品行为测试共用的合法 wheel 与既有 manifest 夹具，不模拟宿主发布。"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import zipfile
from functools import cache
from pathlib import Path

from agent_contracts.release_identity import APPLICATION_VERSION
from scripts.common.candidate_wheel import CandidateWheel, read_candidate_wheel
from scripts.common.python_layout import repository_layout_declarations, repository_package_source_path
from scripts.common.repository_layout import REPOSITORY_ROOT

SOURCE_COMMIT = "c" * 40


def digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def canonical(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


@cache
def project_wheel_bytes(*, structural: bool = False) -> bytes:
    """按项目布局收集 wheel 包。结构样本只含包初始化文件和部署目录合同。"""
    layout = repository_layout_declarations()
    if structural:
        contracts = REPOSITORY_ROOT / repository_package_source_path("agent_contracts", layout)
        members = {"agent_contracts/" + name: (contracts / name).read_bytes()
                   for name in ("__init__.py", "deployment/runtime_layout.py")}
    else:
        members = {}
        for package in layout:
            if package.distribution != "wheel":
                continue
            root = REPOSITORY_ROOT / package.source_path
            for directory, children, files in root.walk():
                if "__pycache__" in children:
                    children.remove("__pycache__")
                for name in files:
                    path = directory / name
                    if path.suffix not in {".pyc", ".pyo"} and path.is_file():
                        members[path.relative_to(root.parent).as_posix()] = path.read_bytes()
    metadata_root = "lyraflock-" + APPLICATION_VERSION + ".dist-info"
    members[metadata_root + "/METADATA"] = (
        "Metadata-Version: 2.1\nName: lyraflock\nVersion: " + APPLICATION_VERSION + "\n"
    ).encode()
    members[metadata_root + "/WHEEL"] = b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    return wheel_bytes(members)


def wheel_bytes(members: dict[str, bytes]) -> bytes:
    """为合法及损坏业务资源生成自洽 RECORD，避免被外层摘要先行截断测试。"""
    metadata_root = next(name.split("/")[0] for name in members if name.endswith(".dist-info/METADATA"))
    members = {name: raw for name, raw in members.items() if name != metadata_root + "/RECORD"}
    record = io.StringIO(newline="")
    writer = csv.writer(record, lineterminator="\n")
    for name, raw in sorted(members.items()):
        encoded = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode()
        writer.writerow((name, "sha256=" + encoded, len(raw)))
    writer.writerow((metadata_root + "/RECORD", "", ""))
    members[metadata_root + "/RECORD"] = record.getvalue().encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, raw in sorted(members.items()):
            archive.writestr(name, raw)
    return buffer.getvalue()


def candidate_context(tmp_path: Path, *, source_commit: str = SOURCE_COMMIT,
                      wheel_content: bytes | None = None) -> CandidateWheel:
    """未指定内容时使用结构样本。将同一 wheel 的摘要登记到各处，交由实际读取器核验。"""
    context = tmp_path / "context"
    inputs = context / "build-inputs"
    wheel_root = inputs / "project-runtime-wheel"
    wheel_root.mkdir(parents=True)
    filename = "lyraflock-" + APPLICATION_VERSION + "-py3-none-any.whl"
    raw = project_wheel_bytes(structural=True) if wheel_content is None else wheel_content
    wheel_sha256 = hashlib.sha256(raw).hexdigest()
    (wheel_root / filename).write_bytes(raw)
    inventory = canonical({"schema_version": 1, "wheel_count": 1,
                           "wheels": [{"filename": filename, "sha256": wheel_sha256}]})
    (inputs / "project-runtime-wheel-inventory.json").write_bytes(inventory)
    body = {
        "schema_version": 1, "source_commit": source_commit,
        "candidate_lock_digest": digest(b"candidate"), "version_manifest_digest": digest(b"version"),
        "project_build_tool_identity_digest": digest(b"tools"), "project_locked_requirements_sha256": digest(b"deps"),
        "project_runtime_wheel_sha256": "sha256:" + wheel_sha256,
        "context_file_inventory": [
            {"path": "build-inputs/project-runtime-wheel/" + filename, "sha256": "sha256:" + wheel_sha256},
            {"path": "build-inputs/project-runtime-wheel-inventory.json", "sha256": digest(inventory)},
        ],
    }
    (tmp_path / "build-input-manifest.json").write_bytes(canonical({**body, "record_digest": digest(canonical(body))}))
    return read_candidate_wheel(context)
