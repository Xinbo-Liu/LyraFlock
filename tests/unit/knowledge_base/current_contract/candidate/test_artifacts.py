"""验证制品、wheel、模型文件和官方来源的通用身份格式。"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from scripts.docs.knowledge_base.candidate.artifacts import validate_artifact_identities
from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError


def test_real_artifacts_pass_without_python_digest_or_version_constants(candidate_document: dict[str, Any]) -> None:
    """真实制品由候选自身值通过格式算法，不与 Python 常量表比较。"""

    validate_artifact_identities(candidate_document)


def test_nested_artifact_fields_are_rechecked_after_prior_validation(candidate_document: dict[str, Any]) -> None:
    """同一对象追加嵌套字段后须重读；摘要、版本和 wheel 规则仍逐阶段报告正确指针。"""
    validate_artifact_identities(candidate_document)
    record = {"sha256": "invalid", "version": ">=1", "filename": "../invalid.whl"}
    candidate_document["fixed_policies"]["reuse_probe/fields~"] = {"entries": [record]}
    label = "#/fixed_policies/reuse_probe~1fields~0/entries/0/"
    with pytest.raises(KnowledgeContractError, match=label + "sha256"):
        validate_artifact_identities(candidate_document)
    record["sha256"] = "a" * 64
    with pytest.raises(KnowledgeContractError, match=label + "version"):
        validate_artifact_identities(candidate_document)
    record["version"] = "1.2.3"
    with pytest.raises(KnowledgeContractError, match=label + "filename"):
        validate_artifact_identities(candidate_document)
    record["filename"] = "example-1.2.3-py3-none-any.whl"
    validate_artifact_identities(candidate_document)


@pytest.mark.parametrize("failure_kind", ("digest", "latest", "range", "revision", "model_path", "url"))
def test_artifact_format_mutations_fail_at_their_own_boundary(
    failure_kind: str,
    candidate_document: dict[str, Any],
) -> None:
    """每次只改变一种格式，避免测试复制整份批准值。"""

    document = candidate_document
    components = document["components"]
    oci = next(component for component in components.values() if component["artifact"]["kind"] == "oci_image")
    if failure_kind == "digest":
        oci["artifact"]["oci_index_digest"] = ""
    elif failure_kind == "latest":
        oci["artifact"]["reference"] = oci["artifact"]["reference"].rsplit(":", 1)[0] + ":latest"
    elif failure_kind == "range":
        oci["artifact"]["version"] = ">=1"
    elif failure_kind == "revision":
        oci["artifact"]["source_revision"] = "short"
    elif failure_kind == "model_path":
        model = next(iter(document["model_files"].values()))
        model["mount_path"] = "../escape"
    else:
        next(iter(document["official_sources"].values()))["url"] = "http://example.invalid"

    with pytest.raises(KnowledgeContractError):
        validate_artifact_identities(document)


@pytest.mark.parametrize(
    "failure_kind",
    (
        "unknown_kind",
        "extra_artifact_field",
        "docling_resolution_field",
        "docling_wheel_count",
        "docling_wheel_sha",
        "docling_wheel_duplicate",
        "psycopg_wheel_count",
        "psycopg_wheel_identity",
        "model_field",
        "restic_business_policy_copy",
    ),
)
def test_artifact_kind_specific_identity_fields_reject_mutations(
    failure_kind: str,
    candidate_document: dict[str, Any],
) -> None:
    """不同制品类型的必需字段、wheel 成员和运行配置都不可被绕过。"""

    document = candidate_document
    components = document["components"]
    docling = components["docling-parser-2.146.0"]["artifact"]
    psycopg = components["psycopg-runtime-3.3.7"]["artifact"]
    tei = components["tei-embedding-runtime-1.9.4"]["artifact"]
    if failure_kind == "unknown_kind":
        docling["kind"] = "python_distribution"
    elif failure_kind == "extra_artifact_field":
        tei["implementation_choice"] = "later"
    elif failure_kind == "docling_resolution_field":
        docling["wheel_resolution"].pop("selection_policy_code")
    elif failure_kind == "docling_wheel_count":
        docling["wheel_resolution"]["wheel_count"] -= 1
    elif failure_kind == "docling_wheel_sha":
        docling["wheel_resolution"]["wheels"][0].pop("sha256")
    elif failure_kind == "docling_wheel_duplicate":
        docling["wheel_resolution"]["wheels"][1] = copy.deepcopy(docling["wheel_resolution"]["wheels"][0])
    elif failure_kind == "psycopg_wheel_count":
        psycopg["files"].pop(next(iter(psycopg["files"])))
    elif failure_kind == "psycopg_wheel_identity":
        key = next(iter(psycopg["files"]))
        psycopg["files"][key]["filename"] = "different.whl"
    elif failure_kind == "restic_business_policy_copy":
        components["restic-backup-0.19.1"]["fixed_parameters"] = {"retention_days": 30}
    else:
        next(iter(document["model_files"].values())).pop("purpose_code")

    with pytest.raises(KnowledgeContractError):
        validate_artifact_identities(document)
