"""单机容器构建输入、双目标和离线边界。"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agent_contracts.foundation.strict_json import canonical_json_bytes
from scripts.assets.groups import AssetFile
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.release import workbench_compose_images as images
from scripts.release.supply_chain import parse_dockerfile_instructions

_REVISION = "a" * 40


def _frontend(root: Path) -> None:
    """构建与 Vite 输出布局一致的最小来源清单。"""
    (root / "assets").mkdir(parents=True)
    rows = []
    for name in ("assets/dependency-licenses.txt", "index.html"):
        content = name.encode()
        (root / name).write_bytes(content)
        rows.append({"path": name, "size": len(content), "sha256": "sha256:" + hashlib.sha256(content).hexdigest()})
    body = {"schema_version": 1, "project": "business-workbench", "source_commit": _REVISION,
            "source_dirty": False, "files": rows}
    digest = "sha256:" + hashlib.sha256(canonical_json_bytes(body)).hexdigest()
    (root / "frontend-build-manifest.json").write_bytes(canonical_json_bytes({**body, "artifact_digest": digest}))


def test_build_stages_only_required_scripts_and_cleans_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """实际遍历入口、检查静态文件；用替身观察两次交给 Docker 的隔离目录。"""
    frontend = tmp_path / "dist"
    _frontend(frontend)
    output = tmp_path / "compose.yaml"
    commands: list[list[str]] = []
    monkeypatch.setattr(images, "source_identity", lambda *_args, **_kwargs: _REVISION)
    monkeypatch.setattr(images, "prepare_backend_dependency_context", lambda root, assets, output: output.mkdir())

    def build(command: list[str], *, check: bool) -> None:
        assert not output.exists()
        assert check and command[:3] == ["docker", "buildx", "build"]
        assert "--load" in command and "--push" not in command
        assert command[command.index("--network") + 1] == "none"
        assert command[command.index("--platform") + 1] == "linux/amd64"
        assert f"SOURCE_COMMIT={_REVISION}" in command
        contexts = dict(command[i + 1].split("=", 1) for i, word in enumerate(command) if word == "--build-context")
        assert (Path(contexts["workbench-frontend"]) / "site/index.html").read_bytes() == b"index.html"
        scripts = Path(contexts["setup-scripts"]) / "scripts"
        for name in ("workbench_compose/setup", "workbench_compose/database", "storage_generation/service",
                     "runtime/application_postgres_roles", "workbench/files", "workbench_compose/volumes"):
            assert (scripts / f"operations/{name}.py").is_file()
        assert not (scripts / "operations/workbench/instance.py").exists()
        assert not (scripts / "operations/runtime/application_postgres.py").exists()
        assert not (scripts / "release").exists()
        commands.append(command)

    monkeypatch.setattr(subprocess, "run", build)
    args = ["--asset-root", str(tmp_path), "--tag", "test", "--frontend-artifact", str(frontend),
            "--compose-output", str(output)]
    assert images.main(args) == 0
    assert [(cmd[cmd.index("--target") + 1], cmd[cmd.index("--tag") + 1]) for cmd in commands] == [
        ("setup", "lyraflock-setup:test"), ("workbench", "lyraflock-workbench:test"),
    ]
    assert not (tmp_path / "tmp").exists()
    manifest = output.read_bytes()
    assert b"@@" not in manifest
    lock = json.loads((REPOSITORY_ROOT / "release/supply-chain.lock.json").read_bytes())
    postgres = lock["container_images"]["application_postgres"]
    services = yaml.safe_load(manifest)["services"]
    assert {name: service["image"] for name, service in services.items()} == {
        "prepare": "lyraflock-setup:test", "setup": "lyraflock-setup:test",
        "web": "lyraflock-workbench:test", "db": postgres, "maintenance": "lyraflock-setup:test",
    }
    assert services["prepare"]["network_mode"] == "none"
    assert services["maintenance"]["network_mode"] == "none"
    assert services["maintenance"]["profiles"] == ["admin"]
    assert services["maintenance"]["environment"]["LYFK_OFFLINE"] == "1"
    assert services["db"]["depends_on"]["prepare"]["condition"] == "service_completed_successfully"
    assert "ports" not in services["db"]
    assert services["setup"]["profiles"] == ["admin"]
    assert services["web"]["ports"] == ["127.0.0.1:${LYFK_PORT:-8443}:8443"]
    for service in services.values():
        assert service["pull_policy"] == "never" and "build" not in service
        assert all(mount["type"] == "volume" for mount in service["volumes"])
    assert images.main(args) == 1
    assert output.read_bytes() == manifest and len(commands) == 2


def test_oci_export_uses_locked_inputs_once_per_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """发行构建只导出 OCI，不推送、加载或接受本地替代镜像。"""
    frontend = tmp_path / "dist"
    _frontend(frontend)
    output = tmp_path / "images"
    args = ["--asset-root", str(tmp_path), "--frontend-artifact", str(frontend), "--tag", "v1.0.0",
            "--source-commit", _REVISION, "--oci-output", str(output), "--builder", "release"]
    commands: list[list[str]] = []
    monkeypatch.setattr(images, "source_identity", lambda *_args, **_kwargs: _REVISION)
    monkeypatch.setattr(images, "prepare_backend_dependency_context", lambda root, assets, target: target.mkdir())
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kwargs: commands.append(cmd))
    assert images.main([*args, "--postgres-image", "local-db:dev"]) == 1
    assert not output.exists() and not commands
    assert images.main(args) == 0
    assert images.main(args) == 1
    lock = json.loads((REPOSITORY_ROOT / "release/supply-chain.lock.json").read_bytes())
    for cmd, role in zip(commands, ["setup", "workbench"], strict=True):
        assert "--load" not in cmd and "--push" not in cmd
        assert cmd[cmd.index("--builder") + 1] == "release"
        assert cmd[cmd.index("--target") + 1] == role
        assert cmd[cmd.index("--output") + 1] == f"type=oci,tar=false,dest={output / role}"
        assert f"POSTGRES_BASE_IMAGE={lock['container_images']['application_postgres']}" in cmd
        assert "org.opencontainers.image.source=https://github.com/Xinbo-Liu/LyraFlock" in cmd


def test_compose_local_database_and_output_collision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """自备数据库镜像同样查验标签，双目标未完成或他人抢先写入时不发布。"""
    frontend = tmp_path / "dist"
    _frontend(frontend)
    output = tmp_path / "compose.yaml"
    args = ["--asset-root", str(tmp_path), "--tag", "dev", "--postgres-image", "local-db:verified",
            "--frontend-artifact", str(frontend), "--compose-output", str(output)]
    monkeypatch.setattr(images, "source_identity", lambda *_args, **_kwargs: _REVISION)
    monkeypatch.setattr(images, "prepare_backend_dependency_context", lambda root, assets, target: target.mkdir())
    state = "fail"
    inspected = []

    def run(command: list[str], **_kwargs: object) -> SimpleNamespace:
        if command[1] == "image":
            inspected.append(command[-1])
            return SimpleNamespace(stdout=json.dumps({
                "Os": "linux", "Architecture": "amd64", "Id": "sha256:" + "3" * 64, "RepoDigests": [],
            }))
        assert "POSTGRES_BASE_IMAGE=local-db:verified" in command
        if command[command.index("--target") + 1] == "workbench":
            if state == "fail":
                raise subprocess.CalledProcessError(1, command)
            if state == "collision":
                output.write_bytes(b"keep")
        return SimpleNamespace()

    monkeypatch.setattr(subprocess, "run", run)
    assert images.main(args) == 1 and not output.exists()
    state = "collision"
    assert images.main(args) == 1 and output.read_bytes() == b"keep"
    state = "success"
    second = tmp_path / "second.yaml"
    assert images.main([*args[:-1], str(second)]) == 0
    assert inspected == ["local-db:verified"] * 3
    template = (REPOSITORY_ROOT / "deploy/standalone/compose.template.yaml").read_bytes()
    assert second.read_bytes() == (template.replace(b"@@WEB@@", b"lyraflock-workbench:dev")
                                   .replace(b"@@SETUP@@", b"lyraflock-setup:dev")
                                   .replace(b"@@POSTGRES@@", b"local-db:verified"))
    assert not (tmp_path / "tmp").exists()


def test_invalid_inputs_stop_before_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """源码与前端不一致、额外文件或标签非法时均不得消费 Docker。"""
    frontend = tmp_path / "dist"
    _frontend(frontend)
    monkeypatch.setattr(images, "source_identity", lambda *_args, **_kwargs: _REVISION)
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: pytest.fail("意外执行外部命令"))
    args = ["--asset-root", str(tmp_path), "--frontend-artifact", str(frontend)]
    assert images.main([*args, "--tag", "a/b"]) == 1
    assert images.main([*args, "--tag", "test", "--source-commit", "b" * 40]) == 1
    (frontend / "extra.txt").write_bytes(b"extra")
    assert images.main([*args, "--tag", "test"]) == 1
    assert not (tmp_path / "tmp").exists()


def test_mirror_requires_original_digest_and_local_image_checks_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """镜像站保留上游摘要；本地同名的不同架构或摘要均拒绝。"""
    args = argparse.Namespace(python_base=None, uv_base=None, postgres_image=None, builder=None, offline_bases=False)
    command = images._base_arguments(REPOSITORY_ROOT, REPOSITORY_ROOT, args)
    digest = command[1].split("@")[1]
    assert command[-1].startswith("POSTGRES_BASE_IMAGE=postgres@sha256:")
    args.python_base = f"mirror.example/python@{digest}"
    assert f"PYTHON_BASE_IMAGE={args.python_base}" in images._base_arguments(REPOSITORY_ROOT, REPOSITORY_ROOT, args)
    args.python_base = "mirror.example/python@sha256:" + "d" * 64
    with pytest.raises(ValueError, match="供应链锁"):
        images._base_arguments(REPOSITORY_ROOT, REPOSITORY_ROOT, args)
    args.python_base = "offline:python"
    metadata = {"Os": "linux", "Architecture": "amd64", "Id": "sha256:" + "1" * 64, "RepoDigests": []}

    def inspect(command: list[str], *, stdout: int, check: bool) -> SimpleNamespace:
        assert command[:3] == ["docker", "image", "inspect"] and command[-1] == "offline:python"
        assert stdout == subprocess.PIPE and check
        return SimpleNamespace(stdout=json.dumps(metadata))

    monkeypatch.setattr(subprocess, "run", inspect)
    assert "PYTHON_BASE_IMAGE=offline:python" in images._base_arguments(REPOSITORY_ROOT, REPOSITORY_ROOT, args)
    metadata["RepoDigests"] = ["python@sha256:" + "e" * 64]
    with pytest.raises(ValueError, match="供应链锁"):
        images._base_arguments(REPOSITORY_ROOT, REPOSITORY_ROOT, args)
    metadata["Architecture"] = "arm64"
    with pytest.raises(ValueError, match="平台"):
        images._base_arguments(REPOSITORY_ROOT, REPOSITORY_ROOT, args)


def test_flat_wheels_ignore_unselected_inputs_and_reject_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """平铺目录可以共用，但只向 BuildKit 提供锁定的单机 wheel。"""
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    wheel = wheels / "example.whl"
    wheel.write_bytes(b"wheel")
    (wheels / "unrelated.whl").write_bytes(b"foreign")
    item = AssetFile(wheel.name, hashlib.sha256(wheel.read_bytes()).hexdigest(), maximum_bytes=5)

    def plan(_root: Path, *, platform: str, modules: tuple[str, ...],
             catalog: dict[str, dict[str, dict[str, object]]]) -> list[SimpleNamespace]:
        assert platform == "linux/amd64" and modules == ("backend/build", "backend/build-system")
        assert not catalog["modules"]["backend/build"].get("extras")
        return [SimpleNamespace(files=(item,))]

    monkeypatch.setattr(images, "plan_groups", plan)
    monkeypatch.setattr(images, "enable_planner_dependencies", lambda *_args: nullcontext())
    monkeypatch.setattr(images, "system_package_context", lambda *_args, **_kwargs: {})
    images._stage_wheels(REPOSITORY_ROOT, tmp_path, wheels, tmp_path / "staged")
    assert [p.name for p in (tmp_path / "staged/wheels").iterdir()] == [wheel.name]
    wheel.write_bytes(b"other")
    with pytest.raises(ValueError, match="example.whl"):
        images._stage_wheels(REPOSITORY_ROOT, tmp_path, wheels, tmp_path / "rejected")


def test_setup_and_web_do_not_share_scripts_or_assets() -> None:
    """Web 只有非特权入口与静态资产，脚本、守卫及首装能力只在初始化目标中。"""
    text = (REPOSITORY_ROOT / "deploy/workbench-compose.Dockerfile").read_text(encoding="utf-8")
    instructions = parse_dockerfile_instructions(text)
    assert all("--network=none" in op.arguments for op in instructions if op.keyword == "RUN")
    assert "--require-hashes" in text and "knowledge-base-import-build" not in text
    entries = {op.stage_alias: json.loads(op.arguments) for op in instructions if op.keyword == "ENTRYPOINT"}
    assert entries == {
        "setup": ["python", "-B", "-m", "scripts.operations.workbench_compose.setup"],
        "workbench": ["python", "-B", "-m", "lyraflock_server.oci.standalone"],
    }
    copies = [op for op in instructions if op.keyword == "COPY"]
    assert {op.stage_alias for op in copies if "/app/scripts" in op.arguments} == {"setup"}
    assert {op.stage_alias for op in copies if "/app/guard.sh" in op.arguments} == {"setup"}
    assert {op.stage_alias for op in copies if "/app/workbench-site" in op.arguments} == {"workbench"}
    assert any(op.keyword == "USER" and op.stage_alias == "workbench" and op.arguments == "10001:10001"
               for op in instructions)
