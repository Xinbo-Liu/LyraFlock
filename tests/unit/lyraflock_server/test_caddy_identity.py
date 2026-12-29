"""正式入口校验锁定版本 Caddy 的 Go 元数据和可执行路径。"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.lyraflock_server.installation_support import installation_for

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Caddy 宿主安装器只在 Linux 运行")

_HASH = "h1:" + "A" * 43 + "="
_OTHER_HASH = "h1:" + "B" * 43 + "="
_CORE = "github.com/caddyserver/caddy/v2"
_VERSION = f"v2.11.4 {_HASH}"
_BUILD_INFO = f"path caddy\nmod caddy (devel)\ndep {_CORE} v2.11.4 {_HASH}\ndep example.org/other v1.0.0 {_OTHER_HASH}"


def test_official_caddy_build_identity_uses_core_dependency() -> None:
    from deploy.workbench_host.install_linux import _require_caddy_identity

    _require_caddy_identity(_VERSION, _BUILD_INFO, "2.11.4")


@pytest.mark.parametrize("version_output,build_info", [
    (f"v2.11.3 {_HASH}", _BUILD_INFO),
    ("v2.11.4", _BUILD_INFO),
    (_VERSION, _BUILD_INFO.replace("path caddy", "path example.org/other")),
    (_VERSION, _BUILD_INFO + "\npath caddy"),
    (_VERSION, _BUILD_INFO.replace("mod caddy (devel)", "mod patched (devel)")),
    (_VERSION, _BUILD_INFO.replace("v2.11.4 " + _HASH, "v2.11.3 " + _HASH)),
    (_VERSION, _BUILD_INFO.replace("v2.11.4 " + _HASH, "v2.11.4 " + _OTHER_HASH)),
    (_VERSION, _BUILD_INFO + f"\ndep {_CORE} v2.11.4 {_HASH}"),
    (_VERSION, _BUILD_INFO.replace(f"dep {_CORE} v2.11.4 {_HASH}",
                                    f"dep {_CORE} v2.11.4 {_HASH}\n=> example.org/patched v2.11.4 {_HASH}")),
])
def test_caddy_identity_rejects_conflicting_or_replaced_build(
    version_output: str, build_info: str,
) -> None:
    from deploy.workbench_host.install_linux import _require_caddy_identity

    with pytest.raises(ValueError, match="workbench_caddy_version_mismatch"):
        _require_caddy_identity(version_output, build_info, "2.11.4")


@pytest.mark.parametrize("parent_mode,parent_uid", [
    (stat.S_IFDIR | 0o775, 0),
    (stat.S_IFDIR | 0o757, 0),
    (stat.S_IFDIR | 0o755, 1000),
    (stat.S_IFLNK | 0o777, 0),
    (stat.S_IFREG | 0o755, 0),
])
def test_caddy_command_rejects_untrusted_parent_before_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent_mode: int, parent_uid: int,
) -> None:
    from deploy.workbench_host import install_linux

    installation = installation_for(tmp_path)
    executable = tmp_path / "caddy"
    executable.write_bytes(b"fixture")
    real_lstat = Path.lstat

    def fake_lstat(path: Path) -> os.stat_result | SimpleNamespace:
        if path == executable:
            return SimpleNamespace(st_mode=stat.S_IFREG | 0o755, st_uid=0, st_gid=0, st_nlink=1)
        if path == tmp_path:
            return SimpleNamespace(st_mode=parent_mode, st_uid=parent_uid)
        if path in executable.parents:
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
        return real_lstat(path)

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: pytest.fail("untrusted Caddy ran"))
    with pytest.raises(ValueError, match="workbench_caddy_executable_invalid"):
        install_linux._run_caddy(installation, executable, "version")
