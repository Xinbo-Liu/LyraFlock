"""工作台端口隔离和构建入口的约束。"""

from pathlib import Path

import pytest

from agent_contracts.deployment.runtime_layout import WORKBENCH_OCI_PORT_ROOT
from deploy.workbench_oci import _mount_port


@pytest.mark.parametrize("role", ("imports", "materials", "diagnostics", "operations"))
def test_only_socket_owner_can_write_to_port_directory(tmp_path: Path, role: str) -> None:
    """网页容器仅有一份只读挂载，同一端口不能追加可写绑定。"""

    root = tmp_path.resolve()
    volumes: list[dict[str, object]] = []
    writer = _mount_port(volumes, root, role)
    assert writer["target"] == str(WORKBENCH_OCI_PORT_ROOT / role)
    assert writer["read_only"] is False
    assert volumes == [{**writer, "read_only": True}]
    assert _mount_port(volumes, root, role) == writer
    assert len(volumes) == 1
    with pytest.raises(ValueError, match="workbench_port_mount_conflict"):
        _mount_port([writer], root, role)
    with pytest.raises(ValueError, match="workbench_port_mount_conflict"):
        _mount_port(volumes, root.parent, role)
