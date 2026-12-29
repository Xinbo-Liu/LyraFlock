"""共享隔离部署路径 fixture 及其清理生命周期。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from host_filesystem.trusted_posix_path import (
    ApprovedIsolatedRootV1,
    TrustedRootDirectoryV1,
    _DirectoryBindingV1,
)
from knowledge_base.adapters.execution import deployment_paths as paths_module
from knowledge_base.adapters.execution.deployment_paths import (
    DeploymentPathsV1,
)
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES

_RUN_REF = "0193d344-9a10-7000-8000-000000000001"

@pytest.fixture
def isolated_paths(monkeypatch: pytest.MonkeyPatch) -> DeploymentPathsV1:
    """只替换内核目录复核端口，以跨平台检查路径和摘要逻辑；真实父链由相邻测试覆盖。"""

    root_binding = _DirectoryBindingV1(None, "approved", 1, os.stat_result((0, 2, 1, 1, 0, 0, 0, 0, 0, 0)))
    directory = TrustedRootDirectoryV1(1, (root_binding,))
    run_directory = TrustedRootDirectoryV1(
        2,
        (
            root_binding,
            _DirectoryBindingV1(1, "runs", 3, os.stat_result((0, 3, 1, 1, 0, 0, 0, 0, 0, 0))),
            _DirectoryBindingV1(3, _RUN_REF, 2, os.stat_result((0, 4, 1, 1, 0, 0, 0, 0, 0, 0))),
        ),
    )
    monkeypatch.setattr(paths_module, "verify_approved_isolated_root_v1", lambda _root: None)
    monkeypatch.setattr(paths_module, "verify_trusted_root_directory_v1", lambda _root: None)
    return DeploymentPathsV1(
        approved_root=ApprovedIsolatedRootV1(Path("/tmp/approved"), directory),
        run_ref=_RUN_REF,
        run_directory=run_directory,
        instance_resources=WORKBENCH_RESOURCES,
    )
