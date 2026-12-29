"""校验第三方制品、模型文件与来源身份的通用格式。

本模块只验证摘要、版本、修订、OCI 与 wheel 的可判定语法和内部一致性；
具体版本号、文件名和摘要只存在于 candidate-lock.json。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any, Final

from scripts.docs.knowledge_base.candidate.entrypoint_layout import require_candidate_naming_profile
from scripts.docs.knowledge_base.schema.primitives import (
    KnowledgeContractError,
    iter_nodes,
    require_exact_version,
    require_http_url,
    require_mapping,
    require_nonempty_string,
    require_plain_sha256,
    require_prefixed_sha256,
    require_sequence,
    require_utf8_sorted_keys,
)

_GIT_REVISION = re.compile(r"[0-9a-f]{40}")
_WHEEL_SUFFIX = ".whl"
type _ObjectNodes = tuple[tuple[str, dict[str, Any]], ...]

_NON_OCI_ARTIFACT_FIELDS: Final[Mapping[str, frozenset[str]]] = {
    "host_package_set": frozenset({"kind", "source_repository", "source_revision", "version"}),
    "huggingface_model": frozenset({"kind", "repository", "revision"}),
    "ollama_registry_model": frozenset({"blobs", "kind", "manifest_digest", "model_tag"}),
    "python_wheel_set": frozenset({"files", "kind", "source_repository", "source_revision", "version"}),
    "python_worker_input": frozenset(
        {
            "base_image",
            "base_linux_amd64_digest",
            "kind",
            "package",
            "source_repository",
            "source_revision",
            "version",
            "wheel_filename",
            "wheel_resolution",
            "wheel_sha256",
        }
    ),
    "release_archive": frozenset({"filename", "kind", "sha256", "source_repository", "source_revision", "version"}),
}
_OCI_CORE_FIELDS: Final[frozenset[str]] = frozenset(
    {"kind", "linux_amd64_manifest_digest", "oci_index_digest", "reference", "version"}
)
_OCI_EXTRA_FIELDS_BY_ROLE: Final[Mapping[str, frozenset[str]]] = {
    "malware_scanner": frozenset({"source_repository", "source_revision"}),
    "control_database": frozenset({"source_repository", "source_revision"}),
    "retrieval_engine": frozenset(
        {
            "openapi_sha256",
            "source_repository",
            "source_revision",
        }
    ),
    "offhost_backup_client": frozenset(
        {"oci_build_context_revision", "release_source_revision", "source_repository"}
    ),
    "embedding_runtime": frozenset({"source_repository", "source_revision"}),
}
_WHEEL_RESOLUTION_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "constraints",
        "indices",
        "resolved_at",
        "resolver",
        "selection_policy_code",
        "target",
        "wheel_count",
        "wheels",
    }
)
_MODEL_FILE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "component_id",
        "model_file_id",
        "mount_path",
        "purpose_code",
        "repository",
        "repository_path",
        "revision",
        "sha256",
    }
)
_PSYCOPG_WHEEL_CATEGORIES: Final[tuple[str, ...]] = (
    "psycopg-",
    "psycopg_binary_manylinux",
    "psycopg_binary_musllinux",
    "psycopg_pool-",
)


def _validate_digest_fields(root: Mapping[str, Any]) -> _ObjectNodes:
    """校验全部摘要，并保留本次只读对象节点供后续格式规则复用，不保存批准摘要。"""

    profile = require_candidate_naming_profile(root.get("document_version"))
    task_result_prefix = f"#/fixed_policies/{profile.task_policy_key}/profiles/"
    objects: list[tuple[str, dict[str, Any]]] = []
    for pointer, node in iter_nodes(root):
        if not isinstance(node, dict):
            continue
        objects.append((pointer, node))
        if pointer.startswith(task_result_prefix) and pointer.endswith("/result_fields"):
            # 此处的值是结果字段类型，不是候选制品摘要。
            continue
        for key, value in node.items():
            if key == "sha256" or key.endswith("_sha256"):
                label = f"{pointer}/{key}"
                if isinstance(value, str) and value.startswith("sha256:"):
                    require_prefixed_sha256(value, label=label)
                else:
                    require_plain_sha256(value, label=label)
            elif key.endswith("_digest"):
                require_prefixed_sha256(value, label=f"{pointer}/{key}")
    return tuple(objects)


def _validate_versions_and_revisions(objects: _ObjectNodes) -> None:
    """拒绝版本范围与漂浮修订，并接受候选自有的精确字面量。"""

    for pointer, node in objects:
        if pointer.rsplit("/", 1)[-1] in {"variants", "subject_to_target_kinds"}:
            continue
        for key, value in node.items():
            if key == "version" or (
                key.endswith("_version") and key != "schema_version" and "." not in key
            ):
                label = f"{pointer}/{key}"
                if isinstance(value, bool) or not isinstance(value, str | int):
                    raise KnowledgeContractError(f"{label} 必须是精确字符串或正整数版本")
                if isinstance(value, int):
                    if value < 1:
                        raise KnowledgeContractError(f"{label} 整数版本必须为正")
                else:
                    require_exact_version(value, label=label)
            elif key in {"revision", "source_revision", "release_source_revision", "oci_build_context_revision"}:
                label = f"{pointer}/{key}"
                text = require_nonempty_string(value, label=label)
                if _GIT_REVISION.fullmatch(text) is None:
                    raise KnowledgeContractError(f"{label} 必须是完整 40 位小写 Git 修订")


def _validate_oci_artifact(artifact: Mapping[str, Any], *, label: str) -> None:
    """验证 OCI 入选制品同时钉扎引用、索引与 linux/amd64 清单。"""

    reference = require_nonempty_string(artifact.get("reference"), label=f"{label}/reference")
    if reference.casefold().endswith(":latest") or ":" not in reference.rsplit("/", 1)[-1]:
        raise KnowledgeContractError(f"{label}/reference 必须使用非 latest 的精确标签")
    require_exact_version(artifact.get("version"), label=f"{label}/version")
    require_prefixed_sha256(artifact.get("oci_index_digest"), label=f"{label}/oci_index_digest")
    require_prefixed_sha256(
        artifact.get("linux_amd64_manifest_digest"),
        label=f"{label}/linux_amd64_manifest_digest",
    )


def _require_exact_fields(value: Mapping[str, Any], expected: frozenset[str], *, label: str) -> None:
    """要求制品对象字段逐字完整覆盖，防止必需身份被静默删除。"""

    if set(value) != expected:
        raise KnowledgeContractError(f"{label} 字段固定集合不一致")


def _validate_wheel_entry(value: Mapping[str, Any], *, label: str) -> str:
    """校验 wheel 文件名、对象键和摘要，并返回稳定文件名。"""

    _require_exact_fields(value, frozenset({"filename", "sha256"}), label=label)
    filename = require_nonempty_string(value.get("filename"), label=f"{label}/filename")
    if not filename.endswith(_WHEEL_SUFFIX) or PurePosixPath(filename).name != filename:
        raise KnowledgeContractError(f"{label}/filename 必须是无目录 wheel 文件名")
    require_plain_sha256(value.get("sha256"), label=f"{label}/sha256")
    return filename


def _validate_docling_worker_input(artifact: Mapping[str, Any], *, label: str) -> None:
    """冻结 Docling 主 wheel、基础镜像和 102 项传递 wheel 清单。"""

    _require_exact_fields(artifact, _NON_OCI_ARTIFACT_FIELDS["python_worker_input"], label=label)
    require_nonempty_string(artifact.get("package"), label=f"{label}/package")
    require_exact_version(artifact.get("version"), label=f"{label}/version")
    require_http_url(artifact.get("source_repository"), label=f"{label}/source_repository")
    wheel_filename = require_nonempty_string(artifact.get("wheel_filename"), label=f"{label}/wheel_filename")
    if not wheel_filename.endswith(_WHEEL_SUFFIX) or PurePosixPath(wheel_filename).name != wheel_filename:
        raise KnowledgeContractError(f"{label}/wheel_filename 必须是无目录 wheel 文件名")
    wheel_sha256 = require_plain_sha256(artifact.get("wheel_sha256"), label=f"{label}/wheel_sha256")
    base_image = require_nonempty_string(artifact.get("base_image"), label=f"{label}/base_image")
    if base_image.casefold().endswith(":latest") or ":" not in base_image.rsplit("/", 1)[-1]:
        raise KnowledgeContractError(f"{label}/base_image 必须使用非 latest 精确标签")
    require_prefixed_sha256(artifact.get("base_linux_amd64_digest"), label=f"{label}/base_linux_amd64_digest")

    resolution = require_mapping(artifact.get("wheel_resolution"), label=f"{label}/wheel_resolution")
    _require_exact_fields(resolution, _WHEEL_RESOLUTION_FIELDS, label=f"{label}/wheel_resolution")
    for field in ("resolved_at", "resolver", "selection_policy_code", "target"):
        require_nonempty_string(resolution.get(field), label=f"{label}/wheel_resolution/{field}")
    for index, url in enumerate(require_sequence(resolution.get("indices"), label=f"{label}/wheel_resolution/indices")):
        require_http_url(url, label=f"{label}/wheel_resolution/indices/{index}")
    constraints = require_sequence(resolution.get("constraints"), label=f"{label}/wheel_resolution/constraints")
    if not constraints or any(not isinstance(item, str) or not item for item in constraints):
        raise KnowledgeContractError(f"{label}/wheel_resolution/constraints 必须是非空字符串固定集合")
    wheels = require_sequence(resolution.get("wheels"), label=f"{label}/wheel_resolution/wheels")
    wheel_count = resolution.get("wheel_count")
    if type(wheel_count) is not int or not 1 <= wheel_count <= 256 or len(wheels) != wheel_count:
        raise KnowledgeContractError(f"{label}/wheel_resolution wheel_count 必须精确等于有界 wheel 清单长度")
    filenames: list[str] = []
    main_matches = 0
    for index, raw_wheel in enumerate(wheels):
        wheel = require_mapping(raw_wheel, label=f"{label}/wheel_resolution/wheels/{index}")
        filename = _validate_wheel_entry(wheel, label=f"{label}/wheel_resolution/wheels/{index}")
        filenames.append(filename)
        if filename == wheel_filename and wheel.get("sha256") == wheel_sha256:
            main_matches += 1
    if len(filenames) != len(set(filenames)) or filenames != sorted(filenames, key=lambda item: item.encode("utf-8")):
        raise KnowledgeContractError(f"{label}/wheel_resolution/wheels 必须按文件名排序且无重复")
    if main_matches != 1:
        raise KnowledgeContractError(f"{label} 主 wheel 必须在传递 wheel 清单中恰出现一次且摘要一致")


def _psycopg_wheel_category(filename: str) -> str | None:
    """把 psycopg 四个批准 wheel 归入互斥的运行用途类别。"""

    if filename.startswith("psycopg_binary-") and "manylinux" in filename:
        return "psycopg_binary_manylinux"
    if filename.startswith("psycopg_binary-") and "musllinux" in filename:
        return "psycopg_binary_musllinux"
    if filename.startswith("psycopg_pool-"):
        return "psycopg_pool-"
    if filename.startswith("psycopg-"):
        return "psycopg-"
    return None


def _validate_python_wheel_set(artifact: Mapping[str, Any], *, label: str) -> None:
    """冻结 psycopg 纯 Python、pool 及 glibc/musl 二进制四 wheel 完整性。"""

    _require_exact_fields(artifact, _NON_OCI_ARTIFACT_FIELDS["python_wheel_set"], label=label)
    require_exact_version(artifact.get("version"), label=f"{label}/version")
    require_http_url(artifact.get("source_repository"), label=f"{label}/source_repository")
    files = require_mapping(artifact.get("files"), label=f"{label}/files")
    require_utf8_sorted_keys(files, label=f"{label}/files")
    if len(files) != 4:
        raise KnowledgeContractError(f"{label}/files 必须恰含四个 psycopg wheel")
    categories: list[str] = []
    for key, raw_file in files.items():
        entry = require_mapping(raw_file, label=f"{label}/files/{key}")
        filename = _validate_wheel_entry(entry, label=f"{label}/files/{key}")
        if filename != key:
            raise KnowledgeContractError(f"{label}/files/{key} 的 filename 必须与键逐字相等")
        category = _psycopg_wheel_category(filename)
        if category is None:
            raise KnowledgeContractError(f"{label}/files/{key} 不属于批准 psycopg wheel 类别")
        categories.append(category)
    if set(categories) != set(_PSYCOPG_WHEEL_CATEGORIES) or len(categories) != len(set(categories)):
        raise KnowledgeContractError(f"{label}/files 未完整覆盖 psycopg、pool、manylinux 与 musllinux")


def _validate_non_oci_artifact(artifact: Mapping[str, Any], *, label: str) -> None:
    """按 artifact.kind 校验非 OCI 制品的必需字段与成员完整性。"""

    kind = require_nonempty_string(artifact.get("kind"), label=f"{label}/kind")
    expected = _NON_OCI_ARTIFACT_FIELDS.get(kind)
    if expected is None:
        raise KnowledgeContractError(f"{label}/kind 不属于批准制品类型固定集合")
    if kind == "python_worker_input":
        _validate_docling_worker_input(artifact, label=label)
        return
    if kind == "python_wheel_set":
        _validate_python_wheel_set(artifact, label=label)
        return
    _require_exact_fields(artifact, expected, label=label)
    if kind in {"host_package_set", "release_archive"}:
        require_exact_version(artifact.get("version"), label=f"{label}/version")
        require_http_url(artifact.get("source_repository"), label=f"{label}/source_repository")
    if kind == "release_archive":
        filename = require_nonempty_string(artifact.get("filename"), label=f"{label}/filename")
        if PurePosixPath(filename).name != filename or not filename.endswith(".tar.zst"):
            raise KnowledgeContractError(f"{label}/filename 必须是无目录 tar.zst 制品")
        require_plain_sha256(artifact.get("sha256"), label=f"{label}/sha256")
    elif kind == "huggingface_model":
        require_nonempty_string(artifact.get("repository"), label=f"{label}/repository")
    elif kind == "ollama_registry_model":
        require_nonempty_string(artifact.get("model_tag"), label=f"{label}/model_tag")
        require_prefixed_sha256(artifact.get("manifest_digest"), label=f"{label}/manifest_digest")


def _validate_oci_protocol_artifact(
    artifact: Mapping[str, Any],
    *,
    champion_role_code: str,
    label: str,
) -> None:
    """按组件职责校验 OCI 核心字段及专属身份，不复制协议版本标识。"""

    extras = _OCI_EXTRA_FIELDS_BY_ROLE.get(champion_role_code)
    if extras is None:
        raise KnowledgeContractError(f"{label} 的 OCI 组件职责未登记字段集: {champion_role_code}")
    _require_exact_fields(artifact, _OCI_CORE_FIELDS | extras, label=label)
    _validate_oci_artifact(artifact, label=label)
    require_http_url(artifact.get("source_repository"), label=f"{label}/source_repository")
    if champion_role_code == "retrieval_engine":
        require_plain_sha256(artifact.get("openapi_sha256"), label=f"{label}/openapi_sha256")


def _validate_wheel_collections(objects: _ObjectNodes) -> None:
    """校验所有 wheel 条目键、文件名与摘要一致，拒绝 sdist 混入。"""

    for pointer, node in objects:
        if "filename" not in node or "sha256" not in node:
            continue
        filename = require_nonempty_string(node["filename"], label=f"{pointer}/filename")
        if "wheel" not in pointer.casefold() and not filename.endswith(_WHEEL_SUFFIX):
            continue
        if not filename.endswith(_WHEEL_SUFFIX) or PurePosixPath(filename).name != filename:
            raise KnowledgeContractError(f"{pointer}/filename 必须是无目录的 wheel 文件名")
        require_plain_sha256(node["sha256"], label=f"{pointer}/sha256")


def _validate_model_files(root: Mapping[str, Any]) -> None:
    """校验模型文件稳定路径与摘要，不固定模型文件数量或批准清单。"""

    model_files = require_mapping(root.get("model_files"), label="model_files")
    for model_id, raw_record in model_files.items():
        record = require_mapping(raw_record, label=f"model_files/{model_id}")
        _require_exact_fields(record, _MODEL_FILE_FIELDS, label=f"model_files/{model_id}")
        require_nonempty_string(record.get("component_id"), label=f"model_files/{model_id}/component_id")
        require_nonempty_string(record.get("repository"), label=f"model_files/{model_id}/repository")
        require_nonempty_string(record.get("purpose_code"), label=f"model_files/{model_id}/purpose_code")
        revision = require_nonempty_string(record.get("revision"), label=f"model_files/{model_id}/revision")
        if _GIT_REVISION.fullmatch(revision) is None:
            raise KnowledgeContractError(f"model_files/{model_id}/revision 必须是完整 Git 修订")
        for field in ("repository_path", "mount_path"):
            path = require_nonempty_string(record.get(field), label=f"model_files/{model_id}/{field}")
            parsed = PurePosixPath(path)
            if parsed.is_absolute() or any(part in {"", ".", ".."} for part in parsed.parts):
                raise KnowledgeContractError(f"model_files/{model_id}/{field} 必须是安全 POSIX 相对路径")
        require_plain_sha256(record.get("sha256"), label=f"model_files/{model_id}/sha256")


def validate_artifact_identities(root: Mapping[str, Any]) -> None:
    """执行制品、来源和模型文件的格式与精确身份校验。

    参数:
        root（Mapping[str, Any]）表示已经通过顶层结构读取的候选锁对象。
    """

    # 单次调用只遍历一次 JSON 树；规则按调用顺序执行，下次校验重新读取全部节点。
    objects = _validate_digest_fields(root)
    _validate_versions_and_revisions(objects)
    components = require_mapping(root.get("components"), label="components")
    champion_roles: set[str] = set()
    protocols: set[str] = set()
    artifact_identities: set[str] = set()
    for component_id, raw_component in components.items():
        component = require_mapping(raw_component, label=f"components/{component_id}")
        role = require_nonempty_string(
            component.get("champion_role_code"), label=f"components/{component_id}/champion_role_code"
        )
        protocol_id = require_nonempty_string(
            component.get("protocol_id"), label=f"components/{component_id}/protocol_id"
        )
        if role in champion_roles:
            raise KnowledgeContractError(f"components/{component_id} 复用了 champion_role_code: {role}")
        if protocol_id in protocols:
            raise KnowledgeContractError(f"components/{component_id} 复用了 protocol_id: {protocol_id}")
        champion_roles.add(role)
        protocols.add(protocol_id)
        if role == "offhost_backup_client" and "fixed_parameters" in component:
            raise KnowledgeContractError(
                f"components/{component_id} 不得复制容量、频率、保留期或恢复目标；这些业务策略只属于 recovery"
            )
        artifact = require_mapping(component.get("artifact"), label=f"components/{component_id}/artifact")
        artifact_identity = json.dumps(artifact, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if artifact_identity in artifact_identities:
            raise KnowledgeContractError(f"components/{component_id} 复用了另一 champion 的完整制品身份")
        artifact_identities.add(artifact_identity)
        label = f"components/{component_id}/artifact"
        if artifact.get("kind") == "oci_image":
            _validate_oci_protocol_artifact(artifact, champion_role_code=role, label=label)
        else:
            _validate_non_oci_artifact(artifact, label=label)
    _validate_wheel_collections(objects)
    _validate_model_files(root)
    sources = require_mapping(root.get("official_sources"), label="official_sources")
    for source_id, raw_source in sources.items():
        source = require_mapping(raw_source, label=f"official_sources/{source_id}")
        require_http_url(source.get("url"), label=f"official_sources/{source_id}/url")
