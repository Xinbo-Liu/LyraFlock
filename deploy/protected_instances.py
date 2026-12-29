"""稳定读取 root 管理的同机保护清单，核对调用方资源并返回供部署计划冻结的原文摘要。"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path

from agent_contracts.deployment.protected_instances import parse_protected_instances, require_resources_unprotected
from agent_contracts.foundation.strict_json import loads_strict_json
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1


def check_protected_instances(
    path: Path, *, roots: Iterable[str] = (), command_names: Iterable[str] = (), ports: Iterable[int] = (),
    networks: Iterable[str] = (), expected_digest: str | None = None,
) -> str:
    """沿可信 POSIX 父链读取 root:root 0644 清单，拒绝摘要漂移及资源冲突。

    参数:
        path（Path）表示 Profile 或安装输入显式登记的保护文件。
        roots（Iterable[str]）表示本次拟拥有的可写根。
        command_names（Iterable[str]）表示本次拟发布的宿主命令。
        ports（Iterable[int]）表示本次拟占用的宿主端口。
        networks（Iterable[str]）表示本次拟占用的网络。
        expected_digest（str | None）表示原计划冻结的摘要；首次规划时省略。

    返回:
        str: 已校验完整原文的 SHA-256 十六进制摘要。
    """

    raw = read_trusted_root_regular_v1(path, mode=0o644, maximum_bytes=65536)
    digest = hashlib.sha256(raw).hexdigest()
    if expected_digest is not None and digest != expected_digest:
        raise ValueError("protected_instances_digest_changed")
    protected = parse_protected_instances(loads_strict_json(raw.decode("utf-8")))
    require_resources_unprotected(protected, roots=roots, command_names=command_names, ports=ports, networks=networks)
    return digest
