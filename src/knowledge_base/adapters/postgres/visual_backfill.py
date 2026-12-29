"""对已绑定空间分页读取需补建的当前头版本，每次在一个只读快照固定来源和修订。"""

from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.postgres.connection import open_postgres_async_transaction_connection
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.credentials import PostgresHostControlBindingV1
from knowledge_base.application.import_processing.visual_backfill import Candidate
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1


async def next_candidate(
    paths: DeploymentPathsV1, space: str, after: str | None, source: str | None
) -> Candidate | None:
    """在同一只读快照取待补建头版本及授权修订；空间不可用时拒绝，候选耗尽时返回空。"""
    async with (
        open_postgres_async_transaction_connection(
            PostgresCredentialProfileV1.CONTROL_SERVICE,
            endpoints=paths.service_endpoints,
            host_control=PostgresHostControlBindingV1(paths),
        ) as conn,
        conn.transaction(),
        conn.cursor() as cursor,
    ):
        await cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        await cursor.execute("SELECT set_config('kb_control.space_ref',%s,true)", (space,))
        await cursor.execute(
            "SELECT c.*,s.access_revision,s.state,s.pending_access_revision FROM kb_control.read_access_state_v1() s "
            "LEFT JOIN LATERAL kb_catalog.visual_backfill_candidate_v1(s.space_ref,%s,%s) c "
            "ON s.state='active' AND s.pending_access_revision IS NULL",
            (after, source),
        )
        row = await cursor.fetchone()
    if row is None or len(row) != 8 or row[6] != "active" or row[7] is not None:
        raise ValueError("visual_backfill_space_unavailable")
    source_ref, version, manifest, basis, declaration, revision = row[:6]
    if source_ref is None:
        return None
    if (not isinstance(manifest, bytes | memoryview) or type(revision) is not int
            or (basis is not None and not isinstance(basis, dict))
            or (declaration is not None and not isinstance(declaration, dict))):
        raise ValueError("visual_backfill_candidate_invalid")
    return Candidate(str(source_ref), str(version), ImmutableImportPackageV1.from_canonical_bytes(bytes(manifest)),
                     basis, declaration, revision)
