"""验证 Linux cgroup 记录只绑定到一个精确的 Docker 容器身份。"""

from __future__ import annotations

import pytest

from runtime_control.container_identity import broker_peer_container_id_v1, validate_broker_peer_cgroup_v1

_CONTAINER_ID = "c" * 64


@pytest.mark.parametrize(
    "cgroup_text",
    (
        f"0::/system.slice/docker-{_CONTAINER_ID}.scope\n",
        f"7:cpu,cpuacct:/docker/{_CONTAINER_ID}\n6:memory:/docker/{_CONTAINER_ID}\n",
        f"1:name=systemd:/docker/{_CONTAINER_ID}\n",
    ),
)
def test_peer_cgroup_accepts_only_supported_full_container_paths(cgroup_text: str) -> None:
    """cgroup v1/v2 接受完整容器 ID 的内核标准路径。"""

    validate_broker_peer_cgroup_v1(cgroup_text, container_id=_CONTAINER_ID)
    assert broker_peer_container_id_v1(cgroup_text) == _CONTAINER_ID


@pytest.mark.parametrize(
    "cgroup_text",
    (
        f"0::/system.slice/docker-{_CONTAINER_ID[:12]}.scope\n",
        f"0::/nested/system.slice/docker-{_CONTAINER_ID}.scope\n",
        f"0::/docker/{_CONTAINER_ID}/child\n",
        f"0::/docker/{_CONTAINER_ID}\n0::/docker/{_CONTAINER_ID}\n",
        f"0::/docker/{_CONTAINER_ID}\n\n",
        f"7:cpu,CPU:/docker/{_CONTAINER_ID}\n",
        f"7:cpu:/docker/{_CONTAINER_ID}\n6:memory:/docker/{'d' * 64}\n",
        f"1:name=:/docker/{_CONTAINER_ID}\n",
    ),
)
def test_peer_cgroup_rejects_substring_duplicate_and_noncanonical_paths(cgroup_text: str) -> None:
    """短 ID、嵌套前后缀、重复条目和非规范 controller 均不能证明 peer。"""

    with pytest.raises(ValueError, match="broker peer cgroup"):
        validate_broker_peer_cgroup_v1(cgroup_text, container_id=_CONTAINER_ID)
