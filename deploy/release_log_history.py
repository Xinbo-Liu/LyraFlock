"""基于登记发布的安装回执定位日志段，保留容器回收或历史不可读的覆盖缺口。"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from agent_contracts.deployment.container import DEPLOYMENT_SERVICE_ROLES, DeploymentServiceRole
from deploy.control_plane.contracts import DeploymentControlError
from deploy.control_plane.state_store import DeploymentIndexSnapshot, load_registered_audit_run
from deploy.evidence_contracts import EvidenceRequest, evidence_utc_text, normalize_evidence_rfc3339_timestamp

if TYPE_CHECKING:
    from deploy.operator_control import OperatorContext


@dataclass(frozen=True, slots=True)
class ReleaseLogSource:
    """经部署索引与发布回执绑定的服务、原容器和镜像。"""

    release: str
    role: DeploymentServiceRole
    container: str
    image: str


type Publication = tuple[datetime, str, Mapping[str, Any]]


def _published_sources(context: OperatorContext, deadline: float) -> list[Publication]:
    snapshot = DeploymentIndexSnapshot.read(context.deployment_layout)
    entries: list[Publication] = []
    for plan_id, index in snapshot.deployments.items():
        if time.monotonic() >= deadline:
            raise TimeoutError("release_log_index_deadline")
        plan, layout, run = load_registered_audit_run(
            context.deployment_layout.plan_file(plan_id), index_snapshot=snapshot
        )
        release = index["release_id"]
        if layout.root != context.deployment_layout.root or plan["release"]["release_id"] != release:
            raise ValueError("release_log_registration_changed")
        if run.get("promoted_at") is not None:
            entries.append((normalize_evidence_rfc3339_timestamp(run["promoted_at"]), release, run))
    snapshot.require_unchanged()
    entries.sort(key=lambda item: item[0])
    return entries


class ReleaseLogReader:
    """单次证据查询共用发布索引；每个服务保留独立时间、条数预算及实际读取边界。"""

    def __init__(self, request: EvidenceRequest, read: Callable[..., Iterable[Mapping[str, object]]]) -> None:
        self.request = request
        self.read = read
        self.publications: list[Publication] | None = None
        self.coverage: dict[str, list[dict[str, object]]] = {role: [] for role in DEPLOYMENT_SERVICE_ROLES}

    def __call__(self, context: OperatorContext, *, roles: tuple[DeploymentServiceRole, ...],
                 **options: Any) -> Iterator[Mapping[str, object]]:
        role, = roles
        segments = self.coverage[role]
        deadline = options["absolute_deadline"]
        active = context.active_release.name if context.active_release else None
        if self.publications is None:
            try:
                self.publications = _published_sources(context, min(deadline, time.monotonic() + 0.4))
            except (DeploymentControlError, OSError, ValueError, KeyError, TypeError):
                self.publications = []
        if not self.publications or self.publications[-1][1] != active:
            segments.append({"state": "history_unknown"})
            yield from self.read(context, roles=roles, **options)
            return
        if self.request.since < self.publications[0][0]:
            segments.append({"state": "coverage_unknown", "since": self.request.since_text,
                             "until": evidence_utc_text(min(self.request.until, self.publications[0][0]))})
        remaining = int(options["tail"])
        end = self.request.until
        for start, release, run in reversed(self.publications):
            if start > self.request.until:
                continue
            if end < self.request.since:
                break
            since = max(start, self.request.since)
            row: dict[str, object] = {"release_id": release, "since": evidence_utc_text(since),
                                      "until": evidence_utc_text(end), "state": "unavailable"}
            segments.append(row)
            inventory = run.get(f"new_{role}")
            identifier = inventory.get("container_id") if isinstance(inventory, Mapping) else None
            image = inventory.get("image_id") if isinstance(inventory, Mapping) else None
            end = start - timedelta(microseconds=1)
            if not remaining or time.monotonic() >= deadline:
                row["state"] = "budget_exhausted"
                continue
            segment = None
            if (isinstance(identifier, str) and re.fullmatch(r"[0-9a-f]{64}", identifier)
                    and isinstance(image, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", image)):
                segment = ReleaseLogSource(release, role, identifier, image)
            if segment is None:
                row["state"] = "identity_unknown"
                if release != active:
                    continue
            else:
                row["segment_id"] = hashlib.sha256(segment.container.encode("ascii")).hexdigest()

            args = {**options, "since": row["since"], "until": row["until"], "tail": remaining}
            # 活动原容器不可读时可按当前绑定查询，两个入口共用计数和可见边界。
            sources = (segment, None) if segment is not None and release == active else (segment,)
            for source in sources:
                count = 0
                try:
                    for document in self.read(context, roles=roles, **args, registered_source=source):
                        stamp = document.get("docker_timestamp")
                        row.setdefault("earliest_visible", stamp)
                        row["latest_visible"] = stamp
                        count += 1
                        remaining -= 1
                        yield document
                except (DeploymentControlError, OSError, ValueError):
                    if time.monotonic() >= deadline:
                        row["state"] = "budget_exhausted"
                        break
                    if count or release != active:
                        row["state"] = "unavailable"
                        break
                    row["state"] = "published_container_unavailable"
                    continue
                if source is not None:
                    row["state"] = "tail_limit" if count == args["tail"] else "read"
                break
