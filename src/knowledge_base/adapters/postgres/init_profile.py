"""从固定内部端点 profile 生成 PostgreSQL HBA 与初始化身份制品。

本模块只解释 PostgreSQL 初始化协议；网络地址真源仍由 KnowledgeServiceEndpointsV1 提供，不维护第二份
IP、角色或端点映射。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Final

from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
    endpoint_profile_identity_sha256_v1,
)

__all__ = [
    "PostgresInitProfileBundleV1",
    "build_postgres_init_profile_bundle_v1",
    "postgres_hba_policy_bytes_v1",
]

_CANDIDATE_BASELINE: Final = re.compile(
    r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*):sha256:[0-9a-f]{64}"
)


@dataclass(frozen=True, slots=True)
class PostgresInitProfileBundleV1:
    """PostgreSQL 镜像构建阶段写入的 HBA 正文与身份文件。"""

    profile: KnowledgeServiceEndpointProfileV1
    candidate_baseline: str
    endpoint_profile_sha256: str
    hba_sha256: str
    hba_bytes: bytes
    identity_bytes: bytes

    def __post_init__(self) -> None:
        """校验 profile、候选基线、摘要与最终只读制品字节。"""

        if not isinstance(self.profile, KnowledgeServiceEndpointProfileV1):
            raise TypeError("postgres init profile invalid")
        if (
            not isinstance(self.candidate_baseline, str)
            or _CANDIDATE_BASELINE.fullmatch(self.candidate_baseline) is None
        ):
            raise ValueError("postgres init candidate baseline invalid")
        for field_name, value in (
            ("endpoint profile", self.endpoint_profile_sha256),
            ("HBA", self.hba_sha256),
        ):
            if not isinstance(value, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None:
                raise ValueError(f"postgres init {field_name} SHA-256 invalid")
        if not isinstance(self.hba_bytes, bytes) or not self.hba_bytes:
            raise ValueError("postgres init HBA bytes invalid")
        if not isinstance(self.identity_bytes, bytes) or not self.identity_bytes:
            raise ValueError("postgres init identity bytes invalid")


def build_postgres_init_profile_bundle_v1(
    endpoints: KnowledgeServiceEndpointsV1,
    *,
    candidate_baseline: str,
) -> PostgresInitProfileBundleV1:
    """从同一端点对象生成 HBA 正文和可由初始化脚本核对的身份文件。"""

    if not isinstance(endpoints, KnowledgeServiceEndpointsV1):
        raise TypeError("knowledge service endpoints invalid")
    if not isinstance(candidate_baseline, str) or _CANDIDATE_BASELINE.fullmatch(candidate_baseline) is None:
        raise ValueError("postgres init candidate baseline invalid")
    hba_bytes = postgres_hba_policy_bytes_v1(endpoints)
    endpoint_digest = endpoint_profile_identity_sha256_v1(endpoints)
    hba_digest = f"sha256:{sha256(hba_bytes).hexdigest()}"
    identity_bytes = (
        "format=lyraflock-kb-postgres-init-profile-v1\n"
        f"profile={endpoints.profile.value}\n"
        f"candidate_baseline={candidate_baseline}\n"
        f"endpoint_profile_sha256={endpoint_digest}\n"
        f"pg_hba_sha256={hba_digest}\n"
    ).encode("ascii")
    return PostgresInitProfileBundleV1(
        profile=endpoints.profile,
        candidate_baseline=candidate_baseline,
        endpoint_profile_sha256=endpoint_digest,
        hba_sha256=hba_digest,
        hba_bytes=hba_bytes,
        identity_bytes=identity_bytes,
    )


def postgres_hba_policy_bytes_v1(endpoints: KnowledgeServiceEndpointsV1) -> bytes:
    """从闭集端点类型生成一套且仅一套 PostgreSQL HBA 正文。"""

    if not isinstance(endpoints, KnowledgeServiceEndpointsV1):
        raise TypeError("knowledge service endpoints invalid")
    lines = [
        "# PostgreSQL exact database, role and source policy; installed by kb-postgres-init-once.",
        "local postgres,knowledge_base postgres peer",
        "local all all reject",
        *(
            f"host {database} {role} {source} scram-sha-256"
            for database, role, source in endpoints.postgres_hba_source_bindings
        ),
        "host knowledge_base all 0.0.0.0/0 reject",
        "host knowledge_base all ::0/0 reject",
        "host replication all 0.0.0.0/0 reject",
        "host replication all ::0/0 reject",
        "host all all 0.0.0.0/0 reject",
        "host all all ::0/0 reject",
    ]
    return ("\n".join(lines) + "\n").encode("ascii")
