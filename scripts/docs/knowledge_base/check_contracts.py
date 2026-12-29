"""知识库合同只读检查的唯一命令入口。"""

from __future__ import annotations

import argparse
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    """核对固定合同与发布身份、摘要、文档和机器合同的一致性。

    参数:
        argv（Sequence[str] | None）表示测试可注入的命令行参数；为空时读取真实进程参数。

    返回:
        int: 当前合同完整覆盖时为零，输入、文件或合同校验失败时为一。
    """

    parser = argparse.ArgumentParser(description="检查固定知识库合同")
    parser.parse_args(argv)

    from scripts.common.console import print_detail, print_fail, print_pass
    from scripts.common.repository_layout import REPOSITORY_ROOT
    from scripts.docs.knowledge_base.documents.filesystem_snapshot import validate_knowledge_root
    from scripts.docs.knowledge_base.documents.markdown import validate_contract_snapshot
    from scripts.docs.knowledge_base.documents.paths import KNOWLEDGE_ROOT_RELATIVE_PATH
    from scripts.docs.knowledge_base.schema.primitives import KnowledgeContractError, KnowledgePackageError

    try:
        root_snapshot = validate_knowledge_root(
            REPOSITORY_ROOT / KNOWLEDGE_ROOT_RELATIVE_PATH,
            repository_root=REPOSITORY_ROOT,
        )
        records = validate_contract_snapshot(root_snapshot)
    except (KnowledgeContractError, KnowledgePackageError, OSError, ValueError) as exc:
        print_fail("知识库目标版本合同、候选锁或文档完整性")
        print_detail(str(exc))
        return 1
    print_pass(
        f"知识库 {root_snapshot.selected_snapshot.document_version} 固定合同完整覆盖："
        f"{len(records)} 个合同所有者"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
