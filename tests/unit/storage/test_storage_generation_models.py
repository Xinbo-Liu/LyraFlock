"""验证 PostgreSQL 代次协议的职责集合、来源摘要、数据库身份及发布恢复状态。"""

import hashlib
import json
from dataclasses import asdict
from pathlib import Path

import pytest
from pydantic import ValidationError

from agent_contracts.deployment.storage.generation import (
    STORAGE_GENERATION_STATE_FORMAT_VERSION,
    StorageGenerationStateValidationError,
    StoragePhase,
    canonical_storage_generation_json_bytes,
    parse_storage_generation_state_bytes,
)
from scripts.operations.storage_generation.models import (
    GenerationBinding,
    PreparationIntent,
    SchemaEvidence,
    StorageGenerationState,
)
from scripts.operations.storage_generation.persistence import StorageStateError, StorageStateRepository


def binding_document(kind: str = "production") -> dict[str, object]:
    domains = {"app_core", "app_ops", "wb_identity", "wb_upload", "wb_ocr"}
    evidence = SchemaEvidence(schema_version=1, schema_fingerprint="a" * 64, catalog_fingerprint="b" * 64)
    return {
        "generation_ref": "generation-pg-test", "instance_ref": "pg-candidate-test", "database_id": "database-test",
        "deployment_kind": kind, "source": "empty", "source_digest": None,
        "schemas": {domain: evidence.model_dump() for domain in sorted(domains)},
    }


def test_published_state_keeps_the_payload_used_for_its_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """调用方更新嵌套的 Schema 证据时，已取样的状态、摘要和写后回读仍一致。"""
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    repository = StorageStateRepository(control)
    binding = GenerationBinding.model_validate(binding_document())
    state = StorageGenerationState(revision=1, phase=StoragePhase.PREPARED, prepared=binding)
    original = binding.schemas["app_core"]

    dump = StorageGenerationState.model_dump

    def snapshot(current: StorageGenerationState, *, mode: str = "python") -> dict[str, object]:
        payload = dump(current, mode=mode)
        if current is state:
            binding.schemas["app_core"] = original.model_copy(update={"schema_version": original.schema_version + 1})
        return payload

    monkeypatch.setattr(StorageGenerationState, "model_dump", snapshot)
    published = repository.compare_and_swap(expected_revision=0, next_state=state)
    assert binding.schemas["app_core"] != original
    assert published.prepared is not None and published.prepared.schemas["app_core"] == original
    assert repository.read() == published


def state_bytes(payload: dict[str, object], *, version: int = STORAGE_GENERATION_STATE_FORMAT_VERSION) -> bytes:
    return canonical_storage_generation_json_bytes({
        "envelope_version": version, "payload": payload,
        "payload_sha256": hashlib.sha256(canonical_storage_generation_json_bytes(payload)).hexdigest(),
    })


@pytest.mark.parametrize("kind", ("production", "workbench"))
@pytest.mark.parametrize("phase", (
    StoragePhase.PREPARING, StoragePhase.PREPARED, StoragePhase.PUBLISHING, StoragePhase.ACTIVE,
))
def test_postgres_state_round_trip(kind: str, phase: StoragePhase) -> None:
    binding = GenerationBinding.model_validate(binding_document(kind))
    preparation = PreparationIntent(
        preparation_ref="a" * 64, generation_ref=binding.generation_ref, instance_ref=binding.instance_ref,
        database_id=binding.database_id, deployment_kind=binding.deployment_kind,
        inputs_digest="sha256:" + "c" * 64, created_at_us=1,
    ) if phase is StoragePhase.PREPARING else None
    state = StorageGenerationState(
        revision=1, phase=phase,
        preparation=preparation,
        prepared=binding if phase in {StoragePhase.PREPARED, StoragePhase.PUBLISHING} else None,
        active=binding if phase is StoragePhase.ACTIVE else None,
    )
    parsed = parse_storage_generation_state_bytes(state_bytes(state.model_dump(mode="json")))
    assert parsed.phase is phase
    if preparation is not None:
        assert parsed.preparation is not None
        assert asdict(parsed.preparation) == preparation.model_dump()
        return
    observed = parsed.active if phase is StoragePhase.ACTIVE else parsed.prepared
    assert observed is not None and observed.database_id == binding.database_id
    assert observed.schemas == {domain: entry.model_dump() for domain, entry in binding.schemas.items()}


@pytest.mark.parametrize("defect", (None, "prefixed_ddl", "prefixed_catalog", "bare_source"))
def test_digest_encoding_agrees_for_host_model_and_repository(tmp_path: Path, defect: str | None) -> None:
    """同一份规范字节在共享宿主解析器、管理模型和状态仓库中具有相同的接收边界。"""
    binding = binding_document()
    binding.update(source="restored", source_digest="sha256:" + "c" * 64)
    if defect == "bare_source":
        binding["source_digest"] = "c" * 64
    elif defect is not None:
        field = "schema_fingerprint" if defect == "prefixed_ddl" else "catalog_fingerprint"
        schemas = binding["schemas"]
        assert isinstance(schemas, dict)
        schemas["app_core"][field] = "sha256:" + "a" * 64
    payload = {"format_version": STORAGE_GENERATION_STATE_FORMAT_VERSION, "revision": 1, "phase": "prepared",
               "preparation": None, "prepared": binding, "active": None}
    raw = state_bytes(payload)
    control = tmp_path / "control"
    control.mkdir(mode=0o700)
    repository = StorageStateRepository(control)
    repository.state_path.write_bytes(raw)
    repository.state_path.chmod(0o600)
    if defect is None:
        observed = parse_storage_generation_state_bytes(raw).prepared
        assert observed is not None and observed.source_digest == "sha256:" + "c" * 64
        assert repository.read() == StorageGenerationState.model_validate_json(
            canonical_storage_generation_json_bytes(payload)
        )
    else:
        with pytest.raises(StorageGenerationStateValidationError, match="格式非法"):
            parse_storage_generation_state_bytes(raw)
        with pytest.raises(ValidationError):
            StorageGenerationState.model_validate_json(canonical_storage_generation_json_bytes(payload))
        with pytest.raises(StorageStateError, match="格式非法"):
            repository.read()


@pytest.mark.parametrize("defect", (
    "missing_domain", "extra_domain", "wrong_source", "missing_digest", "extra_digest", "unsafe_identity",
    "old_file_evidence", "wrong_schema_type", "wrong_fingerprint", "zero_revision", "two_bindings",
))
def test_binding_and_state_reject_ambiguous_identity(defect: str) -> None:
    binding = binding_document()
    schemas = binding["schemas"]
    assert isinstance(schemas, dict)
    if defect == "missing_domain":
        del schemas["wb_identity"]
    elif defect == "extra_domain":
        schemas["unknown"] = dict(schemas["app_core"])
    elif defect == "wrong_source":
        binding["source"] = "unsupported_runtime"
    elif defect == "missing_digest":
        binding["source"] = "restored"
    elif defect == "extra_digest":
        binding["source_digest"] = "c" * 64
    elif defect == "unsafe_identity":
        binding["instance_ref"] = "../active"
    elif defect == "old_file_evidence":
        schemas["app_core"]["sha256"] = "d" * 64
    elif defect == "wrong_schema_type":
        schemas["app_core"]["schema_version"] = True
    elif defect == "wrong_fingerprint":
        schemas["app_core"]["catalog_fingerprint"] = "not-a-fingerprint"
    payload: dict[str, object] = {"format_version": STORAGE_GENERATION_STATE_FORMAT_VERSION,
               "revision": 0 if defect == "zero_revision" else 1,
               "phase": "prepared", "preparation": None, "prepared": binding,
               "active": binding if defect == "two_bindings" else None}
    with pytest.raises((ValueError, ValidationError)):
        parse_storage_generation_state_bytes(state_bytes(payload))


@pytest.mark.parametrize("defect", ("old-version", "digest", "duplicate", "noncanonical", "oversized"))
def test_state_envelope_rejects_corrupt_or_legacy_input(defect: str) -> None:
    raw = state_bytes(StorageGenerationState.initial().model_dump(mode="json"),
        version=STORAGE_GENERATION_STATE_FORMAT_VERSION - (defect == "old-version"))
    if defect == "digest":
        value = json.loads(raw)
        value["payload_sha256"] = "0" * 64
        raw = canonical_storage_generation_json_bytes(value)
    elif defect == "duplicate":
        marker = f'"envelope_version":{STORAGE_GENERATION_STATE_FORMAT_VERSION}'.encode()
        raw = raw.replace(marker, marker + b"," + marker)
    elif defect == "noncanonical":
        raw += b"\n"
    elif defect == "oversized":
        raw = b"x" * (1024 * 1024 + 1)
    with pytest.raises(StorageGenerationStateValidationError):
        parse_storage_generation_state_bytes(raw)
