"""正式安装入口必须区分设备许可与访问外部服务的许可。"""

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from deploy.knowledge_base.embedding import CPU_COMPONENT, CPU_MANIFEST, bind_embedding, cpu_selection
from deploy.knowledge_base.install_linux import KnowledgeInstallationError, LinuxKnowledgeInstaller
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1
from scripts.common.repository_layout import REPOSITORY_ROOT
from tests.unit.deployment._instance_test_support import WORKBENCH_ENDPOINTS, knowledge_installation_input

pytestmark = pytest.mark.unit


def _candidate() -> dict[str, Any]:
    """以实际发布材料检验模型和运行程序的绑定。"""
    path = REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json"
    raw: dict[str, Any] = json.loads(path.read_bytes())
    return raw


def test_managed_cpu_uses_pinned_image_without_device(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """CPU 安装不接触设备和显存预算，容器根据实际后端容量启动。"""
    inputs = replace(knowledge_installation_input(tmp_path / "target"), source_root=REPOSITORY_ROOT,
                     embedding_gpu_uuid=None, image_references={CPU_COMPONENT: "test@" + CPU_MANIFEST})
    installer = LinuxKnowledgeInstaller(inputs)
    assert inputs.embedding_image == CPU_COMPONENT
    assert installer._gpu_budget() is None  # noqa: SLF001
    service: dict[str, Any] = {}

    def record(name: str, component: str, **options: Any) -> None:
        assert (name, component) == ("tei", CPU_COMPONENT)
        service.update(options)

    monkeypatch.setattr(installer, "service", record)
    installer.configure_tei_service(tmp_path / "model")
    profile = EmbeddingProfileV1.from_candidate(installer.embedding_candidate)
    assert "--device" not in service["options"]
    for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "RAYON_NUM_THREADS"):
        assert f"{key}=2" in service["options"]
    assert "--max-batch-requests=4" in service["arguments"]
    assert "--served-model-name=" + profile.vector_profile_digest in service["arguments"]
    assert "--dtype=float32" in service["arguments"]
    assert profile.vector_profile_digest != EmbeddingProfileV1.from_candidate(installer.candidate).vector_profile_digest


def test_external_service_is_not_started_by_installer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """同一向量声明可由独立服务提供，但不得静默更换用途、出口或设备。"""
    candidate = _candidate()
    endpoint = WORKBENCH_ENDPOINTS.tei_url
    active, _ = bind_embedding(candidate, gpu_uuid=None, external=None, endpoint=endpoint)
    profile = EmbeddingProfileV1.from_candidate(active)
    external = {"endpoint": endpoint, "instance": cpu_selection(candidate), "model_id": "/srv/embedding",
                "vector_profile_digest": profile.vector_profile_digest}
    inputs = replace(knowledge_installation_input(tmp_path / "target"), source_root=REPOSITORY_ROOT,
                     embedding_gpu_uuid=None, external_embedding=external)
    installer = LinuxKnowledgeInstaller(inputs)
    assert inputs.embedding_image is None
    monkeypatch.setattr(installer, "service", lambda *_a, **_k: pytest.fail("不得接管外部嵌入服务"))
    installer.configure_tei_service(tmp_path / "tokenizer")
    assert EmbeddingProfileV1.from_candidate(installer.embedding_candidate) == profile
    changes: list[dict[str, object]] = [
        {"endpoint": "http://unapproved/embed"}, {"vector_profile_digest": "sha256:" + "0" * 64},
        {"instance": {}}, {"model_id": ""}, {"model_id": "server\npath"},
    ]
    for change in changes:
        with pytest.raises(KnowledgeInstallationError):
            LinuxKnowledgeInstaller(replace(inputs, external_embedding={**external, **change}))
    with pytest.raises(KnowledgeInstallationError):
        LinuxKnowledgeInstaller(replace(inputs, embedding_gpu_uuid="GPU-" + "a" * 36))


def test_only_owned_units_are_controlled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """服务拓扑只由当前代次决定，外部服务不由本实例负责启停。"""
    from agent_contracts.deployment.runtime_layout import KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1
    from deploy.knowledge_base.install_linux import KnowledgeInstallation
    from deploy.workbench_host.native_installation import persistent_knowledge_units
    from tests.unit.lyraflock_server.installation_support import installation_for

    app = installation_for(tmp_path)
    root, run = app.knowledge_root, app.knowledge_run_ref
    assert root is not None and run is not None
    inputs = replace(knowledge_installation_input(root, resources=app.knowledge_resources), run_ref=run)
    monkeypatch.setattr(KnowledgeInstallation, "read_installed", lambda _path: inputs)
    assert persistent_knowledge_units(app) == tuple(item for _, item in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1)
    inputs = replace(inputs, embedding_gpu_uuid=None, external_embedding={"endpoint": WORKBENCH_ENDPOINTS.tei_url})
    assert persistent_knowledge_units(app) == tuple(
        item for key, item in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1 if key != "tei"
    )
    inputs = replace(inputs, isolated_root=tmp_path / "other")
    with pytest.raises(ValueError, match="endpoint_profile_mismatch"):
        persistent_knowledge_units(app)
