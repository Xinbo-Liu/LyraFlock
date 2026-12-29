"""安装和宿主边界测试共用显式工作台登记，避免以目录猜测端点。"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.knowledge_network import KnowledgeNetworkPlanV3
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1

if TYPE_CHECKING:
    from deploy.knowledge_base.install_linux import KnowledgeInstallation

# 工作台夹具使用当前唯一 v3 安装格式。
WORKBENCH_RESOURCES = KnowledgeInstanceResourcesV1(
    instance_id="workbench",
    network_plan=KnowledgeNetworkPlanV3.from_preset("remote_integration"),
    data_network="knowledge_data", embedding_network="knowledge_embedding",
    application_network="knowledge_application",
    persistent_unit_prefix="lyraflock-workbench-kb-", managed_unit_prefix="lyraflock-kb-",
    target_unit="lyraflock-workbench-knowledge.target", journal_namespace="lyraflock-workbench",
    operator_group="lyraflock_kb_operator", operator_gid=10101,
    runtime_root=PurePosixPath("/opt/lyraflock-kb/instances/workbench") / ("a" * 40),
    schema_version=3,
)
WORKBENCH_ENDPOINTS = KnowledgeServiceEndpointsV1.from_instance(WORKBENCH_RESOURCES)


def knowledge_installation_input(
    isolated_root: Path, *, resources: KnowledgeInstanceResourcesV1 = WORKBENCH_RESOURCES,
    protected_instances_file: Path | None = None,
) -> KnowledgeInstallation:
    """为窄宿主边界测试提供完整输入对象；只构造声明，不读取镜像、账户或文件。"""
    from deploy.knowledge_base.install_linux import KnowledgeInstallation

    source = isolated_root.parent / "source"
    return KnowledgeInstallation(
        source_root=source, isolated_root=isolated_root,
        run_ref="01900000-0000-7000-8000-000000000001", source_commit=resources.runtime_root.name,
        image_references={}, project_build_manifest=source / "build-input-manifest.json",
        embedding_model_root=isolated_root.parent / "model",
        embedding_gpu_uuid="GPU-00000000-0000-0000-0000-000000000000",
        instance_resources=resources,
        protected_instances_file=protected_instances_file,
    )
