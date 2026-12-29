"""在工作台宿主只读统计上传到预览、发布确认到活动版本核验的耗时。"""

import argparse
import asyncio
import json
import math
import subprocess
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import median

from agent_contracts.deployment.runtime_layout import KNOWLEDGE_MANAGED_UNIT_PREFIX_V1
from agent_contracts.observability.phases import is_runtime_phase_record_v1
from app.composition.workbench.installation import knowledge_host, load_bound_installation
from app.infrastructure.postgres import PostgresDatabase
from business_workbench.accounts import AccountError
from business_workbench.operation_access import WorkbenchOperationAccess
from host_filesystem.file_identity import read_exact_regular_file_v1
from host_filesystem.path_safety import has_redirect_path_component
from knowledge_base.adapters.execution.deployment_paths import bind_isolated_deployment_paths_v1
from knowledge_base.adapters.postgres.control import PostgresControlOperationRepository
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.adapters.postgres.processing import PostgresProcessingReaderV1
from knowledge_base.adapters.postgres.publication import PostgresPublicationRepositoryV1
from knowledge_base.domain.governance.control import (
    AdministrativeProcessingKindV1,
    OperationCommandTypeV1,
    OperationStateV1,
    OperationStatusV1,
)
from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.publication import PublicationViewV1
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1
from knowledge_base.ports.errors import KnowledgeReadError, KnowledgeReadFailureV1
from lyraflock_server.native.application_database import open_account_reader, open_application_database


def seconds(start: str | datetime, end: str | datetime) -> float:
    """返回两个时间戳之间的有符号秒数；汇总时将负区间单独计数。"""
    left = datetime.fromisoformat(start) if isinstance(start, str) else start
    right = datetime.fromisoformat(end) if isinstance(end, str) else end
    return (right - left).total_seconds()


def summary(values: list[float]) -> dict[str, float | int]:
    """按业务操作计样本，P95 采用最近秩。"""
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "p50_s": round(median(ordered), 3),
        "p95_s": round(ordered[math.ceil(len(ordered) * 0.95) - 1], 3),
        "total_s": round(sum(ordered), 3),
    }


_UPLOAD_PHASES = ("upload_receive", "upload_prepare", "upload_to_import_end")
_HOST_PHASES = ("control_queue", "binding_verification", "resource_preparation")


def journal_phases(
    namespace: str, units: tuple[str, ...], since: datetime, phases: tuple[str, ...],
) -> tuple[dict[str, dict[str, float]], str]:
    """按实例单元读取实际完成的阶段。宿主可为同一操作多次派发，入队和处理总时长不重复相加。"""
    result: dict[str, dict[str, float]] = defaultdict(dict)
    try:
        response = subprocess.run(
            [
                "/usr/bin/journalctl",
                "--no-pager",
                "--quiet",
                "--output=cat",
                f"--namespace={namespace}",
                *(f"--unit={unit}" for unit in units),
                f"--since=@{int(since.timestamp())}",
                "--lines=20001",
                '--grep="phase":"(' + "|".join(phases) + ')"',
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}, "不可读"
    if response.returncode not in {0, 1} or response.stderr.strip():
        return {}, "不可读"
    lines = response.stdout.splitlines()
    for line in lines[-20000:]:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not is_runtime_phase_record_v1(record) or record["state"] != "completed":
            continue
        ref, phase, ms = record.get("operation_ref"), record.get("phase"), record.get("duration_ms")
        if not isinstance(ref, str) or phase not in phases or type(ms) is not int:
            continue
        if phase in _HOST_PHASES:
            result[ref][phase] = result[ref].get(phase, 0.0) + ms / 1000
        else:
            result[ref][phase] = ms / 1000
    return result, "已截断" if len(lines) > 20000 else "可读"


async def stages(
    reader: PostgresProcessingReaderV1, ref: str, authority: ManagementAccessContextV1, kind: str
) -> tuple[dict[str, float], str | None, str | None]:
    """跨页累加有真实起止时间的阶段；排除与主流程重叠的 outbox 子任务。"""
    elapsed: dict[str, float] = defaultdict(float)
    first: str | None = None
    readable_at: str | None = None
    after = None
    while True:
        page = await reader.stages(ref, authority=authority, after_ref=after)
        for item in page.items:
            if item.kind == "import" and item.stage == "preview_readability":
                if item.state == "succeeded":
                    readable_at = item.completed_at
                continue
            if item.kind == kind and item.started_at is not None and item.completed_at is not None:
                duration = seconds(item.started_at, item.completed_at)
                if duration >= 0:
                    elapsed[item.stage] += duration
                    if first is None or seconds(item.started_at, first) > 0:
                        first = item.started_at
        after = page.next_after_ref
        if after is None:
            return dict(elapsed), first, readable_at


async def retained_upload_start(
    inbox: Path,
    control: PostgresControlOperationRepository,
    status: OperationStatusV1,
    authority: ManagementAccessContextV1,
) -> datetime | None:
    """暂存过期时仅核对当前授权目录最近一页的封存清单，读取服务器原始登记时间。"""
    if status.space_ref is None:
        return None
    page = await control.read_management_page(
        ManagementQueryV1(
            ManagementViewV1.IMPORTS,
            authority.actor.organization_context_ref,
            status.space_ref,
            authority=authority,
        )
    )
    if page.view != "imports":
        raise ValueError("import_timing_catalog_invalid")
    digest = status.status_detail.to_json_object().get("import_manifest_digest")
    for item in page.items:
        if item.operation_ref != status.operation_ref or item.manifest_digest != digest:
            continue
        path = inbox / item.import_package_ref / "manifest.json"
        if has_redirect_path_component(path):
            return None
        try:
            raw = read_exact_regular_file_v1(
                path, owner_uid=0, owner_gid=path.parent.stat().st_gid, mode=0o440, maximum_bytes=16 * 1024 * 1024
            )
        except FileNotFoundError:
            return None
        packet = ImmutableImportPackageV1.from_canonical_bytes(raw)
        if (
            packet.manifest_digest,
            packet.package_ref,
            packet.space_ref,
            packet.producer_identity_source,
            packet.producer_ref,
        ) == (digest, item.import_package_ref, status.space_ref, "workbench", authority.actor.user_account_ref):
            return datetime.fromisoformat(packet.produced_at)
    return None


async def import_durations(
    status: OperationStatusV1,
    authority: ManagementAccessContextV1,
    account_ref: str,
    bound_at: int,
    control: PostgresControlOperationRepository,
    processing: PostgresProcessingReaderV1,
    uploads: PostgresDatabase,
    phases: dict[str, dict[str, float]],
    inbox: Path,
) -> dict[str, float]:
    """以本次成功操作计算阶段耗时，沿重试链找到原上传起点以覆盖人工等待。"""
    if status.completed_at is None:
        return {}
    ref = status.operation_ref
    metrics: dict[str, float] = {}
    parts, first, readable_at = await stages(processing, ref, authority, "import")
    metrics.update({"导入/" + name: value for name, value in parts.items()})
    if first:
        metrics["导入/知识受理到领取"] = seconds(status.accepted_at, first)
    metrics["导入/知识受理到导入完成"] = seconds(status.accepted_at, status.completed_at)
    bound = datetime.fromtimestamp(bound_at / 1_000_000, UTC)
    metrics["导入/交接登记到知识受理（含排队）"] = seconds(bound, status.accepted_at)
    original_status = status
    seen = {ref}
    previous = status.status_detail.to_json_object().get("retry_previous_operation_ref")
    while isinstance(previous, str):
        if previous in seen:
            raise ValueError("import_timing_retry_cycle")
        seen.add(previous)
        prior = await control.read_operation_status(previous, authority=authority)
        original_status = prior
        previous = prior.status_detail.to_json_object().get("retry_previous_operation_ref")
    original = original_status.operation_ref
    async with uploads.transaction(read_only=True) as tx:
        upload = await tx.fetch_one(
            "SELECT created_at FROM upload WHERE operation_ref=%s AND account_ref=%s",
            (original, account_ref),
        )
    original_phases = phases.get(original, {})
    for key, name in (("upload_receive", "接收正文"), ("upload_prepare", "准备导入包")):
        if key in original_phases:
            metrics["导入/" + name] = original_phases[key]
    start = None
    if upload is not None:
        start = datetime.fromtimestamp(upload["created_at"] / 1_000_000, UTC)
    elif original_status.completed_at and "upload_to_import_end" in original_phases:
        start = original_status.completed_at - timedelta(seconds=original_phases["upload_to_import_end"])
    else:
        start = await retained_upload_start(inbox, control, status, authority)
    if start is not None:
        completed = seconds(start, status.completed_at)
        metrics["导入/上传到导入完成"] = completed
        if readable_at:
            metrics["导入/上传到可预览"] = seconds(start, readable_at)
        metrics["导入/上传到本次知识受理"] = seconds(start, status.accepted_at)
    if readable_at:
        metrics["导入/导入完成到首次可读观测"] = seconds(status.completed_at, readable_at)
        metrics["导入/知识受理到可预览"] = seconds(status.accepted_at, readable_at)
    return metrics


async def publication_durations(
    publication: PublicationViewV1,
    processing: PostgresProcessingReaderV1,
    authority: ManagementAccessContextV1,
    host_phases: dict[str, dict[str, float]],
) -> dict[str, float]:
    """以父发布通过活动清单核验为终点，子阶段与其父构建分别统计。"""
    if publication.phase != "published" or publication.completed_at is None:
        return {}
    metrics: dict[str, float] = {}
    total = seconds(publication.accepted_at, publication.completed_at)
    metrics["发布/确认到活动版本核验"] = total
    child_time = 0.0
    for step in publication.steps:
        if step.accepted_at and step.completed_at:
            elapsed = seconds(step.accepted_at, step.completed_at)
            name = "发布/" + step.kind
            metrics[name] = metrics.get(name, 0.0) + elapsed
            child_time += elapsed
            if step.kind == "build":
                for stage, duration in host_phases.get(step.operation_ref, {}).items():
                    name = "发布/build/宿主/" + stage
                    metrics[name] = metrics.get(name, 0.0) + duration
                parts, _, _ = await stages(processing, step.operation_ref, authority, "build")
                for stage, duration in parts.items():
                    name = "发布/build/" + stage
                    metrics[name] = metrics.get(name, 0.0) + duration
    metrics["发布/步骤间等待及最终核验"] = total - child_time
    return metrics


async def report(installation_file: Path, *, days: int, limit: int) -> dict[str, object]:
    """只经当前实例的只读账户、上传账本及授权知识端口取数，不输出文件名或用户引用。"""
    installation = load_bound_installation(installation_file)
    since = datetime.now(UTC) - timedelta(days=days)
    counts: Counter[str] = Counter()
    samples: dict[str, list[float]] = defaultdict(list)
    application = installation.application_instance_resources
    phases, log_state = journal_phases(application.journal_namespace, (application.service("backend")[0],), since,
                                      _UPLOAD_PHASES)
    knowledge = installation.knowledge_resources
    units = tuple(knowledge.unit(f"{KNOWLEDGE_MANAGED_UNIT_PREFIX_V1}{kind.template_unit_code}*.service")
                  for kind in AdministrativeProcessingKindV1)
    host_phases, host_log_state = journal_phases(knowledge.journal_namespace, units, since, _HOST_PHASES)
    with bind_isolated_deployment_paths_v1(**knowledge_host(installation)) as paths:
        binding = PostgresHostControlBindingV1(paths)
        control = PostgresControlOperationRepository(host_control=binding)
        processing = PostgresProcessingReaderV1(host_control=binding)
        publications = PostgresPublicationRepositoryV1(host_control=binding)
        async with (
            open_account_reader(installation) as accounts,
            open_application_database(
                installation,
                "wb_upload",
                read_only=True,
            ) as uploads,
        ):
            async with accounts.database.transaction(read_only=True) as tx:
                origins = await tx.fetch_all(
                    "SELECT operation_ref,request_digest,bound_at FROM operation_origin WHERE bound_at >= %s "
                    "ORDER BY bound_at DESC,operation_ref,request_digest LIMIT %s",
                    (int(since.timestamp() * 1_000_000), limit + 1),
                )
            for row in origins[:limit]:
                ref, digest = row["operation_ref"], bytes(row["request_digest"])
                try:
                    if await control.read_operation_request_digest(ref) != digest:
                        counts["未采用的提交"] += 1
                        continue
                    actor = await accounts.read_operation_actor(operation_ref=ref, request_digest=digest)
                    authority = await WorkbenchOperationAccess(
                        accounts, operation_ref=ref, actor=actor
                    ).current_management_access_context()
                    status = await control.read_operation_status(ref, authority=authority)
                except AccountError as error:
                    if error.status not in {403, 404}:
                        raise
                    counts["当前无法核权"] += 1
                    continue
                except KnowledgeReadError as error:
                    if error.reason is not KnowledgeReadFailureV1.NOT_FOUND:
                        raise
                    counts["未找到可读操作"] += 1
                    continue
                metrics: dict[str, float] = {}
                if status.command_type is OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT:
                    counts["导入/" + status.state.value] += 1
                    if status.state is not OperationStateV1.SUCCEEDED:
                        continue
                    metrics = await import_durations(
                        status,
                        authority,
                        actor.account_ref,
                        row["bound_at"],
                        control,
                        processing,
                        uploads,
                        phases,
                        installation.knowledge_inbox_root,
                    )
                    if "导入/上传到导入完成" not in metrics:
                        counts["缺少可核对的上传起点"] += 1
                    if "导入/导入完成到首次可读观测" not in metrics:
                        counts["缺少首次可读观测"] += 1
                    metrics.update({"导入/宿主/" + key: value for key, value in host_phases.get(ref, {}).items()})
                elif status.command_type is OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD:
                    counts["构建操作/" + status.state.value] += 1
                    if status.state is OperationStateV1.SUCCEEDED and status.completed_at:
                        metrics["构建操作/受理到候选就绪"] = seconds(status.accepted_at, status.completed_at)
                        parts, _, _ = await stages(processing, ref, authority, "build")
                        metrics.update({"构建操作/" + name: value for name, value in parts.items()})
                        for name, duration in host_phases.get(ref, {}).items():
                            metrics["构建操作/宿主/" + name] = duration
                elif status.command_type is OperationCommandTypeV1.SPACE_PUBLICATION and status.space_ref:
                    publication = await publications.read(status.space_ref, authority, ref)
                    if publication is None:
                        continue
                    counts["发布/" + publication.phase] += 1
                    metrics = await publication_durations(publication, processing, authority, host_phases)
                for name, value in metrics.items():
                    if value >= 0:
                        samples[name].append(value)
                    else:
                        counts["时钟或区间异常"] += 1
    return {
        "since_utc": since.isoformat(),
        "origin_count": min(len(origins), limit),
        "truncated": len(origins) > limit,
        "upload_journal": log_state,
        "knowledge_host_journal": host_log_state,
        "outcomes": dict(counts),
        "durations": {name: summary(values) for name, values in sorted(samples.items())},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installation", type=Path)
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--limit", type=int, default=250)
    args = parser.parse_args()
    if not 1 <= args.days <= 90 or not 1 <= args.limit <= 5000:
        parser.error("--days 范围 1–90，--limit 范围 1–5000")
    print(
        json.dumps(
            asyncio.run(report(args.installation, days=args.days, limit=args.limit)), ensure_ascii=False, indent=2
        )
    )
