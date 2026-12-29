"""核验 OCR 记录关系与额度，并在接管或恢复时中断已开始的尝试；原图与结果保持原始字节。"""

from pydantic import TypeAdapter

from agent_contracts.foundation.image import IMAGE_MAX_PIXELS
from agent_contracts.plugins.models import parse_plugin_contribution
from agent_contracts.runtime.native_model import read_json_object
from app.infrastructure.postgres import PostgresTransaction
from business_workbench.accounts import OperationActor
from internal_plugins.ocr.models import OcrExecutionSelection, OcrRuntimeCatalog

_ACTOR = TypeAdapter(OperationActor)


async def _validate_execution_metadata(connection: PostgresTransaction) -> None:
    """分页校验固定选择和授权来源；不加载图片与识别正文，也不以当前配置重解释历史。"""
    await connection.execute("DECLARE ocr_restore_metadata NO SCROLL CURSOR FOR "
        "SELECT binding_json,selection_json,actor_json,account_ref FROM wb_ocr.batch UNION ALL "
        "SELECT a.binding_json,a.selection_json,b.actor_json,b.account_ref FROM wb_ocr.attempt a "
        "JOIN wb_ocr.image i USING(image_ref) JOIN wb_ocr.batch b USING(batch_ref)")
    try:
        while rows := await connection.fetch_all("FETCH 200 FROM ocr_restore_metadata"):
            for row in rows:
                try:
                    # 原文先拒绝重复键；身份仍沿用 JSON 严格模式解释枚举与集合。
                    read_json_object(row["actor_json"])
                    actor = _ACTOR.validate_json(row["actor_json"], strict=True)
                    binding = parse_plugin_contribution(
                        read_json_object(row["binding_json"]), include_presentations=True
                    )
                    selection = OcrExecutionSelection.model_validate(read_json_object(row["selection_json"]))
                    catalog = OcrRuntimeCatalog.model_validate(read_json_object(binding.binding_identity))
                    if (actor.account_ref != row["account_ref"] or binding.spec.tool_ref != "ocr.recognize"
                            or binding.model_callable or selection.model not in catalog.models):
                        raise ValueError("ocr_restore_selection_mismatch")
                except (ValueError, TypeError, KeyError):
                    raise ValueError("ocr_restore_execution_metadata_invalid") from None
    finally:
        await connection.execute("CLOSE ocr_restore_metadata")


async def validate_ocr_records(connection: PostgresTransaction) -> None:
    """只检查载荷长度和元数据关系，不把整库图片或结果正文加载到恢复进程。"""
    await _validate_execution_metadata(connection)
    invalid = await connection.fetch_one(
        "SELECT 1 FROM wb_ocr.image i LEFT JOIN wb_ocr.image_content c USING(image_ref) "
        "LEFT JOIN wb_ocr.attempt a ON a.attempt_ref=i.latest_attempt_ref "
        "JOIN wb_ocr.batch b ON b.batch_ref=i.batch_ref "
        "WHERE (i.state='ready')<>(c.image_ref IS NOT NULL) "
        "OR (i.state='ready' AND (octet_length(c.content)<>i.size_bytes OR i.source_bytes<>i.size_bytes "
        "OR i.content_digest IS NULL OR i.width IS NULL OR i.height IS NULL "
        "OR i.width<=0 OR i.height<=0 OR i.width::bigint*i.height>%s)) "
        "OR (i.state='failed' AND (i.source_bytes<>0 OR i.result_reserve<>0)) "
        "OR (i.latest_attempt_ref IS NOT NULL AND (a.attempt_ref IS NULL OR a.image_ref<>i.image_ref)) "
        "OR (b.submitted_at IS NOT NULL AND (i.state='pending' OR i.result_reserve<>0)) LIMIT 1", (IMAGE_MAX_PIXELS,))
    if invalid is not None:
        raise ValueError("ocr_restore_image_relationship_invalid")
    invalid = await connection.fetch_one(
        "SELECT 1 FROM wb_ocr.attempt a LEFT JOIN wb_ocr.result r USING(attempt_ref) "
        "JOIN wb_ocr.image i ON i.image_ref=a.image_ref JOIN wb_ocr.batch b ON b.batch_ref=i.batch_ref "
        "WHERE (a.state IN ('succeeded','degraded'))<>(r.attempt_ref IS NOT NULL) "
        "OR a.result_bytes<>COALESCE(octet_length(r.content),0) "
        "OR (a.state IN ('queued','running') AND (a.reserved_bytes<>4194304 OR a.finished_at IS NOT NULL "
        "OR b.submitted_at IS NULL OR b.deleted_at IS NOT NULL OR b.cancelled OR i.state<>'ready')) "
        "OR (a.state NOT IN ('queued','running') AND (a.reserved_bytes<>0 OR a.finished_at IS NULL)) LIMIT 1")
    if invalid is not None:
        raise ValueError("ocr_restore_attempt_relationship_invalid")
    invalid = await connection.fetch_one(
        "WITH usage AS (SELECT b.account_ref,SUM(i.source_bytes+i.result_reserve) AS bytes "
        "FROM wb_ocr.batch b JOIN wb_ocr.image i USING(batch_ref) GROUP BY b.account_ref UNION ALL "
        "SELECT b.account_ref,SUM(a.reserved_bytes+a.result_bytes) AS bytes FROM wb_ocr.batch b "
        "JOIN wb_ocr.image i USING(batch_ref) JOIN wb_ocr.attempt a USING(image_ref) GROUP BY b.account_ref), "
        "expected AS (SELECT account_ref,SUM(bytes) AS bytes FROM usage GROUP BY account_ref UNION ALL "
        "SELECT '',COALESCE(SUM(bytes),0) FROM usage) "
        "SELECT 1 FROM expected e FULL OUTER JOIN wb_ocr.quota q USING(account_ref) "
        "WHERE COALESCE(e.bytes,0)<>COALESCE(q.used_bytes,0) "
        "OR (e.account_ref='' AND q.account_ref IS NULL) LIMIT 1")
    if invalid is not None:
        raise ValueError("ocr_restore_quota_invalid")
    missing = await connection.fetch_one(
        "SELECT 1 FROM wb_ocr.batch b LEFT JOIN wb_identity.account a USING(account_ref) "
        "WHERE a.account_ref IS NULL OR NOT EXISTS(SELECT 1 FROM wb_ocr.image i WHERE i.batch_ref=b.batch_ref) LIMIT 1")
    if missing is not None:
        raise ValueError("ocr_restore_owner_or_images_missing")


async def interrupt_ocr_attempts(connection: PostgresTransaction, now: int) -> tuple[str, ...]:
    """接管或恢复只中断已经开始的尝试；未开始任务保留固定绑定，由消费者重新核权。"""
    rows = await connection.fetch_all("SELECT a.attempt_ref,a.reserved_bytes,b.account_ref FROM wb_ocr.attempt a "
        "JOIN wb_ocr.image i ON i.image_ref=a.image_ref JOIN wb_ocr.batch b ON b.batch_ref=i.batch_ref "
        "WHERE a.state='running'")
    for row in rows:
        updated = await connection.execute(
            "UPDATE wb_ocr.quota SET used_bytes=used_bytes-%s WHERE account_ref IN ('',%s)",
            (row["reserved_bytes"], row["account_ref"]))
        if updated != 2:
            raise ValueError("ocr_restore_quota_invalid")
        await connection.execute("UPDATE wb_ocr.attempt "
            "SET state='failed',failure_code='ocr_interrupted_unknown',finished_at=%s,reserved_bytes=0 "
            "WHERE attempt_ref=%s", (now, row["attempt_ref"]))
    return tuple(row["attempt_ref"] for row in rows)
