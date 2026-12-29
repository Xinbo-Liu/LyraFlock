"""宿主安装测试共用的候选 wheel 快照及其实际 launcher 制品。"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from scripts.common.repository_layout import REPOSITORY_ROOT

if TYPE_CHECKING:
    from deploy.knowledge_base.kbctl_launch_artifact import KbctlLaunchInstallArtifactV1
    from scripts.common.candidate_wheel import CandidateWheel


@pytest.fixture(scope="session")
def host_candidate_wheel(tmp_path_factory: pytest.TempPathFactory) -> CandidateWheel:
    """从实际包成员生成并核验一次完整 wheel，供两个宿主入口复用。"""
    from tests.unit.deployment.artifacts._candidate_wheel_test_support import candidate_context, project_wheel_bytes

    return candidate_context(tmp_path_factory.mktemp("host-candidate"), wheel_content=project_wheel_bytes())


@pytest.fixture(scope="session")
def real_kbctl_launcher_artifact(host_candidate_wheel: CandidateWheel) -> KbctlLaunchInstallArtifactV1:
    """通过发布入口生成 launcher，供归档、启动与探针身份检查复用。"""
    from deploy.knowledge_base.kbctl_launch_artifact import build_kbctl_launch_install_artifact_v1

    return build_kbctl_launch_install_artifact_v1(REPOSITORY_ROOT, candidate_wheel=host_candidate_wheel)
