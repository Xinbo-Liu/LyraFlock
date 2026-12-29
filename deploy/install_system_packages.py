"""在断网镜像构建中验真并安装冻结系统包，保持原 Python 解释器字节不变。"""

from __future__ import annotations

import argparse
import hashlib
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import unquote, urlsplit


def validate_system_package_lock(value: object) -> None:
    """校验系统包锁的唯一格式、适用平台、来源及封闭文件身份。"""
    if not isinstance(value, dict) or set(value) != {"schema", "python_installer", "profiles"}:
        raise ValueError("system_package_lock_invalid")
    if value["schema"] != "lyraflockSystemPackageInputs/v1":
        raise ValueError("system_package_lock_invalid")
    profiles, installer = value["profiles"], value["python_installer"]
    if not isinstance(profiles, dict) or set(profiles) != {"alpine", "debian"}:
        raise ValueError("system_package_profiles_invalid")
    if not isinstance(installer, dict) or set(installer) != {"path", "url", "sha256", "size_bytes", "version"}:
        raise ValueError("system_package_installer_invalid")
    version = installer["version"]
    if not isinstance(version, str) or re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", version) is None:
        raise ValueError("system_package_installer_invalid")
    if installer["path"] != f"python/pip-{version}-py3-none-any.whl":
        raise ValueError("system_package_installer_invalid")
    for name, profile in profiles.items():
        if not isinstance(profile, dict) or set(profile) != {
            "distribution", "release", "base_image_reference", "files",
        } or profile["distribution"] != name:
            raise ValueError("system_package_profile_invalid")
        if not isinstance(profile["release"], str) or re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", profile["release"]) is None:
            raise ValueError("system_package_release_invalid")
        base = profile["base_image_reference"]
        if not isinstance(base, str) or re.fullmatch(r"python:[^\s@]+@sha256:[0-9a-f]{64}", base) is None:
            raise ValueError("system_package_base_invalid")
        rows = profile["files"]
        if not isinstance(rows, list) or not rows:
            raise ValueError("system_package_files_empty")
        seen: set[str] = set()
        for row in [*rows, installer]:
            required = {"path", "url", "sha256", "size_bytes"}
            if not isinstance(row, dict) or set(row) != (required | {"version"} if row is installer else required):
                raise ValueError("system_package_file_invalid")
            relative, url, digest, size = row["path"], row["url"], row["sha256"], row["size_bytes"]
            if (
                not isinstance(relative, str) or not relative or PurePosixPath(relative).is_absolute()
                or PurePosixPath(relative).as_posix() != relative or ".." in PurePosixPath(relative).parts
                or any(ord(char) < 32 or char in "\\:" or ord(char) == 127 for char in relative)
                or relative in seen or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or type(size) is not int or not 0 < size <= 128 * 1024**2 or not isinstance(url, str)
            ):
                raise ValueError("system_package_file_invalid")
            _check_file_source("python" if row is installer else name, profile["release"], relative, url)
            seen.add(relative)


def _check_file_source(profile: str, release: str, relative: str, url: str) -> None:
    """在下载前核对制品类型、官方来源、架构和文件名。"""
    source = urlsplit(url)
    if source.scheme != "https" or source.query or source.fragment or any(char.isspace() for char in url):
        raise ValueError("system_package_source_invalid")
    if profile == "python":
        expected = (source.netloc == "files.pythonhosted.org" and source.path.startswith("/packages/")
                    and source.path.endswith("/" + PurePosixPath(relative).name))
    elif profile == "alpine":
        branch = ".".join(release.split(".")[:2])
        expected = (re.fullmatch(r"(main|community)/x86_64/[^/]+\.apk", relative) is not None
                    and source.netloc == "dl-cdn.alpinelinux.org"
                    and source.path == f"/alpine/v{branch}/{relative}")
    elif relative.startswith("archives/"):
        # APT 将 epoch 编入缓存文件名，Debian 仓库路径则省略它。
        name = re.sub(r"_[0-9]+:", "_", unquote(relative.removeprefix("archives/")), count=1)
        expected = ("/" not in name and name.endswith(".deb") and unquote(source.path).endswith("/" + name)
                    and _archive_root(source.netloc, source.path.partition("/pool/")[0])
                    and "/pool/" in source.path)
    else:
        prefix, separator, member = relative.removeprefix("metadata/").partition("/")
        expected = (relative.startswith("metadata/") and bool(separator)
                    and member in {"InRelease", "main/binary-amd64/Packages.xz"}
                    and _archive_root(source.netloc, source.path.partition("/dists/")[0])
                    and source.path.endswith(f"/dists/{prefix}/{member}"))
    decoded = unquote(source.path)
    if (not expected or ".." in decoded.split("/") or "\\" in decoded or any(ord(c) < 32 for c in decoded)
            or decoded.count("/") != source.path.count("/")):
        raise ValueError("system_package_source_invalid")


def _archive_root(host: str, repository: str) -> bool:
    """限制 Debian 主仓和安全仓的官方实时源或固定时间快照。"""
    if host == "deb.debian.org":
        return repository in {"/debian", "/debian-security"}
    return host == "snapshot.debian.org" and re.fullmatch(
        r"/archive/debian(?:-security)?/[0-9]{8}T[0-9]{6}Z", repository,
    ) is not None


def _digest(path: Path) -> str:
    """流式计算已确认普通文件的 SHA-256。"""
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _run(executable: Literal["apk", "apt-get", "gpgv", "python"], *arguments: str) -> None:
    """只执行四种安装原语，Python 固定禁写；失败不补下载或改变输入。"""
    if executable == "python":
        command = [sys.executable, "-I", "-B", *arguments]
    elif executable == "apk":
        command = ["apk", *arguments]
    elif executable == "apt-get":
        command = ["apt-get", *arguments]
    elif executable == "gpgv":
        command = ["gpgv", *arguments]
    else:
        raise ValueError("system_package_command_invalid")
    subprocess.run(command, check=True, env={**os.environ, "DEBIAN_FRONTEND": "noninteractive"})


def _verified_inputs(root: Path, rows: list[dict[str, object]]) -> dict[str, Path]:
    """先验证完整文件闭包，防止未验证原件进入包管理器。"""
    if not root.is_absolute() or root.resolve() != root or not root.is_dir():
        raise ValueError("system_package_root_invalid")
    expected: dict[str, Path] = {}
    allowed_directories: set[str] = set()
    for row in rows:
        relative, digest, size = row["path"], row["sha256"], row["size_bytes"]
        if (
            not isinstance(relative, str) or not relative
            or PurePosixPath(relative).is_absolute() or PurePosixPath(relative).as_posix() != relative
            or any(part in {".", ".."} for part in PurePosixPath(relative).parts)
            or any(ord(char) < 32 or char in "\\:" for char in relative)
            or relative in expected or not isinstance(digest, str)
            or re.fullmatch(r"[0-9a-f]{64}", digest) is None or type(size) is not int or size <= 0
        ):
            raise ValueError("system_package_file_identity_invalid")
        path = root / relative
        for parent in PurePosixPath(relative).parents:
            if parent != PurePosixPath("."):
                allowed_directories.add(parent.as_posix())
        expected[relative] = path
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink() or not (
            path.is_dir() and relative in allowed_directories or path.is_file() and relative in expected
        ):
            raise ValueError("system_package_members_invalid")
    for row in rows:
        path = expected[str(row["path"])]
        if not path.is_file() or path.stat().st_size != row["size_bytes"] or _digest(path) != row["sha256"]:
            raise ValueError("system_package_digest_mismatch")
    return expected


def _debian_source(url: str, relative: str) -> tuple[str, str, str]:
    """核对发行版目录和归档身份，只接受官方源及精确到秒的官方快照。"""
    parsed = urlsplit(url)
    repository, marker, suffix = parsed.path.partition("/dists/")
    suite, _, filename = suffix.partition("/")
    if (parsed.scheme != "https" or not marker or parsed.query or parsed.fragment
            or filename != "InRelease" or relative != f"metadata/{suite}/InRelease"
            or not re.fullmatch(r"[a-z][a-z-]+", suite)):
        raise ValueError("debian_metadata_source_invalid")
    archive = "debian-security" if suite.endswith("-security") else "debian"
    if not _archive_root(parsed.netloc, repository) or archive not in repository.split("/"):
        raise ValueError("debian_metadata_source_invalid")
    return parsed.netloc, repository, suite


def _release_time(value: str) -> datetime:
    """解析已验签索引提供的 UTC 日期，拒绝无时区的边界。"""
    try:
        stamp = parsedate_to_datetime(value)
    except (ValueError, OverflowError) as error:
        raise ValueError("debian_metadata_time_invalid") from error
    if stamp.tzinfo is None or stamp.utcoffset() != timedelta(0):
        raise ValueError("debian_metadata_time_invalid")
    return stamp


def _signed_index(text: str, suite: str, reference: datetime, declaration: tuple[str, str, str]) -> None:
    """只信任通过 gpgv 校验的正文，将代号、有效期和索引摘要绑定到同一次取件。"""
    _headers, _, payload = text.partition("\n\n")
    signed, signature, _tail = payload.partition("\n-----BEGIN PGP SIGNATURE-----")
    marker = "-----BEGIN PGP SIGNED MESSAGE-----"
    if not text.startswith(marker + "\n") or text.count(marker) != 1 or not signature:
        raise ValueError("debian_release_envelope_invalid")
    fields: dict[str, str] = {}
    for key, value in re.findall(r"^(Origin|Label|Codename|Date|Valid-Until):[ \t]*(.*)$", signed, re.MULTILINE):
        if key in fields:
            raise ValueError("debian_metadata_duplicate")
        fields[key] = value
    label = "Debian-Security" if suite.endswith("-security") else "Debian"
    if fields.get("Origin") != "Debian" or fields.get("Label") != label or fields.get("Codename") != suite:
        raise ValueError("debian_metadata_release_invalid")
    if _release_time(fields.get("Date", "")) > reference:
        raise ValueError("debian_metadata_time_invalid")
    expiring = suite.endswith(("-security", "-updates")) or "Valid-Until" in fields
    if expiring and reference >= _release_time(fields.get("Valid-Until", "")):
        raise ValueError("debian_metadata_expired")
    section = re.search(r"^SHA256:\n((?: [^\n]*\n?)+)", signed, re.MULTILINE)
    if section is None or not any(tuple(line.split()) == declaration for line in section[1].splitlines()):
        raise ValueError("debian_index_signature_binding_invalid")


def _debian_reference(sources: list[tuple[str, str, str]]) -> datetime:
    """校验同一发行版和签名索引时点，实时源使用当前时间，固定快照按归档时刻验证。"""
    suites = {suite for _, _, suite in sources}
    stamps = {root.rsplit("/", 1)[1] if host == "snapshot.debian.org" else None for host, root, _ in sources}
    if len(sources) != 3 or len(suites) != 3 or len(stamps) != 1:
        raise ValueError("debian_metadata_closure_invalid")
    if not any({base, base + "-security", base + "-updates"} == suites for base in suites):
        raise ValueError("debian_metadata_closure_invalid")
    now = datetime.now(UTC)
    stamp = stamps.pop()
    if stamp is None:
        return now
    try:
        moment = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError as error:
        raise ValueError("debian_metadata_time_invalid") from error
    if moment > now:
        raise ValueError("debian_metadata_time_invalid")
    return moment


def _install_debian(root: Path, rows: list[dict[str, object]]) -> None:
    """核对 Debian 签名及压缩索引，只从冻结缓存解析并安装完整升级闭包。"""
    with tempfile.TemporaryDirectory(prefix="lyraflock-system-packages-") as temporary:
        work = Path(temporary)
        lists, archives = work / "lists", work / "archives"
        for directory in (lists, archives, lists / "partial", archives / "partial"):
            directory.mkdir()
        sources: list[str] = []
        origins = [_debian_source(str(row["url"]), str(row["path"])) for row in rows
                   if str(row["path"]).endswith("/InRelease")]
        reference = _debian_reference(origins)
        for host, repository, suite in origins:
            relative = f"metadata/{suite}/InRelease"
            index = f"metadata/{suite}/main/binary-amd64/Packages.xz"
            expected_url = f"https://{host}{repository}/dists/{suite}/main/binary-amd64/Packages.xz"
            if not any(item["path"] == index and item["url"] == expected_url for item in rows):
                raise ValueError("debian_metadata_index_source_invalid")
            release = root / relative
            _run("gpgv", "--keyring", "/usr/share/keyrings/debian-archive-keyring.gpg", str(release))
            package_path = release.parent / "main/binary-amd64/Packages.xz"
            compressed = package_path.read_bytes()
            declaration = (
                hashlib.sha256(compressed).hexdigest(), str(len(compressed)), "main/binary-amd64/Packages.xz",
            )
            _signed_index(release.read_text(encoding="utf-8"), suite, reference, declaration)
            with lzma.open(package_path) as stream:
                package_index = stream.read(128 * 1024**2 + 1)
            if len(package_index) > 128 * 1024**2:
                raise ValueError("debian_index_size_invalid")
            prefix = (host + repository + "/dists/" + suite).replace("/", "_")
            shutil.copyfile(release, lists / (prefix + "_InRelease"))
            (lists / (prefix + "_main_binary-amd64_Packages")).write_bytes(package_index)
            sources.append(
                f"Types: deb\nURIs: https://{host}{repository}\nSuites: {suite}\n"
                "Components: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.gpg\n"
            )
        source_file = work / "frozen.sources"
        source_file.write_text("\n".join(sources))
        for row in rows:
            relative = str(row["path"])
            if relative.startswith("archives/"):
                shutil.copyfile(root / relative, archives / Path(relative).name)
        options = (
            "-o", f"Dir::Etc::sourcelist={source_file}", "-o", "Dir::Etc::sourceparts=-",
            "-o", f"Dir::State::lists={lists}", "-o", f"Dir::Cache::archives={archives}",
        )
        _run("apt-get", *options, "-y", "--no-download", "--no-install-recommends", "dist-upgrade")
        _run("apt-get", *options, "-y", "--no-download", "autoremove", "--purge")


def main() -> None:
    """消费构建源码中的锁与只读输入挂载，安装后复核发行版和 Python 身份。"""
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--input-root", type=Path, required=True)
    parser.add_argument("--profile", choices=("alpine", "debian"), required=True)
    arguments = parser.parse_args()
    lock = json.loads(arguments.lock.read_bytes())
    validate_system_package_lock(lock)
    profile = lock["profiles"][arguments.profile]
    installer = lock["python_installer"]
    rows = [*profile["files"], installer]
    inputs = _verified_inputs(arguments.input_root, rows)
    interpreter = Path(sys.executable).resolve()
    python_digest = _digest(interpreter)
    if arguments.profile == "alpine":
        _run(
            "apk", "--repositories-file", "/dev/null", "--no-network", "add", "--upgrade",
            *(str(inputs[row["path"]]) for row in profile["files"]),
        )
        observed_release = Path("/etc/alpine-release").read_text().strip()
    else:
        _install_debian(arguments.input_root, profile["files"])
        observed_release = Path("/etc/debian_version").read_text().strip()
    if observed_release != profile["release"] or _digest(interpreter) != python_digest:
        raise ValueError("system_package_runtime_identity_changed")
    _run(
        "python", "-m", "pip", "install", "--no-index", "--no-deps",
        "--root-user-action=ignore", str(inputs[installer["path"]]),
    )
    _run("python", "-c", "import ssl,sqlite3,ctypes,bz2,lzma,readline,zlib")
    print(json.dumps({"distribution": profile["distribution"], "release": observed_release,
                      "python_sha256": python_digest, "pip": installer["version"]}, sort_keys=True))


if __name__ == "__main__":
    main()
