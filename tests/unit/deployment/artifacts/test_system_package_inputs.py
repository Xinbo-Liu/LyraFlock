"""系统包构建输入必须完整验真；损坏、额外成员或锁外路径不能进入安装阶段。"""

from __future__ import annotations

import hashlib
import json
import lzma
import sys
from pathlib import Path

import pytest

from deploy import install_system_packages as installer
from scripts.assets.locked_inputs import AssetPreparationError
from scripts.assets.system_packages import plan_system_package_group, system_package_context


def _inputs(root: Path) -> tuple[Path, Path, dict[str, object]]:
    """构造拥有真实原件摘要的最小双发行版锁和独立输入根。"""
    source, inputs = root / "source", root / "inputs"
    (source / "deploy").mkdir(parents=True)
    inputs.mkdir()
    rows: list[dict[str, object]] = []
    for name, raw in (("archives/runtime_1_amd64.deb", b"signed package"),
                      ("python/pip-26.3-py3-none-any.whl", b"locked installer")):
        path = inputs / name
        path.parent.mkdir()
        path.write_bytes(raw)
        rows.append({"path": name, "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw),
                     "url": ("https://files.pythonhosted.org/packages/" + path.name if name.endswith(".whl")
                             else "https://deb.debian.org/debian/pool/main/r/runtime/" + path.name)})
    apk_path = "main/x86_64/runtime-1.0-r0.apk"
    apk = {**rows[0], "path": apk_path, "url": "https://dl-cdn.alpinelinux.org/alpine/v3.25/" + apk_path}
    base = "python:3.12.10@sha256:" + "a" * 64
    document: dict[str, object] = {
        "schema": "lyraflockSystemPackageInputs/v1", "python_installer": {**rows[1], "version": "26.3"},
        "profiles": {
            "alpine": {"distribution": "alpine", "release": "3.25.1", "base_image_reference": base, "files": [apk]},
            "debian": {"distribution": "debian", "release": "13.8", "base_image_reference": base, "files": [rows[0]]},
        },
    }
    (source / "deploy/system-packages.lock.json").write_text(json.dumps(document), encoding="utf-8")
    return source, inputs, document


@pytest.mark.parametrize("fault", (None, "changed", "missing", "extra", "extra-directory"))
def test_system_packages_require_exact_content_before_copy(tmp_path: Path, fault: str | None) -> None:
    """损坏或夹带原件不能生成上下文；有效复制保留原锁摘要和完整身份。"""
    source, inputs, _document = _inputs(tmp_path)
    if fault == "changed":
        (inputs / "archives/runtime_1_amd64.deb").write_bytes(b"tampered")
    elif fault == "missing":
        (inputs / "archives/runtime_1_amd64.deb").unlink()
    elif fault == "extra":
        (inputs / "extra.pkg").write_bytes(b"unlocked")
    elif fault == "extra-directory":
        (inputs / "unlocked").mkdir()
    destination = tmp_path / "context"
    if fault is not None:
        with pytest.raises((AssetPreparationError, FileNotFoundError)):
            system_package_context(source, inputs, destination, profile="debian")
        assert not destination.exists()
        return
    identity = system_package_context(source, inputs, destination, profile="debian")
    assert identity == system_package_context(source, destination, None, profile="debian")
    assert {name: "sha256:" + hashlib.sha256((destination / name).read_bytes()).hexdigest()
            for name in identity} == identity
    group = plan_system_package_group(source, "linux/amd64", "knowledge-base/system-packages", "debian")
    assert {reference.selector for reference in group.references} == {"profiles/debian", "python_installer"}


@pytest.mark.parametrize("fault", ("digest", "escape", "duplicate", "credentials", "extra-field"))
def test_system_lock_rejects_invalid_file_identity(tmp_path: Path, fault: str) -> None:
    """原锁的路径、摘要、唯一性和来源必须在资产规划前成立。"""
    source, _inputs_root, document = _inputs(tmp_path)
    # 从真实序列化边界读回可变 JSON，避免把测试对象误当静态合同。
    document = json.loads(json.dumps(document))
    row = document["profiles"]["debian"]["files"][0]
    if fault == "digest":
        row["sha256"] = "not-a-digest"
    elif fault == "escape":
        row["path"] = "../outside.deb"
    elif fault == "duplicate":
        document["profiles"]["debian"]["files"].append(dict(row))
    elif fault == "credentials":
        row["url"] = "https://user:secret@example.invalid/package.deb"
    else:
        row["unknown"] = True
    (source / "deploy/system-packages.lock.json").write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(AssetPreparationError):
        plan_system_package_group(source, "linux/amd64", "knowledge-base/system-packages", "debian")


def test_installer_rejects_corruption_before_executing_a_package_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正式安装 CLI 在任何命令执行前发现原件摘要变化。"""
    source, inputs, _document = _inputs(tmp_path)
    (inputs / "archives/runtime_1_amd64.deb").write_bytes(b"tampered")
    called: list[tuple[str, ...]] = []
    monkeypatch.setattr(installer, "_run", lambda *arguments: called.append(arguments))
    monkeypatch.setattr(sys, "argv", [
        "installer", "--lock", str(source / "deploy/system-packages.lock.json"),
        "--input-root", str(inputs), "--profile", "debian",
    ])
    with pytest.raises(ValueError, match="digest_mismatch"):
        installer.main()
    assert called == []


@pytest.mark.parametrize("base", (
    "deb.debian.org/debian-security",
    "snapshot.debian.org/archive/debian-security/20261105T080000Z",
))
def test_debian_signed_archive_and_suite_share_identity(base: str) -> None:
    """普通发行源和官方时间快照都按原套件装入独立的签名索引缓存。"""
    relative = "metadata/trixie-security/InRelease"
    host, path, suite = installer._debian_source(f"https://{base}/dists/trixie-security/InRelease", relative)
    assert host + path == base
    assert suite == "trixie-security"


@pytest.mark.parametrize("base", (
    "snapshot.debian.org.evil.invalid/archive/debian/20261105T080000Z",
    "example.invalid@snapshot.debian.org/archive/debian/20261105T080000Z",
    "snapshot.debian.org/archive/debian-security/20261105T080000Z",
    "snapshot.debian.org/archive/debian/latest",
    "snapshot.debian.org/archive/debian/20261105T080000Z/..",
    "deb.debian.org/other",
))
def test_debian_metadata_rejects_unrelated_sources(base: str) -> None:
    """不能用相似域名、浮动别名、其他归档或任意目录替换元数据来源。"""
    with pytest.raises(ValueError, match="debian_metadata_source_invalid"):
        installer._debian_source(f"https://{base}/dists/trixie/InRelease", "metadata/trixie/InRelease")


@pytest.mark.parametrize("item", ("alpine", "debian", "python"))
def test_system_lock_rejects_a_foreign_mirror(tmp_path: Path, item: str) -> None:
    """下载前按制品类型核对归档来源，防止任意 HTTPS 镜像进入锁。"""
    _source, _inputs_root, document = _inputs(tmp_path)
    lock = json.loads(json.dumps(document))
    row = lock["python_installer"] if item == "python" else lock["profiles"][item]["files"][0]
    row["url"] = "https://unrelated.invalid/" + row["path"]
    with pytest.raises(ValueError, match="system_package_source_invalid"):
        installer.validate_system_package_lock(lock)


def _release_files(root: Path, fault: str) -> list[dict[str, object]]:
    """生成三个已固定时间的索引样本，每次只改变一项签名后的校验条件。"""
    rows: list[dict[str, object]] = []
    for suffix in ("", "-updates", "-security"):
        suite = ("other" if suffix == "-security" and fault == "mixed" else "trixie") + suffix
        security = suffix == "-security"
        section = "debian-security" if security else "debian"
        stamp = "20240102T000000Z"
        if security:
            stamp = {"future": "29990101T000000Z", "calendar": "20240231T000000Z", "split": "20240102T010000Z"}.get(
                fault, stamp,
            )
        host = f"snapshot.debian.org/archive/{section}/{stamp}"
        if fault == "live":
            host = f"deb.debian.org/{section}"
        url = f"https://{host}/dists/{suite}/"
        folder = root / "metadata" / suite
        index = "main/binary-amd64/Packages.xz"
        path = folder / index
        path.parent.mkdir(parents=True)
        data = lzma.compress(b"")
        path.write_bytes(data)
        label = "Debian-Security" if security else "Debian"
        fields = f"Origin: Debian\nLabel: {label}\nCodename: {suite}\nDate: Mon, 01 Jan 2024 00:00:00 UTC\n"
        if suffix:
            fields += "Valid-Until: Wed, 03 Jan 2024 00:00:00 UTC\n"
        if security:
            changes = {
                "wrong-name": ("Codename: trixie-security", "Codename: trixie"),
                "label": ("Label: Debian-Security", "Label: Debian"),
                "early": ("Mon, 01 Jan", "Wed, 03 Jan"),
                "expired": ("Wed, 03 Jan", "Tue, 02 Jan"),
                "missing": ("Valid-Until:", "Other:"),
                "naive": (" UTC\n", "\n"),
                "invalid": ("Mon, 01 Jan", "bad"),
                "repeated": ("Date:", "Date: Mon, 01 Jan 2024 00:00:00 UTC\nDate:"),
            }
            if fault in changes:
                fields = fields.replace(*changes[fault])
        digest = hashlib.sha256(data).hexdigest()
        release = "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA256\n\n" + fields
        release += f"SHA256:\n {digest} {len(data)} {index}\n-----BEGIN PGP SIGNATURE-----\n"
        if security and fault == "unsigned":
            release = release.replace("SHA256:\n ", "SHA256:\n-----BEGIN PGP SIGNATURE-----\n ")
        (folder / "InRelease").write_text(release, encoding="utf-8")
        rows.extend({"path": f"metadata/{suite}/{name}", "url": url + name} for name in ("InRelease", index))
    return rows


@pytest.mark.parametrize("fault", (
    "valid", "expired", "missing", "naive", "invalid", "repeated", "early", "future", "calendar", "split",
    "wrong-name", "label", "mixed", "unsigned", "live", "signature",
))
def test_debian_installer_checks_signed_snapshot_before_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """快照按锁定时刻、普通源按当前时刻核验，失败时不得进入 APT 安装。"""
    calls: list[str] = []

    def capture(command: str, *_args: str) -> None:
        """只记录调用顺序，不在单元测试中启动包管理器。"""
        calls.append(command)
        if command == "gpgv" and fault == "signature":
            raise ValueError("debian_signature_invalid")

    monkeypatch.setattr(installer, "_run", capture)
    rows = _release_files(tmp_path, fault)
    if fault == "valid":
        installer._install_debian(tmp_path, rows)
        assert calls == ["gpgv"] * 3 + ["apt-get"] * 2
    else:
        with pytest.raises(ValueError, match="debian_"):
            installer._install_debian(tmp_path, rows)
        assert "apt-get" not in calls


@pytest.mark.parametrize(("profile", "filename", "url"), (
    ("alpine", "main/x86_64/runtime-1.0-r0.apk",
     "https://dl-cdn.alpinelinux.org/alpine/v3.24/main/x86_64/runtime-1.0-r0.apk"),
    ("alpine", "main/x86_64/runtime-1.0-r0.apk",
     "https://dl-cdn.alpinelinux.org/alpine/v3.25/main/aarch64/runtime-1.0-r0.apk"),
    ("debian", "archives/runtime_1_amd64.deb",
     "https://deb.debian.org/debian/pool/main/r/runtime/runtime_2_amd64.deb"),
    ("debian", "archives/runtime_1_amd64.deb",
     "https://deb.debian.org/debian/pool/main/r/%2e%2e/runtime_1_amd64.deb"),
    ("debian", "archives/runtime_1_amd64.deb",
     "https://deb.debian.org/debian/pool/main/r%2fruntime/runtime_1_amd64.deb"),
    ("debian", "metadata/trixie/InRelease",
     "https://snapshot.debian.org/archive/debian/20240102T000000Z/dists/trixie-updates/InRelease"),
))
def test_system_download_is_bound_to_archive_and_path(profile: str, filename: str, url: str) -> None:
    """官方域名不能代替对分支、架构、文件名和索引路径的检查。"""
    with pytest.raises(ValueError, match="system_package_source_invalid"):
        installer._check_file_source(profile, "3.25.1" if profile == "alpine" else "13.8", filename, url)
