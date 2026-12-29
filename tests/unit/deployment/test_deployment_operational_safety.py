"""验证发布事务复用运维脱敏真源。"""

from __future__ import annotations

import deploy.control_plane.local_io as control


def test_external_failure_summary_uses_shared_operational_redaction() -> None:
    """事务失败证据只替换凭据，并保留网络、路径与对象上下文。"""

    token = "aiat_" + "A" * 43
    object_id = "b" * 64
    lines, truncated = control._external_failure_summary(
        f"access_token={token} [2001:db8::1]:443 backend:8000 C:\\private\\key /root/key {object_id}"
    )

    assert truncated is False
    serialized = "\n".join(lines)
    assert "<已脱敏>" in serialized
    assert token not in serialized
    for preserved in ("2001:db8::1", "backend:8000", "C:\\private", "/root", object_id):
        assert preserved in serialized
