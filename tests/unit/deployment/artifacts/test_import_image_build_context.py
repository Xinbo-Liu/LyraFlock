"""资料处理镜像构建上下文只消费冻结候选中真实存在的 owner。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_contracts.release_identity import APPLICATION_VERSION
from deploy.knowledge_base import verify_docling_build_inputs as docling_input_verifier
from deploy.knowledge_base import verify_project_build_inputs as project_input_verifier
from deploy.knowledge_base.verify_docling_build_inputs import (
    _MODEL_FIELDS,
    BuildInputError,
    _load_inventory,
)
from knowledge_base.domain.foundation.version import selected_knowledge_base_contract_version_v1
from scripts.knowledge_base import generate_import_image_build_context as module
from scripts.knowledge_base._build_input_primitives import canonical_json_bytes
from scripts.knowledge_base.import_worker_image_build_inputs import (
    ImportWorkerImageBuildInputsError,
    ImportWorkerImageBuildInputsV1,
    LockedFileV1,
    read_import_worker_image_build_inputs_v1,
)

_REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
_SELECTED_VERSION = selected_knowledge_base_contract_version_v1()
_VERSION_ROOT = _REPOSITORY_ROOT / "docs/knowledge_base/contract"
_CANDIDATE = _VERSION_ROOT / "candidate-lock.json"
_VERSION_MANIFEST = _VERSION_ROOT / "SHA256SUMS.txt"


@pytest.fixture
def _runtime_tools_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    """为完整上下文构建提供运行工具字节；OCI 完整性由独立工具用例验收。"""

    monkeypatch.setattr(
        module, "read_runtime_tool_files_v1",
        lambda _root, locked: {target: b"fixture runtime tool" for _source, target in locked.files},
    )
    monkeypatch.setattr(module, "system_package_context", _system_package_fixture)


def _system_package_fixture(
    _source: Path, _inputs: Path, destination: Path | None, *, profile: str,
) -> dict[str, str]:
    """只提供系统原件边界的稳定字节；原锁校验由系统包用例覆盖。"""
    assert profile == "debian"
    payload = b"fixture system package"
    if destination is not None:
        _write(destination / "frozen.pkg", payload)
    return {"frozen.pkg": "sha256:" + hashlib.sha256(payload).hexdigest()}


def _write(path: Path, payload: bytes = b"fixture") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def _git(root: Path, *arguments: str, commit_epoch: int | None = None) -> str:
    """操作本例临时仓库，不消费调用者的 Git 重定向、签名或 hook 配置。"""
    environment = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    if commit_epoch is not None:
        environment["GIT_COMMITTER_DATE"] = f"{commit_epoch} +0000"
    return subprocess.run(
        ("git", "-C", str(root), *arguments), env=environment, check=True,
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    ).stdout.strip()


def _export_test_snapshot(source_root: Path, _revision: str, destination: Path) -> None:
    """只复制生成器用例实际读取的已提交输入，模拟不可变 revision 快照。"""

    locked = read_import_worker_image_build_inputs_v1(
        candidate_lock=_CANDIDATE,
        version_manifest=_VERSION_MANIFEST,
    )
    paths = {
        "pyproject.toml",
        "release/current.json",
        "uv.lock",
        locked.project.containerfile_path,
        locked.parser.containerfile_path,
        *module._BUILD_SUPPORT_PATHS,  # noqa: SLF001
    }
    for relative in paths:
        _write(destination / relative, (source_root / relative).read_bytes())


def test_release_selected_contract_projects_only_two_build_bindings_and_upstream_scanner() -> None:
    """成功样本读取发布选定冻结合同，禁止测试发明候选字段。"""

    locked = read_import_worker_image_build_inputs_v1(
        candidate_lock=_CANDIDATE,
        version_manifest=_VERSION_MANIFEST,
    )

    assert locked.project.binding_id == "knowledge-project-service-image-digest"
    assert locked.parser.binding_id == "docling-worker-image-digest"
    assert locked.scanner.component_id == "clamav-malware-scanner-1.5.4"
    assert locked.scanner.protocol_id == "stage_clamd_unix_fdpass_v1"
    assert locked.scanner.image_reference == "clamav/clamav:1.5.4_base"
    assert locked.project.required_evidence_fields == (
        "base_image_linux_amd64_manifest_digest",
        "containerfile_sha256",
        "dependency_lock_digest",
        "final_linux_amd64_manifest_digest",
        "final_oci_index_digest",
        "source_commit",
        "source_inventory_digest",
    )
    assert len(locked.parser.model_files) == 5


@pytest.mark.parametrize(
    "relative", (".", r"..\outside", r"C:\outside", "C:/outside", "model/\x00config", "model/\nconfig"),
)
def test_candidate_rejects_noncanonical_build_paths(tmp_path: Path, relative: str) -> None:
    """已绑定摘要的真实候选仍拒绝根目录、Windows 逃逸和控制字符路径。"""
    document = json.loads(_CANDIDATE.read_bytes())
    build = document["derived_bindings"]["knowledge-project-service-image-digest"]["build_inputs"]
    build["containerfile_path"] = relative
    candidate = tmp_path / "candidate-lock.json"
    candidate.write_bytes(canonical_json_bytes(document))
    manifest = tmp_path / "SHA256SUMS.txt"
    manifest.write_text(
        hashlib.sha256(candidate.read_bytes()).hexdigest() + "  candidate-lock.json\n", encoding="ascii",
    )

    with pytest.raises(ImportWorkerImageBuildInputsError, match="project containerfile_invalid"):
        read_import_worker_image_build_inputs_v1(candidate_lock=candidate, version_manifest=manifest)


def test_docling_build_verifier_accepts_the_generated_model_inventory_contract(tmp_path: Path) -> None:
    """构建校验器与上下文生成器共享两字段模型成员合同。"""

    inventory = tmp_path / "model-inventory.json"
    inventory.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "file_count": 1,
                "files": [{"relative_path": "model/config.json", "sha256": "a" * 64}],
            }
        ),
        encoding="utf-8",
    )
    rows = _load_inventory(
        inventory,
        collection_field="files",
        count_field="file_count",
        row_fields=_MODEL_FIELDS,
    )
    assert rows == ({"relative_path": "model/config.json", "sha256": "a" * 64},)

    document = json.loads(inventory.read_text(encoding="utf-8"))
    document["files"][0]["size_bytes"] = 1
    inventory.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(BuildInputError, match="row_invalid"):
        _load_inventory(
            inventory,
            collection_field="files",
            count_field="file_count",
            row_fields=_MODEL_FIELDS,
        )


@pytest.mark.skipif(os.name != "posix", reason="需要真实符号链接验证 Linux 镜像输入身份")
def test_docling_build_verifier_rejects_unlisted_directory_symlink(tmp_path: Path) -> None:
    """目录链接不能作为无须列入模型清单的普通父目录被跳过。"""

    root = tmp_path / "models"
    model = root / "config.json"
    _write(model)
    rows = ({"relative_path": model.name, "sha256": hashlib.sha256(model.read_bytes()).hexdigest()},)
    outside = tmp_path / "outside"
    _write(outside / "unlisted.json")
    (root / "unlisted-directory").symlink_to(outside, target_is_directory=True)

    with pytest.raises(BuildInputError, match="docling_build_input_identity_invalid"):
        docling_input_verifier._verify_tree(root, rows, path_field="relative_path", require_wheel=False)


@pytest.mark.skipif(os.name != "posix", reason="需要真实 POSIX 链接和权限验证清理边界")
def test_build_context_cleanup_preserves_external_link_targets(tmp_path: Path) -> None:
    """清理可删除冻结成员与链接，但不改变树外文件、硬链接和目录的权限。"""

    outside = tmp_path / "outside"
    external_file = outside / "evidence"
    _write(external_file)
    external_file.chmod(0o644)
    outside.chmod(0o755)
    root = tmp_path / "owned"
    frozen = root / "frozen" / "member"
    _write(frozen)
    frozen.chmod(0o444)
    frozen.parent.chmod(0o555)
    (root / "file-link").symlink_to(external_file)
    (root / "directory-link").symlink_to(outside, target_is_directory=True)
    os.link(external_file, root / "hardlink")

    module._remove_owned_output_root(root)

    assert not root.exists()
    assert external_file.read_bytes() == b"fixture"
    assert stat.S_IMODE(external_file.stat().st_mode) == 0o644
    assert stat.S_IMODE(outside.stat().st_mode) == 0o755

    root.symlink_to(outside, target_is_directory=True)
    module._remove_owned_output_root(root)
    assert root.is_symlink()
    assert stat.S_IMODE(external_file.stat().st_mode) == 0o644
    assert stat.S_IMODE(outside.stat().st_mode) == 0o755


def test_build_context_cleanup_does_not_enumerate_reparse_directories(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模拟 reparse 目录属性，验证枚举前拒绝；不替代 Windows junction 实机验证。"""

    root = tmp_path / "owned"
    reparse = root / "junction"
    _write(reparse / "external-member")
    original_lstat = os.lstat
    original_scandir = os.scandir
    original_listdir = os.listdir
    removed: list[tuple[Path, bool]] = []

    def lstat(path: Path) -> os.stat_result | SimpleNamespace:
        """在真实目录身份上注入 Windows reparse 标记。"""
        identity = original_lstat(path)
        if Path(path) == reparse:
            return SimpleNamespace(st_mode=identity.st_mode, st_file_attributes=0x400)
        return identity

    def scandir(path: Path) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        """保留真实目录扫描，拒绝枚举 reparse 子树。"""
        assert Path(path) != reparse, "清理不能枚举 reparse 目录"
        return original_scandir(path)

    def listdir(path: Path) -> list[str]:
        """对 iterdir 使用的目录列表施加同一边界断言。"""
        assert Path(path) != reparse, "清理不能枚举 reparse 目录"
        return original_listdir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "lstat", lstat)
        patch.setattr(os, "scandir", scandir)
        patch.setattr(os, "listdir", listdir)
        patch.setattr(shutil, "rmtree", lambda path, *, ignore_errors: removed.append((path, ignore_errors)))
        module._remove_owned_output_root(root)

    assert removed == [(root, True)]
    assert (reparse / "external-member").read_bytes() == b"fixture"


@pytest.mark.skipif(os.name != "posix", reason="需要真实目录链接验证冻结边界")
def test_build_context_freeze_rejects_directory_symlink(tmp_path: Path) -> None:
    """冻结前核对目录自身，不通过目录链接修改树外目标权限。"""

    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o755)
    root = tmp_path / "owned"
    root.mkdir()
    (root / "directory-link").symlink_to(outside, target_is_directory=True)

    with pytest.raises(module.BuildContextGenerationError, match="build_context_member_identity_invalid"):
        module._freeze_context_tree(root)
    assert stat.S_IMODE(outside.stat().st_mode) == 0o755


@pytest.mark.parametrize("read_only", [False, True])
def test_docling_source_pool_reads_only_current_locked_wheels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    read_only: bool,
) -> None:
    """构建复制与复用只读都忽略历史 wheel，实际摘要读取不能触及未选中的文件。

    参数:
        tmp_path（Path）表示本节点独占的来源和输出目录。
        monkeypatch（pytest.MonkeyPatch）表示仅记录稳定文件读取边界的调用。
        read_only（bool）表示复用核验或首次复制模式。
    """

    source = tmp_path / "source"
    selected = source / "selected-1.0-py3-none-any.whl"
    _write(selected, b"current locked wheel")
    _write(source / "retired-1.0-py3-none-any.whl", b"unconsumed old wheel")
    digest = hashlib.sha256(selected.read_bytes()).hexdigest()
    locked = (LockedFileV1(selected.name, "sha256:" + digest),)
    reads: list[Path] = []
    original_read = module._sha256
    original_copy = module._copy_stable_regular

    def read(path: Path) -> str:
        assert path == selected
        reads.append(path)
        return original_read(path)

    def copy(path: Path, destination: Path, *, mode: int) -> str:
        assert path == selected
        reads.append(path)
        return original_copy(path, destination, mode=mode)

    monkeypatch.setattr(module, "_sha256", read)
    monkeypatch.setattr(module, "_copy_stable_regular", copy)
    destination = None if read_only else tmp_path / "output"
    assert module._copy_flat_wheelhouse(source, destination, locked=locked) == [
        {"filename": selected.name, "sha256": digest},
    ]
    assert reads == [selected]
    if destination is not None:
        assert tuple(path.name for path in destination.iterdir()) == (selected.name,)
        assert (destination / selected.name).read_bytes() == selected.read_bytes()


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize(
    ("fault", "failure"),
    [
        ("missing", "wheelhouse_required_wheel_missing"),
        ("corrupt", "wheelhouse_identity_mismatch"),
        ("hardlink", "build_input_identity_invalid"),
    ],
)
def test_docling_source_pool_rejects_missing_or_damaged_selected_wheel(
    tmp_path: Path,
    read_only: bool,
    fault: str,
    failure: str,
) -> None:
    """保留旧来源不能替代缺失、坏摘要或多链接的当前必需 wheel。

    参数:
        tmp_path（Path）表示本节点独占的来源和输出目录。
        read_only（bool）表示复用核验或首次复制模式。
        fault（str）表示缺件、内容损坏或多链接的实际文件状态。
        failure（str）表示必须保留的具体拒绝原因。
    """

    source = tmp_path / "source"
    selected = source / "selected-1.0-py3-none-any.whl"
    original = b"current locked wheel"
    _write(source / "retired-1.0-py3-none-any.whl", original)
    if fault != "missing":
        _write(selected, original if fault == "hardlink" else b"damaged")
    if fault == "hardlink":
        os.link(selected, source / "another-1.0-py3-none-any.whl")
    locked = (LockedFileV1(selected.name, "sha256:" + hashlib.sha256(original).hexdigest()),)
    destination = None if read_only else tmp_path / "output"
    with pytest.raises(module.BuildContextGenerationError, match=failure):
        module._copy_flat_wheelhouse(source, destination, locked=locked)


@pytest.mark.parametrize("variant", ("cpu", "torch_cuda", "torchvision_cuda", "missing_parser"))
def test_docling_build_verifier_installs_digest_verified_slim_wheels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
) -> None:
    """核验摘要后仍须拒绝 GPU 变体和缺少解析器，只有 CPU 闭集可触发离线安装。"""

    wheel_root = tmp_path / "wheels"
    model_root = tmp_path / "models"
    wheel_root.mkdir()
    model_root.mkdir()
    wheel_names = [
        "docling_slim-2.146.0-py3-none-any.whl",
        "torch-2.15.0+cpu-cp312-cp312-manylinux_2_28_x86_64.whl",
        "torchvision-0.29.2+cpu-cp312-cp312-manylinux_2_28_x86_64.whl",
    ]
    if variant == "missing_parser":
        wheel_names.pop(0)
    elif variant in {"torch_cuda", "torchvision_cuda"}:
        index = 1 if variant == "torch_cuda" else 2
        wheel_names[index] = wheel_names[index].replace("+cpu", "+cu130")
    wheels = []
    for name in wheel_names:
        wheel = wheel_root / name
        _write(wheel, name.encode("ascii"))
        wheels.append({"filename": name, "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()})
    model = model_root / "config.json"
    _write(model, b"{}")
    wheel_inventory = tmp_path / "wheel-inventory.json"
    wheel_inventory.write_text(
        json.dumps({"schema_version": 1, "wheel_count": len(wheels), "wheels": wheels}),
        encoding="utf-8",
    )
    model_inventory = tmp_path / "model-inventory.json"
    model_inventory.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "file_count": 1,
                "files": [
                    {
                        "relative_path": model.name,
                        "sha256": hashlib.sha256(model.read_bytes()).hexdigest(),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(docling_input_verifier, "_WHEEL_ROOT", wheel_root)
    monkeypatch.setattr(docling_input_verifier, "_WHEEL_INVENTORY", wheel_inventory)
    monkeypatch.setattr(docling_input_verifier, "_MODEL_ROOT", model_root)
    monkeypatch.setattr(docling_input_verifier, "_MODEL_INVENTORY", model_inventory)
    commands: list[tuple[str, ...]] = []
    compiled_after_install: list[bool] = []
    monkeypatch.setattr(docling_input_verifier, "_precompile_converter_dependencies",
                        lambda: compiled_after_install.append(bool(commands)))

    def run(arguments: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        command = tuple(arguments)
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)

    if variant != "cpu":
        with pytest.raises(docling_input_verifier.BuildInputError, match="docling_required_wheel_missing"):
            docling_input_verifier.main()
        assert commands == []
        assert not compiled_after_install
        return
    assert docling_input_verifier.main() == 0
    assert compiled_after_install == [True]
    assert len(commands) == 1
    assert "--no-compile" in commands[0]
    assert "--no-index" in commands[0]
    assert "--no-deps" in commands[0]
    assert "--use-deprecated" not in commands[0]
    assert tuple(map(os.fspath, sorted(wheel_root.iterdir()))) == commands[0][-3:]


def test_project_build_verifier_installs_locked_dependencies_before_project_wheel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """依赖必须经 requirements 哈希求解，项目 wheel 才能以 no-deps 单独安装。"""

    dependency_root = tmp_path / "dependencies"
    project_root = tmp_path / "project"
    dependency_root.mkdir()
    dependency = dependency_root / "demo_pkg-1.2.3-py3-none-any.whl"
    project = project_root / f"lyraflock-{APPLICATION_VERSION}-py3-none-any.whl"
    _write(dependency, b"dependency")

    def write_inventory(path: Path, wheel: Path) -> None:
        path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "wheel_count": 1,
                    "wheels": [
                        {
                            "filename": wheel.name,
                            "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

    dependency_inventory = tmp_path / "dependency-inventory.json"
    project_inventory = tmp_path / "project-inventory.json"
    write_inventory(dependency_inventory, dependency)
    requirements = tmp_path / "requirements.txt"
    _write(requirements, b"demo-pkg==1.2.3 \\\n    --hash=sha256:" + b"1" * 64 + b"\n")
    monkeypatch.setattr(project_input_verifier, "_DEPENDENCY_ROOT", dependency_root)
    monkeypatch.setattr(project_input_verifier, "_DEPENDENCY_INVENTORY", dependency_inventory)
    monkeypatch.setattr(project_input_verifier, "_DEPENDENCY_REQUIREMENTS", requirements)
    monkeypatch.setattr(project_input_verifier, "_PROJECT_ROOT", project_root)
    monkeypatch.setattr(project_input_verifier, "_PROJECT_INVENTORY", project_inventory)
    monkeypatch.setattr(sys, "argv", ["verify.py", "dependencies-only"])
    commands: list[tuple[str, ...]] = []

    def run(arguments: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        command = tuple(arguments)
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)

    assert project_input_verifier.main() == 0
    assert len(commands) == 1
    # 依赖层无需项目 wheel；项目层只需项目制品，不再提供依赖 wheel 或其安装清单。
    project_root.mkdir()
    _write(project, b"project")
    write_inventory(project_inventory, project)
    dependency.unlink()
    dependency_inventory.unlink()
    requirements.unlink()
    monkeypatch.setattr(sys, "argv", ["verify.py", "runtime-only"])
    assert project_input_verifier.main() == 0
    assert len(commands) == 2
    assert all("--no-compile" in command for command in commands)
    assert "--require-hashes" in commands[0]
    assert commands[0][commands[0].index("-r") + 1] == os.fspath(requirements)
    assert os.fspath(dependency) not in commands[0]
    assert "--no-deps" in commands[1]
    assert commands[1][-1] == os.fspath(project)


def test_missing_real_binding_owners_fail_before_context_creation(tmp_path: Path) -> None:
    """验证缺少真实绑定 owner 时在创建镜像上下文前失败。"""
    candidate = tmp_path / "candidate-lock.json"
    candidate.write_bytes(b"{}")
    manifest = tmp_path / "SHA256SUMS.txt"
    manifest.write_text(
        hashlib.sha256(candidate.read_bytes()).hexdigest() + "  candidate-lock.json\n",
        encoding="ascii",
    )

    with pytest.raises(ImportWorkerImageBuildInputsError, match="derived bindings_invalid"):
        read_import_worker_image_build_inputs_v1(
            candidate_lock=candidate,
            version_manifest=manifest,
        )


@pytest.mark.usefixtures("_runtime_tools_boundary")
def test_generator_builds_project_wheel_twice_from_release_selected_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证生成器只用 release 选定输入两次构建项目 wheel 并比对。"""
    locked = read_import_worker_image_build_inputs_v1(
        candidate_lock=_CANDIDATE,
        version_manifest=_VERSION_MANIFEST,
    )
    wheel_payload = b"one reproducible project wheel"
    build_destinations: list[Path] = []
    monkeypatch.setattr(module, "_require_uv_version_v1", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "require_clean_revision_v1", lambda *_args: ("1" * 40, 1_700_000_000))
    monkeypatch.setattr(
        module,
        "read_project_toolchain_identity_v1",
        lambda **_kwargs: module.ProjectToolchainIdentityV1(  # noqa: SLF001
            python_version="3.12.10",
            target_python_platform="x86_64-manylinux_2_36",
            uv_version="0.11.33",
            uv_binary_sha256="sha256:" + hashlib.sha256(b"fixture").hexdigest(),
        ),
    )
    monkeypatch.setattr(module, "_export_revision_snapshot", _export_test_snapshot)
    monkeypatch.setattr(
        module,
        "_export_locked_project_requirements_v1",
        lambda *_args, **_kwargs: b"dependency==1.0 \\\n    --hash=sha256:" + b"1" * 64 + b"\n",
    )
    monkeypatch.setattr(
        module,
        "_tracked_source_inventory",
        lambda _root, **_kwargs: [{"path": "src/app/__init__.py", "sha256": "sha256:" + "1" * 64}],
    )

    def build_wheel(
        _source: Path,
        *,
        destination: Path,
        uv_binary: Path,
        expected_uv_version: str,
        temporary_root: Path,
        source_date_epoch: int,
    ) -> Path:
        del uv_binary
        assert expected_uv_version == "0.11.33"
        assert temporary_root.parent.name == ".uv-temporary"
        assert source_date_epoch == 1_700_000_000
        build_destinations.append(destination)
        wheel = destination / (f"lyraflock-{APPLICATION_VERSION}-py3-none-any.whl")
        _write(wheel, wheel_payload)
        return wheel

    def copy_wheelhouse(
        _source: Path, destination: Path, *, locked: tuple[LockedFileV1, ...],
    ) -> list[dict[str, str]]:
        destination.mkdir(parents=True, mode=0o700)
        inventory: list[dict[str, str]] = []
        for row in locked:
            path = destination / row.relative_path
            _write(path)
            inventory.append(
                {
                    "filename": path.name,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                }
            )
        return inventory

    def copy_dependencies(
        _source: Path,
        destination: Path,
        **_kwargs: object,
    ) -> tuple[list[dict[str, str]], frozenset[tuple[str, str]]]:
        destination.mkdir(parents=True, mode=0o700)
        path = destination / "dependency-1.0-py3-none-any.whl"
        _write(path)
        return (
            [{"filename": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}],
            frozenset({("dependency", "1.0")}),
        )

    def copy_models(_source: Path, destination: Path) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for item in locked.parser.model_files:
            path = destination / item.relative_path
            _write(path)
            rows.append(
                {
                    "relative_path": item.relative_path,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                }
            )
        return rows

    monkeypatch.setattr(module, "_build_project_wheel", build_wheel)
    monkeypatch.setattr(module, "_copy_flat_wheelhouse", copy_wheelhouse)
    monkeypatch.setattr(module, "_copy_locked_project_wheelhouse_v1", copy_dependencies)
    monkeypatch.setattr(module, "_verify_project_dependency_closure_v1", lambda **_kwargs: None)
    monkeypatch.setattr(module, "_copy_model_tree", copy_models)
    monkeypatch.setattr(module, "_require_locked_inventory", lambda *_args: None)
    monkeypatch.setattr(module, "_require_locked_model_inventory", lambda *_args: None)
    input_root = tmp_path / "inputs"
    dependency_root = input_root / "dependencies"
    docling_root = input_root / "docling"
    model_root = input_root / "models"
    for path in (dependency_root, docling_root, model_root):
        path.mkdir(parents=True)
    uv = input_root / ("uv.exe" if os.name == "nt" else "uv")
    _write(uv)
    output = tmp_path / "build-artifacts"

    manifest_path = module.generate_build_context_v1(
        source_root=_REPOSITORY_ROOT,
        output_root=output,
        candidate_lock=_CANDIDATE,
        version_manifest=_VERSION_MANIFEST,
        project_dependency_wheelhouse=dependency_root,
        docling_wheelhouse=docling_root,
        docling_model_root=model_root,
        component_oci_root=input_root,
        system_package_root=input_root,
        uv_binary=uv,
    )

    assert len(build_destinations) == 2
    manifest = json.loads(manifest_path.read_bytes())
    assert manifest["project_runtime_wheel_sha256"] == ("sha256:" + hashlib.sha256(wheel_payload).hexdigest())
    context = output / "context"
    declared_inventory = manifest["context_file_inventory"]
    actual_paths = sorted(
        (path.relative_to(context).as_posix() for path in context.rglob("*") if path.is_file()),
        key=lambda value: value.encode("utf-8"),
    )
    assert [row["path"] for row in declared_inventory] == actual_paths
    assert all(
        row["sha256"] == "sha256:" + hashlib.sha256((context / row["path"]).read_bytes()).hexdigest()
        for row in declared_inventory
    )
    assert not (context / "deploy/knowledge_base/Dockerfile.clamav-worker").exists()
    for dockerfile in ("Dockerfile.project-service", "Dockerfile.docling-worker"):
        text = (context / "deploy/knowledge_base" / dockerfile).read_text(encoding="utf-8")
        assert "build-inputs/project-runtime-wheel/" in text
        assert " -m venv --without-pip /opt/lyraflock-kb/venv" in text
        assert "PIP_ROOT_USER_ACTION" not in text and "--root-user-action" not in text
        if dockerfile == "Dockerfile.docling-worker":
            python = "/opt/lyraflock-kb/venv/bin/python"
            assert f"{python} /build-input/deploy/knowledge_base/verify_docling_build_inputs.py" in text
            assert f"{python} -I /build-input/verify-project.py runtime-only" in text
            assert "/usr/local/bin/python -m knowledge_base.workers.document_parser_once --self-test parser" in text
        assert "COPY src/rag_pipeline" not in text
    if os.name == "posix":
        assert stat.S_IMODE(context.stat().st_mode) == 0o555


@pytest.mark.usefixtures("_runtime_tools_boundary")
def test_generator_rejects_non_reproducible_project_wheel_before_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证两次项目 wheel 不可复现时不会生成上下文清单。"""
    build_count = 0
    monkeypatch.setattr(module, "_require_uv_version_v1", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "require_clean_revision_v1", lambda *_args: ("1" * 40, 1_700_000_000))
    monkeypatch.setattr(
        module,
        "read_project_toolchain_identity_v1",
        lambda **_kwargs: module.ProjectToolchainIdentityV1(  # noqa: SLF001
            python_version="3.12.10",
            target_python_platform="x86_64-manylinux_2_36",
            uv_version="0.11.33",
            uv_binary_sha256="sha256:" + hashlib.sha256(b"fixture").hexdigest(),
        ),
    )
    monkeypatch.setattr(module, "_export_revision_snapshot", _export_test_snapshot)
    monkeypatch.setattr(
        module,
        "_export_locked_project_requirements_v1",
        lambda *_args, **_kwargs: b"dependency==1.0 \\\n    --hash=sha256:" + b"1" * 64 + b"\n",
    )
    monkeypatch.setattr(
        module,
        "_tracked_source_inventory",
        lambda _root, **_kwargs: [{"path": "src/app/__init__.py", "sha256": "sha256:" + "1" * 64}],
    )

    def build_wheel(
        _source: Path,
        *,
        destination: Path,
        uv_binary: Path,
        expected_uv_version: str,
        temporary_root: Path,
        source_date_epoch: int,
    ) -> Path:
        del uv_binary, expected_uv_version, temporary_root, source_date_epoch
        nonlocal build_count
        build_count += 1
        wheel = destination / (f"lyraflock-{APPLICATION_VERSION}-py3-none-any.whl")
        _write(wheel, bytes([build_count]))
        return wheel

    monkeypatch.setattr(module, "_build_project_wheel", build_wheel)
    input_root = tmp_path / "inputs"
    for name in ("dependencies", "docling", "models"):
        (input_root / name).mkdir(parents=True)
    uv = input_root / ("uv.exe" if os.name == "nt" else "uv")
    _write(uv)
    output = tmp_path / "output"

    with pytest.raises(module.BuildContextGenerationError, match="not_reproducible"):
        module.generate_build_context_v1(
            source_root=_REPOSITORY_ROOT,
            output_root=output,
            candidate_lock=_CANDIDATE,
            version_manifest=_VERSION_MANIFEST,
            project_dependency_wheelhouse=input_root / "dependencies",
            docling_wheelhouse=input_root / "docling",
            docling_model_root=input_root / "models",
            component_oci_root=input_root,
            system_package_root=input_root,
            uv_binary=uv,
        )
    assert not output.exists()


def test_generator_rejects_wrong_uv_version_before_creating_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """发布真源与实际 uv 不同，任何 wheel 构建或输出目录都不得开始。"""

    build_called = False

    def reject_toolchain(**_kwargs: object) -> module.ProjectToolchainIdentityV1:  # noqa: SLF001
        raise module.BuildContextGenerationError("uv_version_mismatch")

    def build_wheel(*_args: object, **_kwargs: object) -> Path:
        nonlocal build_called
        build_called = True
        raise AssertionError("版本不符时不得构建")

    monkeypatch.setattr(module, "_require_uv_version_v1", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(module, "require_clean_revision_v1", lambda *_args: ("1" * 40, 1_700_000_000))
    monkeypatch.setattr(module, "read_project_toolchain_identity_v1", reject_toolchain)
    monkeypatch.setattr(module, "_build_project_wheel", build_wheel)
    input_root = tmp_path / "inputs"
    for name in ("dependencies", "docling", "models"):
        (input_root / name).mkdir(parents=True)
    uv = input_root / ("uv.exe" if os.name == "nt" else "uv")
    _write(uv)
    output = tmp_path / "output"

    with pytest.raises(module.BuildContextGenerationError, match="uv_version_mismatch"):
        module.generate_build_context_v1(
            source_root=_REPOSITORY_ROOT,
            output_root=output,
            candidate_lock=_CANDIDATE,
            version_manifest=_VERSION_MANIFEST,
            project_dependency_wheelhouse=input_root / "dependencies",
            docling_wheelhouse=input_root / "docling",
            docling_model_root=input_root / "models",
            component_oci_root=input_root,
            system_package_root=input_root,
            uv_binary=uv,
        )

    assert not build_called
    assert not output.exists()


def test_project_toolchain_identity_uses_exact_revision_release_truth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工具版本及用途 ABI 只从同一 commit 的声明解析，元数据不保留镜像目标常量。"""

    revision = "1" * 40
    release_document = json.loads((_REPOSITORY_ROOT / "release/current.json").read_bytes())
    release_document["toolchain_versions"]["uv"] = "9.8.7"
    release_payload = json.dumps(release_document).encode()
    catalog_payload = (
        b'[platforms."linux/amd64"]\nbuilder_python_platform="x86_64-manylinux_2_35"\n'
        b'[modules."knowledge-base/import-build"]\nkind="python"\npython_purpose="builder"\n'
    )
    uv = tmp_path / ("uv.exe" if os.name == "nt" else "uv")
    _write(uv)
    uv.chmod(0o555)
    version_checks: list[tuple[Path, str]] = []

    def run_bytes(arguments: module.BuildContextCommandV1, *, cwd: Path) -> bytes:
        assert cwd == _REPOSITORY_ROOT
        assert arguments.argv[:2] == ("git", "show")
        return {
            f"{revision}:release/current.json": release_payload,
            f"{revision}:scripts/assets/catalog.toml": catalog_payload,
        }[arguments.argv[2]]

    monkeypatch.setattr(module, "_run_bytes", run_bytes)
    monkeypatch.setattr(
        module,
        "_require_uv_version_v1",
        lambda binary, *, expected_version: version_checks.append((binary, expected_version)),
    )

    identity = module.read_project_toolchain_identity_v1(  # noqa: SLF001
        source_root=_REPOSITORY_ROOT,
        source_revision=revision,
        uv_binary_sha256="sha256:" + hashlib.sha256(b"fixture").hexdigest(),
        base_image_reference="python:3.12.10-slim-bookworm",
    )

    assert identity.as_record() == {
        "schema_version": 1,
        "python_version": "3.12.10",
        "target_python_platform": "x86_64-manylinux_2_35",
        "uv_version": "9.8.7",
        "uv_binary_sha256": "sha256:" + hashlib.sha256(b"fixture").hexdigest(),
    }
    assert version_checks == []  # 只读投影不执行；生成入口仍独立调用版本检查。


@pytest.mark.parametrize(
    ("output", "accepted"),
    (
        (b"uv 0.11.33 (fece32fc5 x86_64-pc-windows-msvc)\n", True),
        (b"uv 0.11.33 unexpected-suffix\n", False),
        (b"uv 0.11.33\n\n", False),
    ),
)
def test_uv_version_output_matches_shared_strict_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    output: bytes,
    accepted: bool,
) -> None:
    """uv 身份只接受官方单行 bare/括号元数据格式。"""

    uv = tmp_path / ("uv.exe" if os.name == "nt" else "uv")
    _write(uv)
    uv.chmod(0o555)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess((os.fspath(uv), "--version"), 0, output, b""),
    )

    if accepted:
        module._require_uv_version_v1(uv, expected_version="0.11.33")  # noqa: SLF001
    else:
        with pytest.raises(module.BuildContextGenerationError, match="uv_"):
            module._require_uv_version_v1(uv, expected_version="0.11.33")  # noqa: SLF001


def test_locked_requirements_export_uses_lock_check_and_ignores_external_uv_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """requirements 导出必须检查 lock freshness，并关闭宿主或项目外 uv 配置发现。"""

    monkeypatch.setattr(module, "_require_uv_version_v1", lambda *_args, **_kwargs: None)
    source = tmp_path / "source"
    temporary = tmp_path / "temporary"
    source.mkdir()
    temporary.mkdir()
    (source / "scripts/assets").mkdir(parents=True)
    (source / "scripts/assets/catalog.toml").write_text(
        '[modules."knowledge-base/import-build"]\nkind="python"\nextras=["example-build"]\n', encoding="utf-8"
    )
    (source / "pyproject.toml").write_text(
        '[project]\nname="example"\n[project.optional-dependencies]\nexample-build=[]\n', encoding="utf-8"
    )
    uv = tmp_path / ("uv.exe" if os.name == "nt" else "uv")
    _write(uv)
    uv.chmod(0o555)
    payload = b"demo-pkg==1.2.3 \\\n    --hash=sha256:" + b"1" * 64 + b"\n"
    captured: tuple[str, ...] = ()

    def run(arguments: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal captured
        captured = tuple(arguments)
        assert kwargs.get("cwd") == source
        environment = kwargs.get("env")
        assert isinstance(environment, dict)
        assert environment["UV_NO_CONFIG"] == "1"
        assert environment["UV_PYTHON"] == os.path.abspath(sys.executable)
        assert environment["UV_PYTHON_DOWNLOADS"] == "never"
        return subprocess.CompletedProcess(captured, 0, stdout=payload, stderr=b"")

    monkeypatch.setattr(subprocess, "run", run)

    assert (
        module._export_locked_project_requirements_v1(  # noqa: SLF001
            source,
            uv_binary=uv,
            expected_uv_version="0.11.33",
            temporary_root=temporary,
        )
        == payload
    )
    assert "--locked" in captured
    assert "--no-sources" in captured
    assert "--no-config" in captured
    assert "--frozen" not in captured
    assert captured[captured.index("--extra") + 1] == "example-build"


@pytest.mark.parametrize("case", ("unlocked", "wrong_digest", "duplicate_distribution"))
def test_project_dependency_wheelhouse_must_match_uv_lock(
    tmp_path: Path,
    case: str,
) -> None:
    """未知 wheel、错误摘要和同一发行包的多个 wheel 都在目标解析前拒绝。"""

    wheel_a = b"locked wheel a"
    wheel_b = b"locked wheel b"
    digest_a = hashlib.sha256(wheel_a).hexdigest()
    digest_b = hashlib.sha256(wheel_b).hexdigest()
    filename_a = "demo_pkg-1.2.3-py3-none-any.whl"
    filename_b = "demo_pkg-1.2.3-1-py3-none-any.whl"
    lock = tmp_path / "uv.lock"
    lock.write_text(
        "\n".join(
            (
                "version = 1",
                "revision = 3",
                'requires-python = "==3.12.10"',
                "[[package]]",
                'name = "demo-pkg"',
                'version = "1.2.3"',
                'source = { registry = "https://pypi.org/simple" }',
                "wheels = [",
                f'  {{ url = "https://files.pythonhosted.org/{filename_a}", hash = "sha256:{digest_a}" }},',
                f'  {{ url = "https://files.pythonhosted.org/{filename_b}", hash = "sha256:{digest_b}" }},',
                "]",
                "",
            )
        ),
        encoding="utf-8",
    )
    source = tmp_path / "wheelhouse"
    source.mkdir()
    expected_error = "project_dependency_not_locked"
    if case == "unlocked":
        _write(source / "unknown-1.0-py3-none-any.whl", wheel_a)
    elif case == "wrong_digest":
        _write(source / filename_a, b"wrong")
        expected_error = "project_dependency_digest_mismatch"
    else:
        _write(source / filename_a, wheel_a)
        _write(source / filename_b, wheel_b)
        expected_error = "project_dependency_distribution_duplicate"

    with pytest.raises(module.BuildContextGenerationError, match=expected_error):
        module._copy_locked_project_wheelhouse_v1(  # noqa: SLF001
            source,
            tmp_path / "copied",
            lock_path=lock,
            python_version="3.12.10",
        )


def test_project_wheel_builds_use_no_cache_and_independent_temporary_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """双构建不能复用 uv cache 或临时构建环境来伪装可复现。"""

    monkeypatch.setattr(module, "_require_uv_version_v1", lambda *_args, **_kwargs: None)
    uv = tmp_path / ("uv.exe" if os.name == "nt" else "uv")
    _write(uv)
    uv.chmod(0o555)
    source = tmp_path / "source"
    source.mkdir()
    environments: list[dict[str, str]] = []
    commands: list[tuple[str, ...]] = []

    def run(arguments: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        command = tuple(arguments)
        commands.append(command)
        environment = kwargs.get("env")
        assert isinstance(environment, dict)
        environments.append(environment)
        destination = Path(command[command.index("--out-dir") + 1])
        _write(destination / f"lyraflock-{APPLICATION_VERSION}-py3-none-any.whl")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    for suffix in ("a", "b"):
        destination = tmp_path / f"wheel-{suffix}"
        temporary = tmp_path / f"temporary-{suffix}"
        destination.mkdir()
        temporary.mkdir()
        module._build_project_wheel(  # noqa: SLF001
            source,
            destination=destination,
            uv_binary=uv,
            expected_uv_version="0.11.33",
            temporary_root=temporary,
            source_date_epoch=1_700_000_000,
        )

    assert all("--no-cache" in command and "--no-config" in command for command in commands)
    assert {environment["TMPDIR"] for environment in environments} == {
        os.fspath(tmp_path / "temporary-a"),
        os.fspath(tmp_path / "temporary-b"),
    }
    assert all(environment["UV_CACHE_DIR"].endswith("cache") for environment in environments)
    assert all(environment["UV_NO_CONFIG"] == "1" for environment in environments)


def test_project_dependency_closure_uses_fixed_linux_target_and_rejects_extra_distribution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目标 marker/tag 由锁定 uv 求解，并以实际 dist-info 反查调用方 wheel 闭集。"""

    monkeypatch.setattr(module, "_require_uv_version_v1", lambda *_args, **_kwargs: None)
    uv = tmp_path / ("uv.exe" if os.name == "nt" else "uv")
    _write(uv)
    uv.chmod(0o555)
    requirements = tmp_path / "requirements.txt"
    _write(requirements, b"demo-pkg==1.2.3 \\\n    --hash=sha256:" + b"1" * 64 + b"\n")
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    command_seen: tuple[str, ...] = ()

    def run(arguments: Sequence[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal command_seen
        command_seen = tuple(arguments)
        target = Path(command_seen[command_seen.index("--target") + 1])
        metadata = target / "demo_pkg-1.2.3.dist-info/METADATA"
        _write(metadata, b"Metadata-Version: 2.4\nName: demo-pkg\nVersion: 1.2.3\n")
        return subprocess.CompletedProcess(command_seen, 0)

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(module.BuildContextGenerationError, match="closure_mismatch"):
        module._verify_project_dependency_closure_v1(  # noqa: SLF001
            uv_binary=uv,
            expected_uv_version="0.11.33",
            python_version="3.12.10",
            target_python_platform="x86_64-manylinux_2_35",
            requirements_path=requirements,
            wheelhouse=wheelhouse,
            validation_root=tmp_path / "validation",
            temporary_root=temporary,
            expected_identities=frozenset({("demo-pkg", "1.2.3"), ("extra", "1.0")}),
        )

    assert command_seen[command_seen.index("--python-version") + 1] == "3.12.10"
    assert command_seen[command_seen.index("--python-platform") + 1] == "x86_64-manylinux_2_35"
    assert "--require-hashes" in command_seen


def test_locked_requirements_accept_hashes_and_reject_direct_url() -> None:
    """uv 导出的 name==version+hash 可用，direct URL/path/VCS 依赖不可进入镜像。"""

    valid = b"demo-pkg==1.2.3 \\\n    --hash=sha256:" + b"1" * 64 + b"\n"
    module._require_hashed_requirements_v1(valid)  # noqa: SLF001

    invalid = b"demo-pkg @ https://example.invalid/demo.whl \\\n    --hash=sha256:" + b"1" * 64 + b"\n"
    with pytest.raises(module.BuildContextGenerationError, match="requirements_invalid"):
        module._require_hashed_requirements_v1(invalid)  # noqa: SLF001


@pytest.fixture(scope="module")
def committed_checkout(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    """建一次只有单个提交的 Git 仓库，各场景独占副本以修改索引、配置或工作树。"""
    seed = tmp_path_factory.mktemp("snapshot-checkout")
    _git(seed, "init", "--quiet", "--template=")
    _git(seed, "config", "core.autocrlf", "false")
    _write(seed / "src/package.py", b"committed\n")
    _git(seed, "add", ".")
    _git(seed, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--quiet", "-m", "fixture")
    return seed, _git(seed, "rev-parse", "HEAD")


def test_revision_snapshot_ignores_worktree_changes_after_commit_selection(
    tmp_path: Path, committed_checkout: tuple[Path, str],
) -> None:
    """构建源只来自已解析 commit；后续工作树修改与未跟踪文件均不得进入快照。"""

    seed, revision = committed_checkout
    repository = shutil.copytree(seed, tmp_path / "repository")
    (repository / "src/package.py").write_bytes(b"changed after selection")
    _write(repository / "src/untracked.py", b"untracked")
    snapshot = tmp_path / "snapshot"

    try:
        module._export_revision_snapshot(repository, revision, snapshot)  # noqa: SLF001
        assert (snapshot / "src/package.py").read_bytes() == b"committed\n"
        assert not (snapshot / "src/untracked.py").exists()
    finally:
        module._remove_owned_output_root(snapshot)  # noqa: SLF001


@pytest.mark.parametrize("change", ("environment", "worktree", "replace", "hidden"))
def test_revision_and_snapshot_stay_bound_to_requested_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, committed_checkout: tuple[Path, str],
) -> None:
    """提交归档绑定请求检出的原始对象，重定向与索引隐藏位均不能掩盖工作树修改。"""
    for name in tuple(os.environ):
        if name.upper().startswith("GIT_"):
            monkeypatch.delenv(name)
    git_home = tmp_path / "git-home"
    git_home.mkdir()
    monkeypatch.setenv("HOME", str(git_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(git_home))
    seed, expected_revision = committed_checkout
    requested = shutil.copytree(seed, tmp_path / "requested")
    other = tmp_path / "other"
    if change == "environment":
        shutil.copytree(seed, other)
        _git(other, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "--quiet", "--allow-empty", "-m", "other")
        monkeypatch.setenv("GIT_DIR", str(other / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(other))
    elif change == "worktree":
        _write(other / "src/package.py", b"committed\n")
        _git(requested, "config", "core.worktree", str(other))
    elif change == "replace":
        (requested / "src/package.py").write_bytes(b"replacement\n")
        _git(requested, "add", ".")
        _git(requested, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "--quiet", "-m", "replacement")
        replacement = _git(requested, "rev-parse", "HEAD")
        _git(requested, "update-ref", "HEAD", expected_revision)
        _git(requested, "replace", expected_revision, replacement)
    elif change == "hidden":
        _git(requested, "update-index", "--assume-unchanged", "--", "src/package.py")
    alias = requested / ".." / requested.name
    if change != "replace":
        (requested / "src/package.py").write_bytes(b"uncommitted\n")

    with pytest.raises(module.BuildContextGenerationError, match="^source_revision_not_clean$"):
        module.require_clean_revision_v1(alias)
    (requested / "src/package.py").write_bytes(b"committed\n")
    if change == "replace":
        _git(requested, "--no-replace-objects", "reset", "--mixed", "HEAD")
    revision, _ = module.require_clean_revision_v1(alias)
    assert revision == expected_revision
    snapshot = tmp_path / "snapshot"
    try:
        module._export_revision_snapshot(alias, revision, snapshot)
        assert (snapshot / "src/package.py").read_bytes() == b"committed\n"
    finally:
        module._remove_owned_output_root(snapshot)
    if change == "replace":
        assert _git(requested, "replace", "--list") == expected_revision
    elif change == "hidden":
        assert _git(requested, "ls-files", "-v", "--", "src/package.py") == "h src/package.py"


def test_clean_revision_reads_timestamp_from_selected_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed_checkout: tuple[Path, str],
) -> None:
    """HEAD 后续前移也不能改变已选定提交的 SOURCE_DATE_EPOCH。"""
    seed, selected_revision = committed_checkout
    repository = shutil.copytree(seed, tmp_path / "repository")
    epoch = int(_git(seed, "show", "-s", "--format=%ct", selected_revision))
    run_text = module._run_text

    def advance_head(command: module.BuildContextCommandV1, *, cwd: Path) -> str:
        if command.operation.value == "status":
            _git(cwd, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "--quiet", "--allow-empty", "-m", "next", commit_epoch=epoch + 60)
        return run_text(command, cwd=cwd)

    monkeypatch.setattr(module, "_run_text", advance_head)
    assert module.require_clean_revision_v1(repository) == (selected_revision, epoch)
    assert _git(repository, "rev-parse", "HEAD") != selected_revision


@pytest.mark.parametrize("operation", ("hash", "copy"))
@pytest.mark.parametrize("change_kind", ("same_inode_rewrite", "path_rebind"))
def test_stable_hash_rejects_content_change_or_path_rebind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change_kind: str,
    operation: str,
) -> None:
    """验证哈希或复制期间内容变化或路径重新绑定都会被拒绝。"""
    if change_kind == "path_rebind" and os.name != "posix":
        pytest.skip("POSIX 文件描述符换绑边界")
    source = tmp_path / "large-input.bin"
    source.write_bytes(b"a" * 2_097_152)
    original_pread = module._pread
    changed = False

    def change_after_first_chunk(descriptor: int, size: int, offset: int) -> bytes:
        nonlocal changed
        chunk = original_pread(descriptor, size, offset)
        if not changed and offset == 0:
            changed = True
            if change_kind == "same_inode_rewrite":
                with source.open("r+b", buffering=0) as writable:
                    writable.seek(1_048_576)
                    writable.write(b"b")
                current = source.stat()
                os.utime(source, ns=(current.st_atime_ns, current.st_mtime_ns + 1_000_000))
            else:
                source.rename(tmp_path / "previous-input.bin")
                source.write_bytes(b"c" * 2_097_152)
        return chunk

    monkeypatch.setattr(module, "_pread", change_after_first_chunk)
    with pytest.raises(module.BuildContextGenerationError, match="changed_during_read"):
        if operation == "hash":
            module._sha256(source)
        else:
            module._copy_stable_regular(source, tmp_path / "copied-input.bin", mode=0o444)


@pytest.mark.skipif(os.name != "posix", reason="需要真实 POSIX FIFO；Windows 不以替身模拟通过")
@pytest.mark.parametrize("operation", ("hash", "copy"))
def test_stable_asset_read_rejects_fifo_without_waiting_for_writer(tmp_path: Path, operation: str) -> None:
    """无写入者的真实 FIFO 必须及时拒绝；短命子进程限制旧阻塞实现的失败影响。"""
    source = tmp_path / "locked-input.whl"
    destination = tmp_path / "copied-input.whl"
    os.mkfifo(source, 0o600)
    program = """
import sys
from pathlib import Path
assert sys.flags.no_site
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from scripts.knowledge_base import generate_import_image_build_context as module
source, destination = Path(sys.argv[4]), Path(sys.argv[5])
try:
    if sys.argv[3] == "hash":
        module._sha256(source)
    else:
        module._copy_stable_regular(source, destination, mode=0o444)
except module.BuildContextGenerationError as error:
    assert str(error) == "build_input_identity_invalid"
else:
    raise AssertionError("FIFO was accepted as a regular asset")
assert not destination.exists()
"""
    result = subprocess.run(
        (sys.executable, "-I", "-B", "-S", "-c", program, os.fspath(_REPOSITORY_ROOT),
         os.fspath(_REPOSITORY_ROOT / "src"), operation, os.fspath(source), os.fspath(destination)),
        stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=3,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert result.stdout == b""
    assert stat.S_ISFIFO(source.lstat().st_mode)
    assert not destination.exists()


@pytest.fixture(scope="module")
def source_template(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, ImportWorkerImageBuildInputsV1]:
    """同一文件只提交一次小型 Git 模板，各用例复制独立检出，仍验证真实提交与脏状态。"""
    source = tmp_path_factory.mktemp("build-context-source")
    locked = read_import_worker_image_build_inputs_v1(
        candidate_lock=_CANDIDATE, version_manifest=_VERSION_MANIFEST,
    )
    for relative in (
        "release/current.json", "scripts/assets/catalog.toml",
        locked.project.containerfile_path, locked.parser.containerfile_path,
        *module._BUILD_SUPPORT_PATHS,  # noqa: SLF001
    ):
        _write(source / relative, (_REPOSITORY_ROOT / relative).read_bytes())
    _write(source / "src/app/__init__.py", b"# reproducible fixture\n")
    _write(source / "pyproject.toml", b'[project]\nname = "fixture"\nversion = "1.0"\n')
    dependency_name = "dependency-1.0-py3-none-any.whl"
    wheel_digest = hashlib.sha256(b"fixture").hexdigest()
    _write(
        source / "uv.lock",
        (
            'version = 1\nrevision = 3\nrequires-python = "==3.12.10"\n'
            '[[package]]\nname = "dependency"\nversion = "1.0"\n'
            'source = { registry = "https://pypi.org/simple" }\n'
            f'wheels = [{{url = "https://files.pythonhosted.org/{dependency_name}", '
            f'hash = "sha256:{wheel_digest}"}}]\n'
        ).encode("ascii"),
    )
    locked = replace(
        locked,
        parser=replace(
            locked.parser,
            wheels=(LockedFileV1("docling-1.0-py3-none-any.whl", f"sha256:{wheel_digest}"),),
            model_files=(LockedFileV1("model/config.json", f"sha256:{wheel_digest}"),),
        ),
    )
    for git_arguments in (
        ("init", "--quiet"), ("config", "core.autocrlf", "false"), ("config", "user.name", "Context Test"),
        ("config", "user.email", "context@example.invalid"),
        ("add", "."), ("commit", "--quiet", "-m", "fixture"),
    ):
        _git(source, *git_arguments)
    return source, locked


@pytest.mark.skipif(os.name != "posix", reason="需要实际 POSIX 文件名表达 Windows 盘符、反斜杠或控制字符")
@pytest.mark.parametrize("relative", (r"src\outside.py", "C:/outside.py", "src/line\nname.py"))
def test_source_snapshot_and_inventory_reject_noncanonical_committed_paths(
    tmp_path: Path, source_template: tuple[Path, ImportWorkerImageBuildInputsV1], relative: str,
) -> None:
    """真实 Git 归档和清单都在拼接输出路径或匹配源码模式前拒绝不规范成员。"""
    original, locked = source_template
    source = tmp_path / "source"
    shutil.copytree(original, source)
    _write(source / relative)
    _git(source, "add", ".")
    _git(source, "commit", "--quiet", "-m", "path boundary")
    revision, _ = module.require_clean_revision_v1(source)
    snapshot = tmp_path / "snapshot"
    with pytest.raises(module.BuildContextGenerationError, match="source_snapshot_member_invalid"):
        module._export_revision_snapshot(source, revision, snapshot)
    assert not (snapshot / relative).exists()
    with pytest.raises(module.BuildContextGenerationError, match="source_inventory_path_invalid"):
        module._tracked_source_inventory(
            source, snapshot_root=source, source_revision=revision,
            include_patterns=locked.project.source_include_patterns, exact_paths=locked.project.dependency_lock_paths,
        )


def test_locked_source_globs_select_committed_snapshot_files(
    tmp_path: Path, source_template: tuple[Path, ImportWorkerImageBuildInputsV1],
) -> None:
    """具体路径检查保留锁定 glob 与精确文件选择，并使快照读取和摘要复用产生相同清单。"""
    source, locked = source_template
    revision, _ = module.require_clean_revision_v1(source)
    snapshot = tmp_path / "snapshot"
    module._export_revision_snapshot(source, revision, snapshot)
    inventory = module._tracked_source_inventory(
        source, snapshot_root=snapshot, source_revision=revision,
        include_patterns=locked.project.source_include_patterns, exact_paths=locked.project.dependency_lock_paths,
    )
    expected = (
        "deploy/system-packages.lock.json", "pyproject.toml",
        "scripts/knowledge_base/evaluation/run_version_evaluation.py",
        "src/app/__init__.py", "start.py", "uv.lock",
    )
    assert inventory == [
        {"path": relative, "sha256": "sha256:" + hashlib.sha256((snapshot / relative).read_bytes()).hexdigest()}
        for relative in expected
    ]
    assert module._tracked_source_inventory(
        source, snapshot_root=snapshot, source_revision=revision,
        include_patterns=locked.project.source_include_patterns, exact_paths=locked.project.dependency_lock_paths,
        snapshot_digests=module._export_revision_snapshot(source, revision, None),
    ) == inventory


def _context_stubs(
    monkeypatch: pytest.MonkeyPatch, locked: ImportWorkerImageBuildInputsV1, build_calls: list[Path],
) -> None:
    """只替换与上下文身份无关的外部安装和 wheel 构建；复用核验仍走真实路径。"""
    wheel_digest = hashlib.sha256(b"fixture").hexdigest()
    monkeypatch.setattr(module, "system_package_context", _system_package_fixture)
    monkeypatch.setattr(
        module, "read_runtime_tool_files_v1",
        lambda _root, tools: {target: b"fixture runtime tool" for _source, target in tools.files},
    )
    monkeypatch.setattr(module, "read_import_worker_image_build_inputs_v1", lambda **_kwargs: locked)
    monkeypatch.setattr(module, "_require_uv_version_v1", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        module, "_export_locked_project_requirements_v1",
        lambda *_args, **_kwargs: f"dependency==1.0 \\\n    --hash=sha256:{wheel_digest}\n".encode("ascii"),
    )
    monkeypatch.setattr(module, "_verify_project_dependency_closure_v1", lambda **_kwargs: None)

    def build_wheel(_source: Path, *, destination: Path, **_kwargs: object) -> Path:
        build_calls.append(destination)
        wheel = destination / f"lyraflock-{APPLICATION_VERSION}-py3-none-any.whl"
        _write(wheel, b"one reproducible wheel")
        return wheel

    monkeypatch.setattr(module, "_build_project_wheel", build_wheel)


@pytest.fixture(scope="module")
def reusable_context_template(
    tmp_path_factory: pytest.TempPathFactory,
    source_template: tuple[Path, ImportWorkerImageBuildInputsV1],
) -> tuple[Path, ImportWorkerImageBuildInputsV1, list[Path]]:
    """完整的不可变基准上下文仅生成一次；每例再独立复制，保留写入和篡改隔离。"""
    original, locked = source_template
    root = tmp_path_factory.mktemp("build-context-complete")
    source = root / "source"
    shutil.copytree(original, source)
    dependency_name = "dependency-1.0-py3-none-any.whl"
    asset_root = root / "assets"
    dependency_root = asset_root / "dependencies"
    docling_root = asset_root / "docling"
    model_root = asset_root / "models"
    _write(dependency_root / dependency_name)
    _write(docling_root / locked.parser.wheels[0].relative_path)
    _write(model_root / locked.parser.model_files[0].relative_path)
    uv = asset_root / ("uv.exe" if os.name == "nt" else "uv")
    _write(uv)
    uv.chmod(0o555)
    build_calls: list[Path] = []
    arguments = {
        "source_root": source, "output_root": root / "output",
        "candidate_lock": _CANDIDATE, "version_manifest": _VERSION_MANIFEST,
        "project_dependency_wheelhouse": dependency_root, "docling_wheelhouse": docling_root,
        "docling_model_root": model_root, "uv_binary": uv,
        "component_oci_root": asset_root, "system_package_root": asset_root,
    }
    with pytest.MonkeyPatch.context() as monkeypatch:
        _context_stubs(monkeypatch, locked, build_calls)
        module.generate_build_context_v1(**arguments)
    assert len(build_calls) == 2
    return root, locked, build_calls


@pytest.fixture
def reusable_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reusable_context_template: tuple[Path, ImportWorkerImageBuildInputsV1, list[Path]],
) -> tuple[dict[str, Path], list[Path], ImportWorkerImageBuildInputsV1]:
    """按用例复制源码、资产和已完成的上下文，避免重复执行相同构建。"""
    template, locked, original_build_calls = reusable_context_template
    for name in ("source", "assets", "output"):
        shutil.copytree(template / name, tmp_path / name)
    asset_root = tmp_path / "assets"
    build_calls = list(original_build_calls)
    _context_stubs(monkeypatch, locked, build_calls)
    arguments = {
        "source_root": tmp_path / "source", "output_root": tmp_path / "output",
        "candidate_lock": _CANDIDATE, "version_manifest": _VERSION_MANIFEST,
        "project_dependency_wheelhouse": asset_root / "dependencies",
        "docling_wheelhouse": asset_root / "docling", "docling_model_root": asset_root / "models",
        "uv_binary": asset_root / ("uv.exe" if os.name == "nt" else "uv"),
        "component_oci_root": asset_root, "system_package_root": asset_root,
    }
    return arguments, build_calls, locked


def test_same_complete_inputs_reuse_context_without_build_install_or_copy(
    reusable_context: tuple[dict[str, Path], list[Path], ImportWorkerImageBuildInputsV1],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """复用只重新计算输入和现有产物摘要，不导出 requirements、不安装也不复制模型。"""

    arguments, build_calls, locked = reusable_context
    manifest_path = arguments["output_root"] / "build-input-manifest.json"
    before = manifest_path.read_bytes()
    _write(arguments["docling_wheelhouse"] / "retired-1.0-py3-none-any.whl", b"unconsumed historical wheel")

    def reject_work(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("相同输入不应重新构建、安装或复制")

    for name in (
        "_build_project_wheel", "_verify_project_dependency_closure_v1",
        "_export_locked_project_requirements_v1", "_copy_stable_regular", "_write_new_bytes",
    ):
        monkeypatch.setattr(module, name, reject_work)
    assert module.generate_build_context_v1(**arguments) == manifest_path
    assert len(build_calls) == 2
    assert manifest_path.read_bytes() == before
    assert {path.name for path in arguments["output_root"].iterdir()} == {"context", manifest_path.name}
    # 新分发消费者调用同一个完整回核函数，绝不执行工具版本探测。
    monkeypatch.setattr(module, "_require_uv_version_v1", reject_work)
    source, _ = module.require_clean_revision_v1(arguments["source_root"])
    tool = module.read_project_toolchain_identity_v1(
        source_root=arguments["source_root"], source_revision=source,
        uv_binary_sha256="sha256:" + hashlib.sha256(arguments["uv_binary"].read_bytes()).hexdigest(),
        base_image_reference=locked.project.base_image_reference,
    )
    inputs = {
        key: value for key, value in arguments.items()
        if key not in {"candidate_lock", "version_manifest", "uv_binary"}
    }
    assert module.verify_build_context_v1(
        **inputs, locked=locked, source_revision=source, toolchain_identity=tool,
    ) == manifest_path
    assert manifest_path.read_bytes() == before


@pytest.mark.parametrize("change", ("source_commit", "uv_binary", "dependency_wheel"))
def test_changed_build_inputs_preserve_existing_context(
    reusable_context: tuple[dict[str, Path], list[Path], ImportWorkerImageBuildInputsV1],
    change: str,
) -> None:
    """源码、同版本工具内容或外部 wheel 变化均拒绝复用，已有 manifest 保持原样。"""

    arguments, build_calls, locked = reusable_context
    manifest_path = arguments["output_root"] / "build-input-manifest.json"
    before = manifest_path.read_bytes()
    expected = "requires_new_output"
    if change == "source_commit":
        source = arguments["source_root"]
        _write(source / "src/app/__init__.py", b"# changed source\n")
        _git(source, "add", ".")
        _git(source, "commit", "--quiet", "-m", "changed")
    elif change == "uv_binary":
        uv = arguments["uv_binary"]
        uv.chmod(0o755)
        _write(uv, b"same version different executable")
        uv.chmod(0o555)
    else:
        _write(next(arguments["project_dependency_wheelhouse"].iterdir()), b"damaged wheel")
        expected = "project_dependency_digest_mismatch"
    with pytest.raises(module.BuildContextGenerationError, match=expected):
        module.generate_build_context_v1(**arguments)
    assert len(build_calls) == 2
    assert manifest_path.read_bytes() == before


@pytest.mark.parametrize("damage", ("content", "extra_file", "manifest_digest"))
def test_damaged_context_is_not_overwritten_or_removed(
    reusable_context: tuple[dict[str, Path], list[Path], ImportWorkerImageBuildInputsV1],
    damage: str,
) -> None:
    """现有内容损坏、闭集外文件或 manifest 摘要损坏都失败并原样保留诊断现场。"""

    arguments, build_calls, locked = reusable_context
    output = arguments["output_root"]
    manifest_path = output / "build-input-manifest.json"
    context = output / "context"
    if damage == "content":
        target = next((context / "build-inputs/project-runtime-wheel").iterdir())
        target.chmod(0o644)
        _write(target, b"damaged runtime wheel")
        expected = "file_digest_mismatch"
    elif damage == "extra_file":
        context.chmod(0o755)
        target = context / "unexpected.txt"
        _write(target, b"unregistered")
        expected = "file_set_mismatch"
    else:
        target = manifest_path
        target.chmod(0o644)
        value = json.loads(target.read_bytes())
        value["record_digest"] = "sha256:" + "0" * 64
        _write(target, canonical_json_bytes(value))
        expected = "manifest_digest_mismatch"
    before = target.read_bytes()
    with pytest.raises(module.BuildContextGenerationError, match=expected):
        module.generate_build_context_v1(**arguments)
    assert len(build_calls) == 2
    assert target.read_bytes() == before
    assert manifest_path.is_file()


def test_verified_archive_uses_same_files_and_revision_for_knowledge_build(tmp_path: Path) -> None:
    """无 Git 构建须排除本机缓存，并且发现原文件或版本被换过。"""

    source = tmp_path / "archive"
    commit = "a" * 40
    payloads = {
        "release/current.json": b"{}",
        "uv.lock": b"lock",
        "pyproject.toml": b"",
        "src/empty.py": b"",
    }
    for name, raw in payloads.items():
        _write(source / name, raw)
    _write(source / ".venv/private.py", b"irrelevant")
    manifest = {
        "schema": "LyraFlockSource/1", "commit": commit, "commit_time": "2025-01-01T00:00:00+00:00",
        "files": {name: hashlib.sha256(raw).hexdigest() for name, raw in payloads.items()},
    }
    _write(source / "release/source-manifest.json", json.dumps(manifest).encode())
    assert module.require_clean_revision_v1(source) == (commit, 1735689600)
    assert module._revision_bytes(source, commit, "uv.lock") == b"lock"  # noqa: SLF001
    assert module._export_revision_snapshot(source, commit, None) == {  # noqa: SLF001
        name: "sha256:" + hashlib.sha256(raw).hexdigest() for name, raw in payloads.items()
    }
    with pytest.raises(module.BuildContextGenerationError, match="source_revision_not_clean"):
        module._export_revision_snapshot(source, "b" * 40, None)  # noqa: SLF001
    snapshot = tmp_path / "snapshot"
    try:
        module._export_revision_snapshot(source, commit, snapshot)  # noqa: SLF001
        assert (snapshot / "src/empty.py").read_bytes() == b""
        assert not (snapshot / ".venv").exists()
    finally:
        module._remove_owned_output_root(snapshot)  # noqa: SLF001
    (source / "uv.lock").write_bytes(b"edited")
    with pytest.raises(module.BuildContextGenerationError, match="source_revision_not_clean"):
        module.require_clean_revision_v1(source)
