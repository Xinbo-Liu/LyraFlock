"""用当前实例声明核对工作台、模型配置与推理节点的权限边界。"""

import hashlib
import os
import stat
import subprocess
import sys
from collections.abc import Iterator
from copy import deepcopy
from pathlib import Path

import pytest

from agent_contracts.deployment.instance_spec import ConfigurationObject, digest
from agent_contracts.foundation.strict_json import dumps_canonical_json
from deploy.control_plane.configuration_plan import (
    CANDIDATE,
    EXTERNAL_EMBEDDING_IMAGES,
    compile_configuration,
    embedding_components,
    publish_files,
    read_document_bytes,
    read_json,
)
from deploy.node_services import read_node_plan


@pytest.fixture
def declarations() -> ConfigurationObject:
    """两台独立宿主共享一个推理服务，不包含任何服务凭据正文。"""
    def node(name: str, scope: str, machine: str) -> ConfigurationObject:
        return {"machine_id": machine * 32, "scope": scope, "platform": "oci", "projects": {},
                "docker_engine": {"endpoint": f"unix:///run/{name}/engine.sock",
                                  "systemd_unit": f"engine@{name}.service", "engine_id": name}}

    def binding(model: str, slot: str) -> ConfigurationObject:
        return {"binding_ref": "chat-" + model, "service_ref": "generation", "purpose": "chat",
                "model": model, "adapter": "vllm_chat_http_v1", "credential_slot": slot,
                "access": {"endpoint": "http://127.0.0.1:8040/v1/chat/completions",
                           "allowed_hosts": "127.0.0.1:8040", "allowed_ip_cidrs": "127.0.0.1/32"},
                "parameters": {"options": {"context_length": "65536"}, "generation": {}}}

    return {
        "instance.json": {
            "schema": "lyraflockInstance/v1", "instance": "testing",
            "run_ref": "018f37ad-15e3-7725-9b9c-f652f3cdd2eb",
            "nodes": {"app": node("app", "application", "a"), "gpu": node("gpu", "inference", "b")},
            "secret_slots": {"primary": "/run/secrets/primary", "secondary": "/run/secrets/secondary"},
            "services": {}, "settings": {}, "workbench": None, "profile": {},
        },
        "models.json": {
            "schema": "lyraflockModelServices/v1",
            "capacities": {"capacity-generation": {"admission": "runtime", "slots": 1,
                                                   "lock_directory": "", "resource_identity": "shared-gpu"}},
            "services": {"generation": {
                "role": "generation", "capacity_ref": "capacity-generation",
                "owner": {"kind": "external", "node": "gpu", "image": "sha256:" + "d" * 64, "container": "shared"},
                "models": {"first": "unit-a", "second": "unit-b"},
            }},
            "bindings": [binding("first", "primary"), binding("second", "secondary")],
            "chat_admission": "capacity-generation", "ocr": None, "knowledge_embedding": None,
        },
        "plugins.source.json": {"schema": "lyraflockPluginSource/v1", "plugins": []},
    }


@pytest.mark.parametrize(("endpoint", "unit"), [
    ("unix:///run/docker.sock", "docker.service"), ("unix:///run/green/engine.sock", "engine@green.service"),
])
def test_docker_engine_registration_is_frozen_only_on_its_node(
    declarations: ConfigurationObject, endpoint: str, unit: str,
) -> None:
    sources = declarations
    old = compile_configuration(sources)
    engine = {"endpoint": endpoint, "systemd_unit": unit, "engine_id": "registered-engine"}
    sources["instance.json"]["nodes"]["app"]["docker_engine"] = engine
    plan = compile_configuration(sources)
    assert plan["configuration_digest"] != old["configuration_digest"]
    assert read_node_plan(plan["nodes"]["app"], "a" * 32)["node"]["docker_engine"] == engine
    assert plan["nodes"]["gpu"]["node"]["docker_engine"] == old["nodes"]["gpu"]["node"]["docker_engine"]
    for key, value in (("endpoint", "tcp://localhost:2375"), ("endpoint", "unix:///run/../tmp/docker.sock"),
                       ("systemd_unit", "../else.service"), ("engine_id", "")):
        sources["instance.json"]["nodes"]["app"]["docker_engine"] = {**engine, key: value}
        with pytest.raises(ValueError, match="docker_engine"):
            compile_configuration(sources)
    del sources["instance.json"]["nodes"]["app"]["docker_engine"]
    with pytest.raises(ValueError):
        compile_configuration(sources)


def test_declarations_bind_order_credentials_and_frozen_snapshots(declarations: ConfigurationObject) -> None:
    sources = deepcopy(declarations)
    plan = compile_configuration(sources)
    node = read_node_plan(plan["nodes"]["gpu"], "b" * 32)["node"]
    assert node["providers"]["generation"]["container"] == "shared"
    assert "c" * 64 not in dumps_canonical_json(sources)
    bindings = sources["models.json"]["bindings"]
    bindings[1]["credential_slot"] = bindings[0]["credential_slot"]
    assert compile_configuration(sources)["configuration_digest"] != plan["configuration_digest"]
    bindings.reverse()
    assert compile_configuration(sources)["runtime_identity"]["chat"] != plan["runtime_identity"]["chat"]
    assert declarations["models.json"]["bindings"][0]["model"] == "first"


@pytest.fixture
def external_embedding_images(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """用独立回执验证外部式部署，不能把旧候选的实测镜像授权复制给新候选。"""
    from deploy.control_plane import configuration_plan

    candidate_hash = hashlib.sha256(read_document_bytes(CANDIDATE)).hexdigest()
    images = {"sha256:" + "1" * 64: embedding_components()["runtime_component"],
              "sha256:" + "2" * 64: "test-embedding-runtime-2"}
    registered = tmp_path / "verified-images.json"
    registered.write_text(dumps_canonical_json({"sha256:" + candidate_hash: images}), encoding="utf-8")
    monkeypatch.setattr(configuration_plan, "EXTERNAL_EMBEDDING_IMAGES", registered)
    return images


def test_no_previous_candidate_can_authorize_an_unverified_runtime() -> None:
    """在实际回执中逐一确认旧候选的镜像没有被新版本隐式继承。"""
    registrations = read_json(EXTERNAL_EMBEDDING_IMAGES)
    raw = read_document_bytes(CANDIDATE)
    current = registrations.get("sha256:" + hashlib.sha256(raw).hexdigest(), {})
    for images in registrations.values():
        for image in images:
            if image not in current:
                with pytest.raises(ValueError, match="外部嵌入镜像"):
                    embedding_components(raw, external_image=image)


def test_external_embedding_registration_uses_the_observed_image(
    declarations: ConfigurationObject, external_embedding_images: dict[str, str],
) -> None:
    """外部镜像按候选核定的实际组件进入模型目录，未知镜像或错报版本在发布前拒绝。"""
    source = declarations
    models = source["models.json"]
    default = embedding_components()
    owner = {**models["services"]["generation"]["owner"], "container": "embedding"}
    models["services"]["embedding"] = {"owner": owner, "role": "embedding", "models": {}, "capacity_ref": "embed"}
    models["capacities"]["embed"] = {"admission": "upstream", "resource_identity": None,
                                     "slots": None, "lock_directory": None}
    binding = models["knowledge_embedding"] = {"service_ref": "embedding", **default}
    for image, runtime in external_embedding_images.items():
        owner["image"], binding["runtime_component"] = image, runtime
        service, = [s for s in compile_configuration(source)["catalog"]["services"] if s["service_ref"] == "embedding"]
        assert service["bindings"][0]["adapter"] == runtime
    alternate = next(image for image, runtime in external_embedding_images.items()
                     if runtime != default["runtime_component"])
    owner["image"], binding["runtime_component"] = alternate, default["runtime_component"]
    with pytest.raises(ValueError, match="与候选锁不符"):
        compile_configuration(source)
    owner["image"] = "sha256:" + "f" * 64
    with pytest.raises(ValueError, match="外部嵌入镜像"):
        compile_configuration(source)
    with pytest.raises(ValueError, match="外部嵌入镜像"):
        embedding_components(read_document_bytes(CANDIDATE) + b"\n", external_image=alternate)


@pytest.mark.platform_linux
@pytest.mark.requires_root
@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="原生安装投影校验 Linux root 文件身份")
def test_native_compiler_feeds_installer_without_an_existing_environment(
    declarations: ConfigurationObject, node_machine_id: str, external_embedding_images: dict[str, str],
) -> None:
    import tempfile

    from app.settings.formal_environment import _required_secret_file_names
    from deploy.control_plane.configuration_plan import frozen_products
    from scripts.common.install_arguments import parse_install_arguments
    from scripts.common.native_configuration import read_native_generation
    from tests.unit.lyraflock_server.installation_support import installation_for
    with tempfile.TemporaryDirectory(dir="/root") as tmp:
        root = Path(tmp)
        dto = installation_for(root)
        source = declarations
        models = source["models.json"]
        owner = {**models["services"]["generation"]["owner"], "container": "native-test-embed"}
        runtime = embedding_components()["runtime_component"]
        owner["image"] = next(image for image, name in external_embedding_images.items() if name == runtime)
        models["services"]["embedding"] = {"owner": owner, "role": "embedding", "models": {}, "capacity_ref": "embed"}
        models["capacities"]["embed"] = {"admission": "upstream", "resource_identity": None,
                                         "slots": None, "lock_directory": None}
        models["knowledge_embedding"] = {"service_ref": "embedding", **embedding_components()}
        instance = source["instance.json"]
        instance.update(instance=dto.application_instance_resources.instance_id, workbench=dto.model_dump(mode="json"))
        instance["nodes"]["app"].pop("docker_engine")
        instance["nodes"]["app"].update(platform="native", machine_id=node_machine_id)
        for index, name in enumerate(sorted(_required_secret_file_names())):
            ref = f"fixture-{index}"
            instance["secret_slots"][ref] = str(root / "secrets" / ref)
            instance["settings"][name] = {"secret_slot": ref}
        plugin = dto.application_instance_resources.config_root / "plugins.json"
        instance["settings"]["LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE"] = str(plugin)
        plan = compile_configuration(source)
        directory = root / "frozen"
        publish_files(directory, frozen_products(plan))
        args = parse_install_arguments("workbench", ["--instance-generation", str(directory)])
        assert args.config == directory / "workbench.json"
        projected = read_native_generation(directory, instance["workbench"]).files
        assert {p.name for p, *_ in projected} == {
            "formal.env", "plugins.json", "model-catalog.json", "model-generation.json",
        }
        assert not dto.formal_environment_file.exists()


def test_inference_scope_machine_and_digest_are_verified(declarations: ConfigurationObject) -> None:
    node = compile_configuration(declarations)["nodes"]["gpu"]
    with pytest.raises(ValueError, match="identity_or_digest"):
        read_node_plan(node, "a" * 32)
    node["node"]["capabilities"].clear()
    with pytest.raises(ValueError, match="identity_or_digest"):
        read_node_plan(node, "b" * 32)
    node["node_digest"] = digest(node["node"])
    with pytest.raises(ValueError, match="capability_ownership"):
        read_node_plan(node, "b" * 32)


def test_compilation_rejects_missing_provider_and_wrong_node(declarations: ConfigurationObject) -> None:
    models = declarations["models.json"]
    models["services"]["generation"]["owner"]["node"] = "unknown"
    with pytest.raises(ValueError):
        compile_configuration(declarations)
    models["services"]["generation"]["owner"]["node"] = "gpu"
    models["bindings"][0]["service_ref"] = "unregistered"
    with pytest.raises(ValueError):
        compile_configuration(declarations)


def test_compilation_never_overwrites_different_files(tmp_path: Path, declarations: ConfigurationObject) -> None:
    dest = tmp_path / "desired"
    sources = declarations
    publish_files(dest, sources)
    before = (dest / "models.json").stat().st_mtime_ns
    publish_files(dest, sources)
    assert (dest / "models.json").stat().st_mtime_ns == before
    sources["instance.json"]["instance"] = "another"
    with pytest.raises(ValueError, match="output_conflict"):
        publish_files(dest, sources)


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 目录同步")
def test_frozen_generation_retry_confirms_parent_durability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """冻结代已可见但父目录未同步时，同内容重试仍须确认目录项且保留原 inode。"""
    directory = tmp_path / "generation"
    documents = {"node.json": {"generation": "selected"}}
    parent = tmp_path.stat()
    original = os.fsync
    attempts = 0
    unavailable = True

    def sync(descriptor: int) -> None:
        nonlocal attempts
        info = os.fstat(descriptor)
        if stat.S_ISDIR(info.st_mode) and (info.st_dev, info.st_ino) == (parent.st_dev, parent.st_ino):
            attempts += 1
            if unavailable:
                raise OSError("generation parent sync unavailable")
        original(descriptor)

    monkeypatch.setattr(os, "fsync", sync)
    with pytest.raises(OSError, match="generation parent sync unavailable"):
        publish_files(directory, documents)
    inode = directory.stat().st_ino
    file_inode = (directory / "node.json").stat().st_ino
    with pytest.raises(OSError, match="generation parent sync unavailable"):
        publish_files(directory, documents)
    assert attempts == 2
    unavailable = False
    publish_files(directory, documents)
    assert attempts == 3 and directory.stat().st_ino == inode
    assert (directory / "node.json").stat().st_ino == file_inode
    assert list(tmp_path.iterdir()) == [directory]


def test_plain_secret_rejected_and_mount_slot_resolved(declarations: ConfigurationObject) -> None:
    key = "LYRAFLOCK_AI_STORAGE_BACKUP_KEY_FILE"
    sources = declarations
    sources["instance.json"]["secret_slots"]["backup"] = "/run/secrets/backup_key"
    sources["instance.json"]["settings"][key] = {"secret_slot": "backup"}
    assert compile_configuration(sources)["environment"][key] == "/run/secrets/backup_key"
    sources["instance.json"]["settings"]["LYRAFLOCK_AI_AI_TOKEN_CUSTODY_KEY"] = "private"
    with pytest.raises(ValueError, match="秘密正文"):
        compile_configuration(sources)


def test_common_compiler_rejects_broken_consumer_before_prepare(declarations: ConfigurationObject) -> None:
    sources = declarations
    sources["plugins.source.json"]["plugins"] = [{"plugin_id": "other"}]
    with pytest.raises(ValueError, match="plugin_deployment_record_invalid"):
        compile_configuration(sources)
    from pathlib import Path

    from deploy.control_plane.configuration_release import prepare_site
    with pytest.raises(ValueError, match="plugin_deployment_record_invalid"):
        prepare_site(Path("/unused"), sources)

def test_consumer_update_appends_model_and_preserves_existing_snapshots(declarations: ConfigurationObject) -> None:
    from deploy.control_plane.configuration_consumers import consumer_impact
    sources = declarations
    old = compile_configuration(sources)
    candidate = deepcopy(sources)
    first = candidate["models.json"]["bindings"][0]
    additional = {**first, "binding_ref": "new-chat", "model": "new"}
    candidate["models.json"]["services"][first["service_ref"]]["models"]["new"] = "new-model"
    candidate["models.json"]["bindings"].append(additional)
    new = compile_configuration(candidate)
    assert new["runtime_identity"]["chat"][:-1] == old["runtime_identity"]["chat"]
    assert "new-chat" in consumer_impact(old, new)["bindings"]
    candidate["models.json"]["bindings"][0]["access"]["endpoint"] += "/v2"
    with pytest.raises(ValueError, match="保留已有用途"):
        consumer_impact(old, {**new, "sources": candidate})


def test_registration_inherits_authorized_service_and_preserves_selection(declarations: ConfigurationObject) -> None:
    from agent_contracts.deployment.model_services import ChatModelRegistration
    from deploy.control_plane.configuration_consumers import consumer_impact
    sources = declarations
    models = sources["models.json"]
    first = models["bindings"][0]
    service = first["service_ref"]
    models["services"][service]["registration"] = {k: first[k] for k in ("access", "credential_slot")}
    old = compile_configuration(sources)
    form = ChatModelRegistration(service, "short-model", 8192)
    candidate = form.apply(sources)
    plan = compile_configuration(candidate)
    new = candidate["models.json"]["bindings"][-1]
    assert new["binding_ref"] in consumer_impact(old, plan)["bindings"]
    assert new["access"] == first["access"] and new["credential_slot"] == first["credential_slot"]
    assert plan["runtime_identity"]["chat"][:-1] == old["runtime_identity"]["chat"]
    assert plan["nodes"]["gpu"]["node_digest"] == old["nodes"]["gpu"]["node_digest"]
    assert new["parameters"]["options"]["context_length"] == "8192"
    assert form.apply(candidate) == candidate


def test_registration_only_uses_authorized_model_options(declarations: ConfigurationObject) -> None:
    """同一服务的两个兼容模板可独立配置，访问授权与实测窗口均不可覆盖。"""
    from agent_contracts.deployment.model_services import ChatModelRegistration

    sources = declarations
    models = sources["models.json"]
    first = models["bindings"][0]
    ref = first["service_ref"]
    flags = {"template_profile": "thinking", "tools": "false", "structured_output": "true"}
    registration = {k: first[k] for k in ("access", "credential_slot")}
    registration["model_options"] = {"short-model": flags}
    models["services"][ref]["registration"] = registration
    compile_configuration(sources)
    for name, expected in (("short-model", flags), ("ordinary", {})):
        candidate = ChatModelRegistration(ref, name, 8192).apply(sources)
        compile_configuration(candidate)
        binding = candidate["models.json"]["bindings"][-1]
        assert binding["parameters"]["options"] == {"context_length": "8192", **expected}
    for invalid in ({"context_length": "1024"}, {"tools": True}, {"endpoint_url": "unsafe"}):
        registration["model_options"] = {"short-model": invalid}
        with pytest.raises(ValueError, match="模型声明"):
            compile_configuration(sources)


def test_registration_keeps_ollama_native_parameters(declarations: ConfigurationObject) -> None:
    from agent_contracts.deployment.model_services import ChatModelRegistration

    sources = declarations
    models = sources["models.json"]
    first = models["bindings"][0]
    service = deepcopy(models["services"][first["service_ref"]])
    service["owner"]["container"] = "test-ollama"
    models["capacities"]["ollama-pool"] = {
        **models["capacities"][service["capacity_ref"]], "resource_identity": "ollama-device",
    }
    service.update(capacity_ref="ollama-pool", models={}, registration={
        "adapter": "ollama_native_http_v2", "credential_slot": None,
        "access": {"endpoint": "http://10.20.0.8/services/ollama/api/chat", "allowed_hosts": "10.20.0.8"},
    })
    models["services"]["ollama"] = service
    # 空服务的端点也须能用于实际聊天，不能在发现阶段才显露无效声明。
    access = service["registration"]["access"]
    endpoint = access["endpoint"]
    access["endpoint"] = endpoint + "/unused"
    with pytest.raises(ValueError, match="models.json.services.ollama.registration"):
        compile_configuration(sources)
    access["endpoint"] = endpoint
    initial = compile_configuration(sources)
    form = ChatModelRegistration("ollama", "tiny:7b", None)
    candidate = form.apply(sources)
    plan = compile_configuration(candidate)
    binding = candidate["models.json"]["bindings"][-1]
    assert binding["parameters"]["options"] == {} and binding["adapter"] == "ollama_native_http_v2"
    assert plan["runtime_identity"]["chat"][:-1] == initial["runtime_identity"]["chat"]
    assert form.apply(candidate) == candidate

    flags = {"tools": "true", "structured_output": "false"}
    service["registration"]["model_options"] = {"tiny:7b": flags}
    candidate = form.apply(sources)
    compile_configuration(candidate)
    assert candidate["models.json"]["bindings"][-1]["parameters"]["options"] == flags
    other = ChatModelRegistration("ollama", "text:7b", None).apply(sources)
    assert other["models.json"]["bindings"][-1]["parameters"]["options"] == {}
    for invalid in ({"template_profile": "standard"}, {"allowed_hosts": "untrusted"}, {"tools": "yes"}):
        service["registration"]["model_options"] = {"tiny:7b": invalid}
        with pytest.raises(ValueError, match="模型声明"):
            compile_configuration(sources)


def test_probe_reads_credentials_only_for_selected_model(
    declarations: ConfigurationObject, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.infrastructure import model_registration as registration
    plan = compile_configuration(declarations)
    reads = []
    def read(path: str, **kwargs: object) -> None:
        reads.append(path)
        return None
    monkeypatch.setattr(registration, "read_upstream_credential", read)
    ref = plan["runtime_identity"]["chat"][1]["model_ref"]
    assert (
        registration.describe_registered_model(registration.profile_for_probe(plan["environment"], ref)).model_ref
        == ref
    )
    assert reads == ["/run/secrets/secondary"]


@pytest.mark.skipif(sys.platform != "linux", reason="实例命令是安装在 Linux 宿主的 shell 入口")
def test_instance_operator_help_and_bound_compile_from_callers_directory(
    tmp_path: Path, declarations: ConfigurationObject
) -> None:
    from deploy.control_plane.configuration_activation import install_local_entry

    root = tmp_path / "example instance"
    root.mkdir()
    sources = declarations
    publish_files(root / "desired", sources)
    install_local_entry(root, root)

    def invoke(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run([root / "lyfk", *args], cwd=tmp_path,
                              env={key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
                              capture_output=True, check=False, timeout=30)

    help_result = invoke("--operator")
    assert help_result.returncode == 0 and b"lyfk [-h]" in help_result.stdout
    assert invoke("model", "-h").returncode == 2
    result = invoke("--operator", "config", "compile", "--output", "candidate")
    assert result.returncode == 0, result.stderr.decode()
    assert (tmp_path / "candidate" / "model-catalog.json").is_file()


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 目录同步")
def test_instance_entry_install_and_retry_confirm_directory_durability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """入口硬链接发布与同内容重试均须持久化最终名称，恢复不更换 inode 或其他控制器。"""
    from deploy.control_plane import configuration_activation as activation

    entry = tmp_path / "lyfk"
    content = activation.instance_entry_bytes(tmp_path)
    parent = tmp_path.stat()
    original = os.fsync
    unavailable = True
    attempts = 0
    # root 身份不属于目录耐久化断言；读取与硬链接仍使用真实文件。
    monkeypatch.setattr(activation, "read_trusted_root_regular_v1", lambda path, **_: path.read_bytes())

    def sync(descriptor: int) -> None:
        nonlocal attempts
        info = os.fstat(descriptor)
        if (info.st_dev, info.st_ino) == (parent.st_dev, parent.st_ino):
            attempts += 1
            if unavailable:
                raise OSError("entry directory sync unavailable")
        original(descriptor)

    monkeypatch.setattr(os, "fsync", sync)
    with pytest.raises(OSError, match="entry directory sync unavailable"):
        activation.install_local_entry(tmp_path, tmp_path)
    assert entry.read_bytes() == content and entry.stat().st_nlink == 1
    inode = entry.stat().st_ino
    with pytest.raises(OSError, match="entry directory sync unavailable"):
        activation.install_local_entry(tmp_path, tmp_path)
    unavailable = False
    activation.install_local_entry(tmp_path, tmp_path)
    assert attempts == 3 and entry.stat().st_ino == inode
    assert list(tmp_path.iterdir()) == [entry]
    entry.write_bytes(b"another controller")
    with pytest.raises(ValueError, match="其他控制器"):
        activation.install_local_entry(tmp_path, tmp_path)
    assert entry.read_bytes() == b"another controller" and attempts == 3


@pytest.fixture
def owned_directory() -> Iterator[Path]:
    """用测试专属、权限受控的空目录验证首装，退出后释放。"""
    import tempfile

    if sys.platform != "linux" or os.geteuid() != 0:
        pytest.skip("需要 Linux root 持有并保护完整目录链")
    with tempfile.TemporaryDirectory(dir="/root") as directory:
        yield Path(directory)


@pytest.mark.platform_linux
@pytest.mark.requires_root
@pytest.mark.parametrize("fault", ("none", "staged_pointer", "published_parent", "existing", "digest", "occupied"))
def test_instance_init_is_exclusive_and_durable(
    owned_directory: Path, declarations: ConfigurationObject, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    """首装核验审批摘要、目标和模型目录，发布不覆盖文件且必须完成目录同步。"""
    from deploy.control_plane import configuration_commands as commands
    from deploy.control_plane import configuration_release as release
    from deploy.control_plane.configuration_plan import frozen_products

    desired = owned_directory / "sources"
    publish_files(desired, declarations)
    root, plugin = owned_directory / "testing", owned_directory / "plugins"
    plugin.mkdir(mode=0o755)
    lock = owned_directory / "deployment.lock"
    lock.touch(mode=0o600)
    plan = compile_configuration(declarations)
    sha = plan["configuration_digest"]
    products = frozen_products(plan)
    host = {"node": "app", "plugin_dir": plugin}
    monkeypatch.setattr(release, "prepare_site", lambda *_: (plan, products, host))
    if fault == "existing":
        root.mkdir()
    catalog = plugin / "model-catalog.json"
    if fault == "occupied":
        catalog.write_bytes(b"do not replace")
    expected = "sha256:" + "0" * 64 if fault == "digest" else sha
    if fault in ("existing", "digest", "occupied"):
        with pytest.raises(ValueError):
            commands.initialize_instance(root, desired, expected, lock)
        assert root.exists() is (fault == "existing")
        if fault == "occupied":
            assert catalog.read_bytes() == b"do not replace"
        else:
            assert not catalog.exists()
        return

    original = os.fsync
    metadata = owned_directory.stat()

    def sync(descriptor: int) -> None:
        info = os.fstat(descriptor)
        if stat.S_ISDIR(info.st_mode) and (
            fault == "published_parent" and (info.st_dev, info.st_ino) == (metadata.st_dev, metadata.st_ino)
            or fault == "staged_pointer" and "active.json" in os.listdir(descriptor)
        ):
            raise OSError("configuration directory sync unavailable")
        original(descriptor)

    monkeypatch.setattr(os, "fsync", sync)
    if fault != "none":
        with pytest.raises(OSError, match="directory sync unavailable"):
            commands.initialize_instance(root, desired, expected, lock)
        assert root.exists() is (fault == "published_parent")
        if not root.exists():
            assert not catalog.exists()
            return
    else:
        result = commands.initialize_instance(root, desired, expected, lock)
        assert result["configuration_digest"] == sha and result["exit_code"] == 0
    assert read_json(root / "active.json")["configuration_digest"] == sha
    assert read_json(root / "receipts/runtime-owner.json") == {"deployment_lock": str(lock)}
    assert read_json(catalog) == plan["catalog"]
    assert not (plugin / "model-checks.json").exists()
    inode = (root / "lyfk").stat().st_ino
    with pytest.raises(ValueError, match="已存在"):
        commands.initialize_instance(root, desired, expected, lock)
    assert inode == (root / "lyfk").stat().st_ino


def test_cloned_hosts_resolve_registered_public_keys(
    declarations: ConfigurationObject, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import hashlib

    from agent_contracts.deployment import node_identity

    key = tmp_path / "ssh_host_ed25519_key.pub"
    machine_id = tmp_path / "machine-id"
    machine_id.write_text("a" * 32, encoding="ascii")
    monkeypatch.setattr(node_identity, "SSH_HOST_PUBLIC_KEY", key)
    monkeypatch.setattr(node_identity, "LINUX_MACHINE_ID", machine_id)
    nodes = declarations["instance.json"]["nodes"]
    public = {}
    for index, (name, node) in enumerate(nodes.items(), start=1):
        wire = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes([index]) * 32
        public[name] = b"ssh-ed25519 " + base64.b64encode(wire) + b" fixture\n"
        fingerprint = base64.b64encode(hashlib.sha256(wire).digest()).decode().rstrip("=")
        node["machine_id"] = "ssh-ed25519:SHA256:" + fingerprint
    plan = compile_configuration(declarations)
    identities = [node["machine_id"] for node in nodes.values()]
    for name, node in nodes.items():
        key.write_bytes(public[name])
        assert node_identity.local_node_identity(identities) == node["machine_id"]
        assert read_node_plan(plan["nodes"][name])["node"]["node"] == name
        wrong = next(other for other in nodes if other != name)
        with pytest.raises(ValueError, match="node_machine_not_registered"):
            read_node_plan(plan["nodes"][wrong])
    with pytest.raises(ValueError, match="node_identity_ambiguous"):
        node_identity.local_node_identity([*identities, machine_id.read_text()])
    machine_id.unlink()
    assert node_identity.local_node_identity(identities) == nodes[name]["machine_id"]
    key.write_bytes(b"ssh-ed25519 garbage\n")
    with pytest.raises(ValueError, match="node_ssh_host_key_invalid"):
        node_identity.local_node_identity(identities)


@pytest.mark.parametrize("state", ("running", "stopped", "paused", "restarting"))
def test_provider_script_runs_without_an_installed_release(
    declarations: ConfigurationObject, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    import json

    from deploy.control_plane import configuration_provider
    from deploy.control_plane.node_probe_script import remote_node_script

    plan = compile_configuration(declarations)
    package = plan["nodes"]["gpu"]
    original_read = Path.read_text

    def read_identity(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
        if path == Path("/etc/machine-id"):
            path = tmp_path / "identity"
        return original_read(path, encoding=encoding, errors=errors)

    (tmp_path / "identity").write_text(package["node"]["machine_id"], encoding="ascii")
    monkeypatch.setattr(Path, "read_text", read_identity)
    provider = next(iter(package["node"]["providers"].values()))
    output = ("c" * 64 + " " + provider["image"] + f" {str(state != 'stopped').lower()} "
              f"{str(state == 'paused').lower()} {str(state == 'restarting').lower()} "
              "2024-04-01T00:00:00Z healthy").encode()
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: output)
    script = remote_node_script(Path(configuration_provider.__file__), (), json.dumps(package))
    assert script.isascii()
    # 远端只有标准库。隔离临时安装的模块和程序替换的标准输入。
    import contextlib
    import io
    from unittest.mock import patch

    receipt = io.StringIO()
    with (
        patch.dict(sys.modules), patch.object(sys, "stdin"), patch.object(sys, "argv"),
        contextlib.redirect_stdout(receipt),
        pytest.raises(ValueError, match="provider_node_runtime_changed") if state != "running"
        else contextlib.nullcontext(),
    ):
        modules, marker, command = script.partition("sys.argv = ")
        assert marker
        namespace: dict[str, object] = {}
        exec(compile(modules, "<node-modules>", "exec"), namespace)
        with patch.object(sys.modules["scripts.operations.edge_security.engine_control"], "verify_engine") as verify:
            exec(compile(marker + command, "<node-receipt>", "exec"), namespace)
            verify.assert_called_once()
    if state != "running":
        assert not receipt.getvalue()
        return
    result = json.loads(receipt.getvalue())
    assert result["machine_id"] == package["node"]["machine_id"]
    assert set(result["roles"]) == set(package["node"]["providers"])


@pytest.mark.platform_linux
@pytest.mark.requires_root
@pytest.mark.parametrize("with_library", (False, True))
def test_oci_initializes_from_current_declarations_and_fixed_templates(
    owned_directory: Path, declarations: ConfigurationObject, with_library: bool,
    node_machine_id: str, external_embedding_images: dict[str, str],
) -> None:
    """从三份声明和实际文件编译、落盘、重读本机配置，不依赖运行中的服务。"""
    from agent_contracts.deployment.runtime_layout import (
        ISOLATED_KNOWLEDGE_RUN_LABEL,
        KNOWLEDGE_CANDIDATE_LOCK_PATH,
        PLUGIN_CONFIGURATION_RUNTIME_FILE,
        PLUGIN_CONFIGURATION_RUNTIME_ROOT,
        WORKBENCH_OCI_CONFIG_PATH,
    )
    from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
    from deploy.control_plane.configuration_activation import active_node
    from deploy.control_plane.configuration_commands import compile_instance, initialize_instance
    from deploy.control_plane.configuration_plan import product_bytes
    from deploy.node_services import read_project_template
    from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES

    root = owned_directory / "testing"
    desired, compiled = owned_directory / "inputs", owned_directory / "compiled"
    lock = owned_directory / "deployment.lock"
    lock.touch(mode=0o600)
    plugin_dir = owned_directory / "plugins"
    plugin_dir.mkdir()
    workbench = owned_directory / "workbench.json"
    model = declarations["models.json"]
    if with_library:
        owner = {**model["services"]["generation"]["owner"], "container": "embedding"}
        components = embedding_components()
        owner["image"] = next(k for k, v in external_embedding_images.items() if v == components["runtime_component"])
        model["services"]["embedding"] = {"owner": owner, "role": "embedding", "models": {}, "capacity_ref": "embed"}
        model["capacities"]["embed"] = {"admission": "upstream", "resource_identity": None,
                                        "slots": None, "lock_directory": None}
        model["knowledge_embedding"] = {"service_ref": "embedding", **components}
    instance = declarations["instance.json"]
    instance["settings"]["LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE"] = str(PLUGIN_CONFIGURATION_RUNTIME_FILE)
    instance["workbench"] = OciWorkbenchConfiguration.model_validate({
        "schema_version": 1, "storage_instance_id": root.name, "database_id": "testdb", "storage_generation": "first",
        "public_origin": "https://workbench.example.invalid",
        "knowledge_network": WORKBENCH_RESOURCES.network_plan if with_library else None,
        "data_network": "knowledge_data" if with_library else None,
        "embedding_network": "knowledge_embedding" if with_library else None,
    }).model_dump(mode="json")
    instance["services"]["workbench"] = {"roles": ["workbench"], "owner": {
        "kind": "managed", "node": "app", "project": "web", "service": "workbench",
    }}
    volumes = [
        {"type": "bind", "source": str(source), "target": str(target), "read_only": True}
        for source, target in ((plugin_dir, PLUGIN_CONFIGURATION_RUNTIME_ROOT), (workbench, WORKBENCH_OCI_CONFIG_PATH),
                               (CANDIDATE, KNOWLEDGE_CANDIDATE_LOCK_PATH))
        if with_library or target != KNOWLEDGE_CANDIDATE_LOCK_PATH
    ]
    template = {"name": root.name, "services": {"workbench": {
        "labels": {"com.lyraflock.instance": root.name, ISOLATED_KNOWLEDGE_RUN_LABEL: instance["run_ref"]},
        "environment": {}, "image": "workbench@sha256:" + "e" * 64, "volumes": volumes,
    }}}
    compose = owned_directory / "compose.json"
    compose.write_bytes(product_bytes(template))
    compose.chmod(0o600)
    instance["nodes"]["app"]["projects"]["web"] = {
        "file": str(compose), "sha256": "sha256:" + hashlib.sha256(compose.read_bytes()).hexdigest(),
    }
    publish_files(desired, declarations)
    expected = compile_instance(desired, compiled)["configuration_digest"]
    workbench.write_bytes((compiled / "workbench.json").read_bytes())
    (plugin_dir / "plugins.json").write_bytes((compiled / "plugins.json").read_bytes())
    result = initialize_instance(root, desired, expected, lock)
    path, sha = active_node(root)
    package = read_node_plan(read_json(path), node_machine_id)
    assert result["node_digest"] == package["node_digest"] and sha == expected
    project, = package["node"]["projects"]
    runtime = read_project_template(project)["services"]["workbench"]
    assert runtime["environment"] == read_json(compiled / "application-environment.json")
    assert runtime["volumes"] == volumes
    assert (str(KNOWLEDGE_CANDIDATE_LOCK_PATH) in package["node"]["runtime_files"]) is with_library
    assert (plugin_dir / "model-catalog.json").read_bytes() == (compiled / "model-catalog.json").read_bytes()
    assert not (plugin_dir / "model-checks.json").exists()
    assert stat.S_IMODE((root / "lyfk").stat().st_mode) == 0o700
    assert read_json(root / "desired/models.json") == model
