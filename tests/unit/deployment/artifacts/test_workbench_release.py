"""公开单机发行的仓库摘要、可重复核对、附件及权限边界。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.assets.planning import selected_modules
from scripts.common.generated_regions import strip_markdown_generated_region
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.docs.repository_responsibility_contract import RESPONSIBILITY_REGION_SPEC
from scripts.release import workbench_release as release
from scripts.release.workbench_release import render_compose

_COMMIT = "a" * 40
_CURRENT = json.loads((REPOSITORY_ROOT / "release/current.json").read_bytes())
_VERSION = _CURRENT["release_version"]
_TAG = "v" + _VERSION


def _layout(root: Path, role: str, *, arch: str = "amd64", revision: str = _COMMIT) -> str:
    """构造按字节取址的 OCI 测试树，平台清单与配置对象各有自己的摘要。"""
    blobs = root / "blobs/sha256"
    blobs.mkdir(parents=True)

    def blob(raw: bytes, kind: str) -> dict[str, object]:
        digest = hashlib.sha256(raw).hexdigest()
        (blobs / digest).write_bytes(raw)
        return {"digest": "sha256:" + digest, "size": len(raw), "mediaType": "application/vnd.oci.image." + kind}

    module = "scripts.operations.workbench_compose.setup" if role == "setup" else "lyraflock_server.oci.standalone"
    config = blob(json.dumps({
        "architecture": arch, "os": "linux",
        "config": {
            "User": "10001:10001" if role == "workbench" else "",
            "Entrypoint": ["python", "-B", "-m", module],
            "Labels": {"org.opencontainers.image.source": "https://github.com/Xinbo-Liu/LyraFlock",
                       "org.opencontainers.image.version": _VERSION, "org.opencontainers.image.revision": revision,
                       "com.lyraflock.image.role": "workbench" if role == "workbench" else "workbench-setup"},
        },
    }).encode(), "config.v1+json")
    manifest = blob(json.dumps({
        "schemaVersion": 2, "config": config, "layers": [blob(b"offline", "layer.v1.tar")],
    }).encode(), "manifest.v1+json")
    (root / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")
    (root / "index.json").write_text(json.dumps({"schemaVersion": 2, "manifests": [manifest]}), encoding="utf-8")
    return str(manifest["digest"])


def test_installation_guide_only_omits_repository_navigation(tmp_path: Path) -> None:
    """发行入口仅用标准库，实际手册的裁剪结果须与文档同步器一致。"""
    relative = Path("deploy/standalone/README.md")
    source = (REPOSITORY_ROOT / relative).read_bytes().decode()
    expected = strip_markdown_generated_region(relative, source, spec=RESPONSIBILITY_REGION_SPEC)
    assert release.installation_guide() == expected.encode()
    guide = tmp_path / relative
    guide.parent.mkdir(parents=True)
    before = "安装\r\n".encode()
    after = "维护\r\n".encode()
    guide.write_bytes(before + after)
    assert release.installation_guide(tmp_path) == before + after
    start = RESPONSIBILITY_REGION_SPEC.begin_marker.encode()
    end = RESPONSIBILITY_REGION_SPEC.end_marker.encode()
    guide.write_bytes(before + b"\r\n" + start + b"\r\ncontents\r\n" + end + b"\r\n" + after)
    assert release.installation_guide(tmp_path) == before + after
    guide.write_bytes(before + start + b"\n" + after)
    with pytest.raises(ValueError, match="导航"):
        release.installation_guide(tmp_path)


def _frozen_release(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """用同一套发行入口生成测试所需的附件和校验清单。"""
    expected = {role: _layout(tmp_path / "images" / role, role) for role in ("setup", "workbench")}
    files = tmp_path / "files"
    files.mkdir()
    (files / "source.tar.gz").write_bytes(b"source")
    for role in ("workbench", "setup", "postgres"):
        (files / f"{role}.cdx.json").write_text('{"bomFormat":"CycloneDX","components":[{}]}', encoding="utf-8")
    release.freeze(tmp_path, _COMMIT, _TAG, verify=False)
    return files, expected


def test_freeze_verifies_original_outputs_and_excludes_private_data(tmp_path: Path) -> None:
    """构建、待发布和复核消费相同的字节；校验文件不引用自己。"""
    files, expected = _frozen_release(tmp_path)
    release.freeze(tmp_path, _COMMIT, _TAG, verify=True)
    manifest = json.loads((files / "release-manifest.json").read_bytes())
    assert manifest["module_versions"] == _CURRENT["module_versions"]
    assert (files / "maintain.sh").read_bytes() == (REPOSITORY_ROOT / "deploy/standalone/maintain.sh").read_bytes()
    installer = (files / "install.sh").read_bytes()
    assert b"@@" not in installer and _COMMIT.encode() in installer and _TAG.encode() in installer
    for name in ("install.sh", "maintain.sh"):
        assert manifest["files"][name] == hashlib.sha256((files / name).read_bytes()).hexdigest()
    guide = (files / "workbench-guide.md").read_bytes()
    assert guide == release.installation_guide()
    assert manifest["files"]["workbench-guide.md"] == hashlib.sha256(guide).hexdigest()
    assert manifest["support"]["upgrade"] is False
    assert manifest["support"]["restore_requires_same_engine"] is True
    assert manifest["support"]["restore_requires_unchanged_source"] is True
    for role, digest in expected.items():
        item = manifest["images"][role]
        assert item["reference"] == f"ghcr.io/xinbo-liu/lyraflock-{role}@{digest}"
        assert digest != item["config"]
    lines = (files / "SHA256SUMS").read_text(encoding="ascii").splitlines()
    assert {line.split("  ")[1] for line in lines} == {p.name for p in files.iterdir()} - {"SHA256SUMS"}
    compose = yaml.safe_load((files / "compose.yaml").read_bytes())
    services = compose["services"]
    assert all("@sha256:" in service["image"] and service["pull_policy"] == "missing"
               for service in services.values())
    services["web"]["ports"] = [{"host_ip": "127.0.0.1", "published": "8443", "target": 8443}]
    release.check_compose(compose, manifest)
    services["web"]["security_opt"] = ["no-new-privileges=false"]
    with pytest.raises(ValueError, match="web"):
        release.check_compose(compose, manifest)
    services["web"]["security_opt"] = ["no-new-privileges=true"]
    services["maintenance"]["privileged"] = True
    with pytest.raises(ValueError, match="maintenance"):
        release.check_compose(compose, manifest)
    (files / "private.env").write_bytes(b"unexpected")
    with pytest.raises(ValueError, match="未登记"):
        release.freeze(tmp_path, _COMMIT, _TAG, verify=True)
    (files / "private.env").unlink()
    for name in ("compose.yaml", "install.sh"):
        original = (files / name).read_bytes()
        (files / name).write_bytes(b"changed")
        with pytest.raises(ValueError, match=re.escape(name)):
            release.freeze(tmp_path, _COMMIT, _TAG, verify=True)
        (files / name).write_bytes(original)


@pytest.mark.skipif(sys.platform != "linux", reason="安装命令使用 Linux Bash 与 GNU sha256sum")
def test_release_command_verifies_the_download_before_running_it(tmp_path: Path) -> None:
    """只渲染发布说明，用替身下载验证失败、内容损坏、交互输入和临时文件清理。"""
    draft = (REPOSITORY_ROOT / "scripts/release/workbench_draft.sh").read_text(encoding="utf-8")
    render, _ = draft.split("\nrelease=$(gh api", 1)
    payload = b'printf "%s\\n" "$#" > called\ncat >> called\n'
    digest = hashlib.sha256(payload).hexdigest()
    checksums = tmp_path / "SHA256SUMS"
    checksums.write_text(f'{"0" * 64}  maintain.sh\n{digest}  install.sh\n', encoding="ascii")
    env = {"repo": release.REPOSITORY, "tag": _TAG, "commit": _COMMIT, "files": str(tmp_path),
           "CHECKSUMS": hashlib.sha256(checksums.read_bytes()).hexdigest()}
    notes = subprocess.run(["bash", "-euc", render + '\nprintf "%s" "$notes"'], env=env, capture_output=True,
                           text=True, check=True, timeout=10).stdout
    command, = re.findall(r"```bash\n([^\n]+)\n```", notes)
    assert f"https://github.com/{release.REPOSITORY}/releases/download/{_TAG}/install.sh" in command
    assert _COMMIT not in command and command.count(_TAG) == 1
    scratch = tmp_path / "temporary files"
    scratch.mkdir()
    download = """curl() {
        while (( $# )); do
            if [[ $1 == -o ]]; then cp payload "$2" && return "$status"; fi
            shift
        done
        return 2
    }
    """
    for status, content in (("22", payload), ("0", payload[:-1]), ("0", payload + b"# changed\n"), ("0", payload)):
        (tmp_path / "payload").write_bytes(content)
        result = subprocess.run(["bash", "-c", download + command], cwd=tmp_path, input=b"terminal\n",
                                env={"TMPDIR": str(scratch), "status": status}, capture_output=True, timeout=10)
        assert not list(scratch.iterdir())
        if status == "0" and content == payload:
            assert result.returncode == 0, result.stderr
            assert (tmp_path / "called").read_text(encoding="ascii").splitlines() == ["0", "terminal"]
        else:
            assert result.returncode != 0 and not (tmp_path / "called").exists()


@pytest.mark.skipif(sys.platform != "linux", reason="安装脚本需要 Linux 伪终端和 GNU 工具")
@pytest.mark.parametrize(("fault", "reason"), [
    ("signature", "来源验证"), ("checksum", "maintain.sh"), ("port", "8443"), ("container", "已有容器"),
    ("existing", "空目录"), ("hidden", "空目录"), ("remote", "本机 Docker"), ("project", "项目名"),
])
def test_installer_stops_before_creating_resources(tmp_path: Path, fault: str, reason: str) -> None:
    """执行发行脚本和实际摘要核验。外部调用只模拟到冲突检查，记录任何越界的 Docker 命令。"""
    files, _ = _frozen_release(tmp_path)
    target = tmp_path / "install here"
    target.mkdir()
    if fault in {"existing", "hidden"}:
        (target / ("compose.yaml" if fault == "existing" else ".env")).write_bytes(b"preserve")
    before = {path: path.read_bytes() for path in target.iterdir()}
    (files / "SHA256SUMS.jsonl").write_bytes(b"{}")
    if fault == "checksum":
        (files / "maintain.sh").write_bytes(b"changed")
    shell = r"""
    uname() { echo 'Linux x86_64'; }
    curl() {
        local url=${!#}
        while [[ $1 != -o ]]; do shift; done
        cp -- "$files/${url##*/}" "$2"
    }
    gh() {
        if [[ $1 == --version ]]; then echo 'gh version 2.102.0'; return; fi
        printf '%s\n' "$@" > "$files/verification"
        [[ $fault != signature ]]
    }
    docker() {
        if [[ $1 == context ]]; then
            if [[ $fault == remote ]]; then echo ssh://example.invalid; else echo unix:///test.sock; fi
            return
        fi
        [[ $DOCKER_HOST == unix:///test.sock && ! -v DOCKER_CONTEXT ]] || return 1
        case "$*" in
            "info "*) echo linux/amd64 ;;
            "compose version") ;;
            "compose config --format json") cat .env ;;
            "ps -q") ;;
            "ps -aq --filter label=com.docker.compose.project=lyraflock-"*) echo stopped ;;
            *) echo "$*" >> "$files/unexpected"; return 1 ;;
        esac
    }
    jq() {
        if [[ $2 == .name ]]; then
            if [[ $fault == project ]]; then echo different; else sed -n 's/^COMPOSE_PROJECT_NAME=//p'; fi
        fi
    }
    ss() { if [[ $fault == port ]]; then echo LISTEN; fi; }
    source "$0"
    """
    master, terminal = os.openpty()
    try:
        result = subprocess.run(["bash", "-c", shell, files / "install.sh"],
                                stdin=terminal, stdout=terminal, stderr=subprocess.PIPE, encoding="utf-8",
                                env={"files": str(files), "fault": fault, "DOCKER_CONTEXT": "local"},
                                cwd=target, timeout=10)
    finally:
        os.close(terminal)
        os.close(master)
    assert result.returncode != 0 and reason in result.stderr, result.stderr
    assert not (files / "unexpected").exists()
    assert {path: path.read_bytes() for path in target.iterdir()} == before
    if fault in {"existing", "hidden", "remote"}:
        assert not (files / "verification").exists()
        return
    args = (files / "verification").read_text(encoding="utf-8").splitlines()
    assert args[:2] == ["attestation", "verify"]
    assert Path(args[2]).name == "SHA256SUMS" and "--deny-self-hosted-runners" in args
    assert args[args.index("--bundle") + 1] == args[2] + ".jsonl"
    assert args[args.index("--repo") + 1] == release.REPOSITORY
    assert args[args.index("--signer-workflow") + 1] == f"{release.REPOSITORY}/.github/workflows/release-workbench.yml"
    assert args[args.index("--source-ref") + 1] == "refs/tags/" + _TAG
    assert args[args.index("--source-digest") + 1] == _COMMIT


@pytest.mark.parametrize("change", ["platform", "revision", "layer", "tag"])
def test_conflicting_release_input_is_rejected(tmp_path: Path, change: str) -> None:
    """错架构、旧提交、层损坏及错误产品标签均不能进入分发。"""
    root = tmp_path / "images/setup"
    _layout(root, "setup", arch="arm64" if change == "platform" else "amd64",
            revision="b" * 40 if change == "revision" else _COMMIT)
    if change == "layer":
        (root / "blobs/sha256" / hashlib.sha256(b"offline").hexdigest()).write_bytes(b"damaged")
    with pytest.raises(ValueError):
        release.freeze(tmp_path, _COMMIT, _TAG + "-wrong" if change == "tag" else _TAG, verify=False)


@pytest.mark.parametrize("change", ["layout", "descriptor", "config", "layer", "external"])
def test_invalid_oci_envelope_is_rejected_even_with_matching_digests(tmp_path: Path, change: str) -> None:
    """字节与摘要匹配时仍拒绝错误布局、架构和不符合 OCI 合同的媒体类型。"""
    digest = _layout(tmp_path, "setup")
    index = json.loads((tmp_path / "index.json").read_bytes())
    descriptor = index["manifests"][0]
    if change == "layout":
        (tmp_path / "oci-layout").write_text("{}", encoding="utf-8")
    elif change == "descriptor":
        descriptor["platform"] = {"os": "linux", "architecture": "arm64"}
    else:
        blobs = tmp_path / "blobs/sha256"
        manifest = json.loads((blobs / digest[7:]).read_bytes())
        if change == "external":
            manifest["config"]["urls"] = ["https://example.invalid/untrusted"]
        else:
            target = manifest["config"] if change == "config" else manifest["layers"][0]
            target["mediaType"] = "text/plain"
        raw = json.dumps(manifest).encode()
        updated = hashlib.sha256(raw).hexdigest()
        (blobs / updated).write_bytes(raw)
        descriptor.update(size=len(raw), digest="sha256:" + updated)
    (tmp_path / "index.json").write_text(json.dumps(index), encoding="utf-8")
    with pytest.raises(ValueError):
        release.inspect_image(tmp_path, "setup", _COMMIT, _VERSION)


@pytest.mark.parametrize("reference", [
    "lyraflock-workbench:latest", "ghcr.io/xinbo-liu/lyraflock-assets@sha256:" + "d" * 64,
    "ghcr.io/xinbo-liu/lyraflock-setup@sha256:" + "d" * 64,
])
def test_public_compose_rejects_mutable_or_wrong_repository(reference: str) -> None:
    with pytest.raises(ValueError):
        render_compose(REPOSITORY_ROOT, {"workbench": reference}, public=True)


def test_frontend_release_prepares_the_backend_before_openapi_validation() -> None:
    """同一组锁定资产必须同时覆盖前端、OpenAPI 和仓库供应链校验。"""
    script = (REPOSITORY_ROOT / "scripts/release/workbench_ci.sh").read_text(encoding="utf-8")
    selection = script.split("local frontend=(", 1)[1].split(")", 1)[0]
    modules = selected_modules(REPOSITORY_ROOT, re.findall(r"--module ([^ ]+)", selection), "linux/amd64")
    assert {"backend/development", "frontend/workbench", "toolchain/python", "toolchain/uv",
            "toolchain/uv-build", "toolchain/node", "toolchain/npm", "toolchain/powershell"} <= set(modules)
    assert 'prepare --asset-root "$assets" "${frontend[@]}" --module backend/build --module toolchain/buildx' in script
    assert 'exec --asset-root "$assets" "${frontend[@]}" -- pwsh' in script
    assert '--source-group "backend/system-packages=$run/alpine" --allow-download' in script
    assert "PythonPath = $env:UV_PYTHON" in script and 'Groups = @("dev")' in script
    assert "scripts/common/backend_dependencies.ps1" in script
    assert "scripts.release.sync_identity" in script
    assert ".venv/bin/python -B -m scripts.release.workbench_compose_images" in script
    assert (script.index("Initialize-BackendDependencies") < script.index("scripts.release.supply_chain")
            < script.index('"npm", "ci", "--offline"') < script.index('"npm", "run", "build"')
            < script.index("-m scripts.release.workbench_compose_images"))


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("jq"), reason="凭据审查需要 Linux Bash 和 jq")
def test_only_the_verified_postgres_example_key_is_accepted(tmp_path: Path) -> None:
    """扫描器失败、额外命中、错误角色或文件变化均须阻止上传。"""
    script = (REPOSITORY_ROOT / "scripts/release/workbench_ci.sh").read_text(encoding="utf-8")
    scan = script[script.index("scan_secrets()"):script.index("\nbuild()")]
    shell = scan + """
run=$PWD
scan_status=$2
check_status=$3
trivy() { return "$scan_status"; }
docker() { grep -Eq '^[a-f0-9]{64}  /etc/ssl/private/ssl-cert-snakeoil.key$' && return "$check_status"; }
scan_secrets "$1" pinned-image
"""
    key = "/etc/ssl/private/ssl-cert-snakeoil.key"
    match = {"Target": key, "Secrets": [{"RuleID": "private-key", "Match": "private-value"}]}
    for role, findings, status, checksum, accepted in (
        ("postgres", [match], 42, 0, True),
        ("postgres", [match, match], 42, 0, False),
        ("postgres", [{**match, "Target": "/other.key"}], 42, 0, False),
        ("postgres", [{**match, "Secrets": [{"RuleID": "other"}]}], 42, 0, False),
        ("postgres", [match], 42, 1, False),
        ("postgres", [match], 1, 0, False),
        ("workbench", [match], 42, 0, False),
        ("setup", [], 0, 0, True),
    ):
        (tmp_path / f"{role}.secrets").write_text(json.dumps({"Results": findings}), encoding="utf-8")
        result = subprocess.run(["bash", "-euc", shell, "scan", role, str(status), str(checksum)],
                                cwd=tmp_path, capture_output=True, timeout=10)
        assert (result.returncode == 0) == accepted
        assert b"private-value" not in result.stdout + result.stderr


def test_publication_has_distinct_permissions_and_no_rebuild() -> None:
    """下载、仓库写入、签名与正式公开分别在不同权限的托管任务中完成。"""
    workflow: dict[str, Any] = yaml.safe_load(
        (REPOSITORY_ROOT / ".github/workflows/release-workbench.yml").read_bytes()
    )
    jobs = workflow["jobs"]
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in jobs["build"] and "permissions" not in jobs["public-check"]
    assert jobs["registry"]["permissions"]["packages"] == "write"
    assert "github.ref_protected" in jobs["registry"]["if"] and "inputs.publish" in jobs["registry"]["if"]
    assert jobs["verify"]["permissions"]["attestations"] == "write"
    assert jobs["publish"]["permissions"]["contents"] == "write"
    assert jobs["publish"]["environment"] == "workbench-release"
    assert "verify" in jobs["publish"]["needs"] and "publish" in jobs["public-check"]["needs"]
    script = (REPOSITORY_ROOT / "scripts/release/workbench_ci.sh").read_text(encoding="utf-8")
    assert script.count("-m scripts.release.workbench_compose_images") == 1
    assert "materials verify" in script and "cp --from-oci-layout" in script
    assert script.index("sum=$(materials freeze)") < script.index("    check_compose") < script.index("registry()")
    assert "application/vnd.oci.image.index.v1+json" in script
    assert "application/vnd.docker.distribution.manifest.list.v2+json" in script
    preflight, upload = script.split("missing[$role]=true", 1)
    assert "cp --from-oci-layout" not in preflight
    assert upload.index("for role in workbench setup") < upload.index("cp --from-oci-layout")
    assert "--source-digest" in script and "--signer-workflow" in script
    assert '"$ACCEPTED" == "$CHECKSUMS"' in script
    draft = (REPOSITORY_ROOT / "scripts/release/workbench_draft.sh").read_text(encoding="utf-8")
    assert "/blob/$commit/release/README.md#download-workbench" in draft
    assert '<a id="download-workbench">' in (REPOSITORY_ROOT / "release/README.md").read_text(encoding="utf-8")
    assert draft.index('cmp - "$file"') < draft.index('verify_signature') < draft.index('draft=false')
    assert "make_latest=false" in draft
    assert '[[ "$tag" =~ b[1-9][0-9]*$ ]]' in draft
