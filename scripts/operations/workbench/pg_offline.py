"""原生与容器单机工作台共用的离线 PostgreSQL 检查，不创建或启动集群。"""

import subprocess
from pathlib import Path

from scripts.operations.workbench.instance import PACKAGE


def require_stopped_postgres(pg: Path, system_identifier: str) -> None:
    """在调用方持有的停机窗口内核对物理标识和完整关库检查点；控制文件损坏时拒绝。"""
    if (pg / "postmaster.pid").exists():
        raise ValueError("数据库未正常停机")
    result = subprocess.run(
        [PACKAGE / "postgres/bin/pg_controldata", pg], capture_output=True, text=True, timeout=20,
        env={"LC_ALL": "C", "LD_LIBRARY_PATH": str(PACKAGE / "postgres/lib")},
    )
    fields = {key: value.strip() for line in result.stdout.splitlines()
              for key, _, value in (line.partition(":"),)}
    if (result.returncode or result.stderr or fields.get("Database cluster state") != "shut down"
            or fields.get("Database system identifier") != system_identifier):
        raise ValueError("数据库身份不匹配或没有完整的停机检查点")
