"""Linux 标准包入口。隔离解释器不加载用户站点、当前目录或 .pth 文件。"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def main() -> int:
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
        raise RuntimeError("需要安装包的隔离解释器")
    package = Path(__file__).resolve(strict=True).parent
    if (Path(sys.executable).resolve() != package / "python/bin/python3.12"
            or package.stat().st_uid or package.stat().st_mode & 0o022):
        raise RuntimeError("解释器或安装包归属不符")
    sys.path.extend([str(package / "python/lib/python3.12/site-packages"), str(package)])
    if sys.argv[1:] == ["--serve"] and os.geteuid() != 0:
        from agent_contracts.observability.failure_location import write_failure_location_v1
        from scripts.operations.workbench.server import main as serve

        sys.argv.pop()
        try:
            return serve()
        except Exception as error:
            write_failure_location_v1(error)
            return 1
    from scripts.operations.workbench.cli import main as manage

    return manage()


if __name__ == "__main__":
    raise SystemExit(main())
