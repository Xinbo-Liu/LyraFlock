"""部署测试使用的临时节点身份。"""

from pathlib import Path

import pytest


@pytest.fixture
def node_machine_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """用测试节点的机器身份匹配冻结分片，避免读取执行机的身份文件。"""
    from agent_contracts.deployment import node_identity

    identity = "a" * 32
    machine_file = tmp_path / "machine-id"
    machine_file.write_text(identity, encoding="ascii")
    monkeypatch.setattr(node_identity, "LINUX_MACHINE_ID", machine_file)
    monkeypatch.setattr(node_identity, "SSH_HOST_PUBLIC_KEY", tmp_path / "host-key.pub")
    return identity
