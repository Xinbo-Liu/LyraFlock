"""检查或同步固定知识库合同的递归摘要。"""

from __future__ import annotations

import argparse
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    """对固定合同执行只读摘要检查或 CAS 同步。

    参数:
        argv（Sequence[str] | None）表示测试可注入的命令行参数；为空时读取真实进程参数。

    返回:
        int: 摘要检查或同步成功时为零，可控输入与文件错误时为一。
    """

    parser = argparse.ArgumentParser(description="生成或检查固定知识库合同递归摘要")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="只读检查固定合同摘要")
    mode.add_argument("--write", action="store_true", help="同步固定合同摘要")
    arguments = parser.parse_args(argv)

    from scripts.common.console import print_detail, print_fail, print_pass
    from scripts.common.repository_layout import REPOSITORY_ROOT
    from scripts.docs.knowledge_base.documents.checksum_writer import synchronize_contract_checksum
    from scripts.docs.knowledge_base.documents.filesystem_snapshot import validate_knowledge_root
    from scripts.docs.knowledge_base.documents.paths import KNOWLEDGE_ROOT_RELATIVE_PATH
    from scripts.docs.knowledge_base.schema.primitives import KnowledgePackageError

    try:
        if arguments.check:
            snapshot = validate_knowledge_root(
                REPOSITORY_ROOT / KNOWLEDGE_ROOT_RELATIVE_PATH,
                repository_root=REPOSITORY_ROOT,
            )
            print_pass(
                "知识库固定合同摘要完整："
                f"{snapshot.selected_snapshot.document_version}"
            )
            return 0
        changed = synchronize_contract_checksum(REPOSITORY_ROOT)
    except (KnowledgePackageError, OSError, ValueError) as exc:
        print_fail("知识库固定合同摘要输入、生成或写入")
        print_detail(str(exc))
        return 1
    print_pass("知识库固定合同摘要已同步" if changed else "知识库固定合同摘要一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
