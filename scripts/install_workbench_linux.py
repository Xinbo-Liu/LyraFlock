"""通过标准库候选 bootstrap 引导工作台安装，不从检出加载正式核心。"""

from __future__ import annotations

import os
import sys


def main() -> int:
    """只定位受信安装工具；核心安装和新解释器切换由同一 bootstrap 完成。"""
    if not (sys.flags.isolated and sys.flags.no_site and sys.flags.dont_write_bytecode):
        if os.name == "nt":
            # Windows CRT 不替 argv 转义，overlay 还会提前退出；等待隔离子进程传回真实输出与状态。
            # repr 只表达原参数；hex 让固定 -c 参数不含 CRT 引号或空白。runpy 仅在 -IBS 内导入。
            script = os.path.realpath(__file__)
            bootstrap = ("import runpy,sys;sys.argv=" + repr([script, *sys.argv[1:]])
                         + ";runpy.run_path(" + repr(script) + ",run_name='__main__')")
            command = "exec(bytes.fromhex('" + bootstrap.encode("utf-8").hex() + "'))"
            return os.spawnv(os.P_WAIT, sys.executable, ["python", "-IBS", "-c", command])
        os.execv(sys.executable, [sys.executable, "-IBS", os.path.realpath(__file__), *sys.argv[1:]])
    from pathlib import Path

    source_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(source_root))
    from scripts.common.instance_management import manage_instance
    return manage_instance(source_root, sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
