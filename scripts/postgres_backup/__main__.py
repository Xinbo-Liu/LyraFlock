"""固定绑定命令行，不接受自由SQL、宿主命令、数据库端点或活动实例默认值。"""

import asyncio
import json
import sys
from contextlib import suppress
from pathlib import Path

from scripts.common.cli_arguments import OperationsArgumentParser
from scripts.postgres_backup.catalog import preview, prune
from scripts.postgres_backup.config import load_binding
from scripts.postgres_backup.host import operation_lock
from scripts.postgres_backup.schedule import render_schedule
from scripts.postgres_backup.service import create, restore, verify


def main() -> None:
    """先校验参数关系；操作失败与结果输出失败分别分类，不把内部异常原文写入调度日志。"""
    parser = OperationsArgumentParser(description="管理 PostgreSQL 全量备份、隔离恢复演练、待接纳候选和定时单元")
    parser.add_argument("--binding", type=Path, required=True)
    parser.add_argument(
        "command",
        choices=(
            "create",
            "verify",
            "list",
            "prune-preview",
            "prune",
            "restore-rehearsal",
            "restore-candidate",
            "render-schedule",
        ),
    )
    parser.add_argument("--backup-set-ref", help="固定备份集引用。restore-candidate 必填，演练省略时使用最近完整备份")
    parser.add_argument("--catalog-digest")
    args = parser.parse_args()
    if args.backup_set_ref is not None and args.command not in {
        "create", "verify", "restore-rehearsal", "restore-candidate",
    }:
        parser.exit(2, f"{parser.prog}: 该命令不接受 --backup-set-ref\n")
    if args.command == "restore-candidate" and args.backup_set_ref is None:
        parser.exit(2, f"{parser.prog}: restore-candidate 必须通过 --backup-set-ref 固定来源\n")
    if (args.catalog_digest is not None) != (args.command == "prune"):
        parser.exit(2, f"{parser.prog}: 只有 prune 需要 --catalog-digest\n")
    try:
        binding = load_binding(args.binding)
        result: dict[str, object]
        if args.command == "render-schedule":
            result = {
                "schema": "lyraflockPostgresBackupSchedule/v1",
                "units": render_schedule(binding, args.binding),
            }
        else:
            with operation_lock(binding.operation_lock):
                if args.command in {"create", "verify"}:
                    result = asyncio.run(
                        (create if args.command == "create" else verify)(binding, backup_ref=args.backup_set_ref)
                    )
                elif args.command in {"list", "prune-preview"}:
                    result = asyncio.run(preview(binding))
                elif args.command == "prune":
                    result = asyncio.run(prune(binding, expected_digest=args.catalog_digest))
                else:
                    result = asyncio.run(restore(
                        binding, purpose="candidate" if args.command == "restore-candidate" else "rehearsal",
                        backup_ref=args.backup_set_ref,
                    ))
    except Exception as error:
        from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupError

        code = str(error) if isinstance(error, PostgresBackupError) else "postgres_backup_managed_operation_failed"
    else:
        try:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True), flush=True)
        except Exception:
            code = "postgres_backup_result_emission_failed"
            # 关闭失败流，避免解释器退出时再次刷新并覆盖分类退出码。
            with suppress(OSError):
                sys.stdout.close()
        else:
            return
    print(json.dumps({"schema": "lyraflockPostgresBackupFailure/v1", "code": code}), file=sys.stderr)
    raise SystemExit(1) from None


if __name__ == "__main__":
    main()
