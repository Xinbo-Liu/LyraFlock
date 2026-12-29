"""在应用网络命名空间内检查存活、构建身份和业务就绪状态。"""

import argparse
import json
import re
import sys
from collections.abc import Sequence

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.readiness import PROCESS_HEALTH_PATH, STORAGE_READINESS_PATH
from app.schemas.health import HealthData, ReadinessData, ReadinessStatus
from safe_upstream.loopback_probe import read_loopback_probe
from scripts.common.cli_arguments import OperationsArgumentParser


def build_parser() -> argparse.ArgumentParser:
    """完整检查要求制品身份。存活检查直接读取进程状态。"""
    parser = OperationsArgumentParser(description="检查本机 LyraFlock 运行状态")
    parser.add_argument("--health-only", action="store_true", help="仅检查进程存活")
    parser.add_argument("--expected-version", help="预期应用版本")
    parser.add_argument("--expected-build-commit", help="预期构建使用的 40 位 Git 提交")
    return parser


def _read(path: str) -> bytes:
    """先拒绝重复字段，再由对应的数据类型验证响应。"""
    body = read_loopback_probe(path)
    loads_strict_json(body.decode("utf-8"))
    return body


def main(argv: Sequence[str] | None = None) -> int:
    """就绪时输出已验证的受限字段。失败时不打印上游内容。"""
    args = build_parser().parse_args(argv)
    try:
        health = HealthData.model_validate_json(_read(PROCESS_HEALTH_PATH))
        if args.health_only:
            if args.expected_version or args.expected_build_commit:
                raise ValueError("存活检查不校验制品")
            return 0
        commit = args.expected_build_commit
        if (not isinstance(commit, str) or re.fullmatch("[0-9a-f]{40}", commit) is None
                or health.version != args.expected_version or health.build_commit != commit[:12]):
            raise ValueError("制品与运行身份不一致")
        readiness = ReadinessData.model_validate_json(_read(STORAGE_READINESS_PATH))
        if readiness.status == ReadinessStatus.NOT_READY:
            raise ValueError("必需组件未就绪")
        print(json.dumps({"health": health.model_dump(mode="json"), "readiness": readiness.model_dump(mode="json")},
                         ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    except (OSError, ValueError, RuntimeError, RecursionError):
        print("[失败] 本机维护探测未通过", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
