"""核对模型窗口的受影响用途、真实内核许可、失败恢复与原生文件权限。"""

import asyncio
import hashlib
import json
import os
import stat
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self
from unittest.mock import AsyncMock, Mock

import pytest

from agent_contracts.deployment.instance_spec import (
    ConfigurationInputError,
    ConfigurationObject,
    decode_configuration_object,
)
from agent_contracts.runtime.model_configuration import chat_model_ref
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from deploy.control_plane.configuration_activation import instance_entry_bytes
from deploy.control_plane.configuration_release import guard_provider_receipts
from deploy.control_plane.configuration_switch import impact, run_window
from runtime_control.capacity import CapacitySelector, ResourceCapacityTimeout, ResourceLease, SwitchableFileCapacity
from runtime_control.model_switch import scope_is_open
from runtime_control.resource_files import enable_capacity, prepare_capacity


def test_capacity_impacts_all_and_only_shared_bindings() -> None:
    capacities = {name: {"admission": "runtime", "lock_directory": "/locks", "slots": 1}
                  for name in ("shared", "separate")}
    services = [{"service_ref": s, "capacity_ref": c, "bindings": [
        {"purpose": p, "policy_ref": s, "binding_ref": s}]} for s, c, p in (
            ("chat", "shared", "chat"), ("vision", "shared", "ocr"), ("other", "separate", "ocr"))]
    plan: ConfigurationObject = {
        "sources": {"models.json": {"capacities": capacities}, "instance.json": {}, "plugins.source.json": {}},
        "capacities": {"a": {"capacity_ref": "shared"}},
        "catalog": {"services": services},
    }
    changed = deepcopy(plan)
    changed["sources"]["models.json"]["capacities"]["shared"]["slots"] = 2
    change = impact(plan, changed)
    assert change["scopes"] == ["chat:chat", "ocr:vision"] and change["capacities"] == ["shared"]


def test_provider_receipt_must_be_for_candidate_generation(tmp_path: Path) -> None:
    image = "sha256:" + "d" * 64
    node = {
        "scope": "inference",
        "machine_id": "a" * 32,
        "projects": [],
        "providers": {"chat": {"image": image, "kind": "external"}},
    }
    plan = {"configuration_digest": "sha256:" + "b" * 64, "nodes": {"models": {"node": node, "node_digest": image}}}
    receipt: ConfigurationObject = {
        "schema": "lyraflockProviderObservation/v2",
        "node": "models",
        "machine_id": node["machine_id"],
        "configuration_digest": plan["configuration_digest"],
        "node_digest": image,
        "observed_at": datetime.now(UTC).isoformat(),
        "roles": {
            "chat": {
                "image": image,
                "health": "healthy",
                "container_id": "e" * 64,
                "started_at": "2024-04-01T00:00:01.000000000Z",
            }
        },
    }
    path = tmp_path / "node-models.json"
    path.write_text(json.dumps(receipt))
    guard_provider_receipts(plan, tmp_path)
    for key, invalid in (("container_id", "short"), ("health", "unhealthy"), ("started_at", "2100-01-01T00:00:00Z")):
        malformed = deepcopy(receipt)
        malformed["roles"]["chat"][key] = invalid
        path.write_text(json.dumps(malformed))
        with pytest.raises(ValueError, match="角色异常"):
            guard_provider_receipts(plan, tmp_path)
    receipt["configuration_digest"] = image
    path.write_text(json.dumps(receipt))
    with pytest.raises(ValueError, match="不是本次计划"):
        guard_provider_receipts(plan, tmp_path)


def test_protocol_probe_retries_synthetic_transport_but_rejects_wrong_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    from deploy.control_plane import configuration_release as release
    plan = {"configuration_digest": "test", "catalog": {"services": [
        {"bindings": [{"binding_ref": "embed", "purpose": "knowledge_embedding"}]}]}}
    results = iter([ValueError("transport"), "verified", "failed"])
    def observe(*args: object, **kwargs: object) -> ConfigurationObject:
        result = next(results)
        if isinstance(result, Exception):
            raise ConfigurationInputError("transport") from result
        return {"embed": {"result": result, "checked_at": "2026-01-01T00:00:00Z"}}
    monkeypatch.setattr(release, "application_probe", observe)
    assert release.verify_consumers({}, plan)["checks"]["embed"]["result"] == "verified"
    with pytest.raises(ValueError, match="身份不符"):
        release.verify_consumers({}, plan)


@pytest.fixture
def owned_directory() -> Iterator[Path]:
    if sys.platform != "linux" or os.geteuid() != 0:
        pytest.skip("需要 Linux root 持有并保护完整目录链")
    with tempfile.TemporaryDirectory(dir="/root") as location:
        yield Path(location)


@pytest.fixture
def portable_projection_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """替换 root 文件身份和部署锁端口；保留实际文件、摘要与发布状态机。"""
    from deploy import node_services
    from deploy.control_plane import configuration_activation as activation
    from deploy.control_plane import configuration_release as release
    from deploy.control_plane import configuration_switch as switching

    def replace_projection(path: Path, raw: bytes, mode: int) -> None:
        pending = path.with_name(path.name + ".pending")
        pending.write_bytes(raw)
        if os.name == "posix":
            pending.chmod(mode)
        pending.replace(path)

    monkeypatch.setattr(release, "replace_file", replace_projection)
    monkeypatch.setattr(switching, "replace_file", replace_projection)
    monkeypatch.setattr(release, "deployment_lock", lambda _: nullcontext())
    monkeypatch.setattr(release, "locked_directory", lambda _: nullcontext())
    monkeypatch.setattr(activation, "read_trusted_root_regular_v1", lambda path, **_: path.read_bytes())
    monkeypatch.setattr(node_services, "read_trusted_root_regular_v1", lambda path, **_: path.read_bytes())


@pytest.mark.platform_linux
@pytest.mark.requires_root
def test_physical_switch_keeps_original_inode_and_recovers(owned_directory: Path) -> None:
    directory = owned_directory
    ref = "test:shared"
    enable_capacity(directory, ref, 1)
    path, old = prepare_capacity(directory, ref, 1)
    inode = path.stat().st_ino
    _, new = prepare_capacity(directory, ref, 2)
    resource = SwitchableFileCapacity(ref, path)
    def acquire(seconds: float = .5) -> ResourceLease:
        deadline = time.monotonic() + seconds
        return asyncio.run(resource.acquire(ref, remaining=lambda: deadline - time.monotonic(), closing=lambda: False))
    def verify() -> None:
        assert not scope_is_open(str(directory / "plugins.json"), "chat:a")
        assert scope_is_open(str(directory / "plugins.json"), "ocr:b")
    def noop() -> None:
        pass
    def run(layouts: list[tuple[Path, str, CapacitySelector, CapacitySelector]], *, timeout: float = .4,
            verify: Callable[[], None] = verify, restore: Callable[[], None] = noop, recovering: bool = False) -> None:
        run_window(
            marker_dir=directory,
            operation="test",
            change={"scopes": ["chat:a"]},
            layouts=layouts,
            timeout=timeout,
            idle=lambda _: True,
            apply=noop,
            verify=verify,
            restore=restore,
            commit=noop,
            recovering=recovering,
        )

    layout = [(path, ref, old, new)]
    first = acquire()
    try:
        with pytest.raises(ValueError, match="排空超时"):
            run(layout, timeout=.05)
        assert scope_is_open(str(directory / "plugins.json"), "chat:a")
    finally:
        first.close()
    run(layout)
    both = [acquire(), acquire()]
    try:
        with pytest.raises(ResourceCapacityTimeout):
            acquire(.04)
    finally:
        for lease in both:
            lease.close()
    def broken() -> None:
        raise ValueError("probe failed")
    back = [(path, ref, new, old)]
    with pytest.raises(ValueError, match="probe failed"):
        run(back, verify=broken, restore=broken)
    assert not scope_is_open(str(directory / "plugins.json"), "chat:a")
    run(back, recovering=True)
    assert scope_is_open(str(directory / "plugins.json"), "chat:a") and path.stat().st_ino == inode
    assert json.loads(path.with_suffix(".capacity.json").read_bytes()) == old


@pytest.mark.platform_linux
@pytest.mark.requires_root
def test_native_generation_checks_frozen_bytes_before_install(owned_directory: Path, node_machine_id: str) -> None:
    from host_filesystem.model_projection import model_projection_generation, withdraw_model_projection
    from scripts.common.candidate_wheel import CandidateWheelError
    from scripts.common.native_configuration import (
        install_native_products,
        read_native_generation,
    )
    generation, destination = owned_directory / "generation", owned_directory / "config"
    generation.mkdir()
    destination.mkdir()
    env, plugin = destination / "formal.env", destination / "plugin-config/plugins.json"
    config = {"formal_environment_file": str(env), "application_instance_resources": {
        "instance_id": "example", "config_root": str(destination), "backend_uid": 12001, "backend_gid": 12001}}
    sha = "sha256:" + "b" * 64
    blobs = {"formal.env": ("LYRAFLOCK_AI_PLUGIN_CONFIGURATION_FILE=" + str(plugin) + "\n").encode(),
             "plugins.json": b'{"schema":2,"plugins":[]}', "model-capacities.json": b"{}",
             "workbench.json": json.dumps(config).encode(),
             "model-catalog.json": json.dumps({"configuration_digest": sha, "services": []}).encode()}
    for name, raw in blobs.items():
        (generation / name).write_bytes(raw)
    manifest = {"schema": "lyraflockNativeInputs/v1", "instance": "example", "configuration_digest": sha,
                "machine_id": node_machine_id,
                "files": {name: hashlib.sha256(raw).hexdigest() for name, raw in blobs.items()}}
    (generation / "native-inputs.json").write_text(json.dumps(manifest))
    projections = read_native_generation(generation, config).files
    assert not env.exists()
    install_native_products(projections)
    assert env.read_bytes() == blobs["formal.env"] and stat.S_IMODE(env.stat().st_mode) == 0o600
    assert plugin.stat().st_uid == 12001 and stat.S_IMODE(plugin.stat().st_mode) == 0o400
    assert stat.S_IMODE(plugin.with_name("model-catalog.json").stat().st_mode) == 0o444
    marker = plugin.with_name("model-generation.json")
    assert json.loads(marker.read_bytes()) == model_projection_generation(blobs["model-catalog.json"], sha)
    assert marker.stat().st_uid == 0 and stat.S_IMODE(marker.stat().st_mode) == 0o444
    withdraw_model_projection(plugin)
    assert not marker.exists() and plugin.read_bytes() == blobs["plugins.json"]
    assert plugin.with_name("model-catalog.json").read_bytes() == blobs["model-catalog.json"]
    with pytest.raises(CandidateWheelError, match="existing_projection_invalid"):
        install_native_products([projections[-1], (env, b"other", 0o600, 0, 0)])
    assert not marker.exists() and env.read_bytes() == blobs["formal.env"]
    install_native_products(projections)
    assert marker.exists()
    (generation / "formal.env").write_bytes(b"tampered")
    with pytest.raises(CandidateWheelError, match="projection_changed"):
        read_native_generation(generation, config)


@pytest.mark.parametrize("external", (False, True))
def test_native_proof_withdrawal_preserves_plugin_without_marker(tmp_path: Path, external: bool) -> None:
    from app.filesystem.local_paths import resolve_application_local_path
    from host_filesystem.model_projection import withdraw_model_projection

    root = tmp_path / "data"
    root.mkdir()
    plugin = resolve_application_local_path(
        str(tmp_path / "plugins.json") if external else "plugins.json",
        application_root=root, field_name="plugin_configuration_file",
    )
    plugin.write_bytes(b"independent plugin configuration")
    catalog = plugin.with_name("model-catalog.json")
    catalog.write_bytes(b"existing directory")
    withdraw_model_projection(plugin)
    assert plugin.read_bytes() == b"independent plugin configuration" and catalog.read_bytes() == b"existing directory"


@pytest.mark.platform_linux
@pytest.mark.requires_root
def test_publish_retry_uses_verified_frozen_sources(
    owned_directory: Path, node_machine_id: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_contracts.deployment.instance_spec import digest
    from deploy.control_plane import configuration_release as release
    from deploy.control_plane.configuration_plan import publish_files, read_json, read_sources
    from deploy.control_plane.configuration_switch import write_json
    from host_filesystem.model_projection import model_projection_generation

    root = owned_directory / "site"
    for directory in (root, root / "generations", root / "receipts", root / "plugin", root / "locks"):
        directory.mkdir(mode=0o700)
    lock = root / "deployment.lock"
    lock.touch(mode=0o600)
    write_json(root / "receipts/runtime-owner.json", {"deployment_lock": str(lock)})
    resource = "test:physical"
    cap = {"admission": "runtime", "lock_directory": str(root / "locks"), "slots": 1}
    before: ConfigurationObject = {
        "instance.json": {},
        "plugins.source.json": {},
        "models.json": {"capacities": {"gpu": cap}},
    }
    after = deepcopy(before)
    after["models.json"]["capacities"]["gpu"]["slots"] = 2
    old, new = digest(before), digest(after)
    selected = release._select_model_projection
    def select(directory: Path, plan: ConfigurationObject) -> None:
        assert read_json(root / "active.json")["configuration_digest"] == plan["configuration_digest"]
        selected(directory, plan)
    monkeypatch.setattr(release, "_select_model_projection", select)
    def compile_test(sources: ConfigurationObject) -> ConfigurationObject:
        slots = sources["models.json"]["capacities"]["gpu"]["slots"]
        binding = {"binding_ref": "text", "policy_ref": "model", "purpose": "chat"}
        service = {"service_ref": "text-service", "capacity_ref": "gpu", "admission": "runtime", "bindings": [binding]}
        return {"sources": sources, "configuration_digest": digest(sources),
                "nodes": {"local": {"node": {"scope": "application"}}}, "catalog": {"services": [service]},
                "capacities": {resource: {"capacity_ref": "gpu", "directory": str(root / "locks"), "slots": slots}}}

    def prepare_test(
        instance: Path, sources: ConfigurationObject, **kwargs: object
    ) -> tuple[ConfigurationObject, ConfigurationObject, dict[str, Any]]:
        plan = compile_test(sources)
        outputs = {"source-" + k: v for k, v in sources.items()}
        outputs["node-local.json"] = {"node_digest": digest(sources)}
        return plan, outputs, {"node": "local", "docker_engine": {}, "plugin_dir": root / "plugin",
                               "locks": {str(root / "locks"): root / "locks"}}
    monkeypatch.setattr(release, "active_configuration", lambda *args: {"differences": []})
    monkeypatch.setattr(release, "compile_configuration", compile_test)
    monkeypatch.setattr(release, "prepare_site", prepare_test)
    monkeypatch.setattr(release, "bind_active_engine", lambda _root, _engine, runner: runner)
    monkeypatch.setattr(release, "consumers_idle", lambda *args: True)
    monkeypatch.setattr(release, "manage_node_services", lambda *args, **kwargs: {"exit_code": 0})
    fail_next = True

    def verify(
        host: dict[str, Any], plan: ConfigurationObject, refs: list[str], **kwargs: object
    ) -> ConfigurationObject:
        nonlocal fail_next
        assert not scope_is_open(str(root / "plugin/plugins.json"), "chat:model")
        if fail_next and plan["configuration_digest"] == new:
            fail_next = False
            raise ValueError("synthetic probe failure")
        return {"configuration_digest": plan["configuration_digest"], "checks": {"text": {"result": "verified"}}}
    monkeypatch.setattr(release, "verify_consumers", verify)
    enable_capacity(root / "locks", resource, 1)
    publish_files(root / "generations" / old[7:], prepare_test(root, before)[1])
    publish_files(root / "desired", after)
    write_json(root / "active.json", {"schema": "lyraflockActiveConfiguration/v1", "instance": root.name,
                                      "configuration_digest": old, "nodes": {node_machine_id: "local"}})
    write_json(root / "plugin/model-checks.json", {"configuration_digest": old, "checks": {
        "independent": {"result": "verified"}}}, 0o444)
    def publish(expected: str, operation: str) -> ConfigurationObject:
        return release.publish_release(root, root / "desired", root / "receipts", expected, operation, 5,
                                       runner=Mock())
    from runtime_control.capacity import capacity_selector_path
    from runtime_control.model_switch import MODEL_DRAIN_FILENAME
    real_window = run_window
    def interrupted(**window: Any) -> None:
        write_json(window["marker_dir"] / MODEL_DRAIN_FILENAME, {"operation": window["operation"],
                   "scopes": window["change"]["scopes"]}, 0o444)
        window["phase_changed"]("applying")
        path, _, _, new_selector = window["layouts"][0]
        write_json(capacity_selector_path(path), new_selector, 0o444)
        raise SystemExit("interrupted after selecting candidate slots")
    monkeypatch.setattr(release, "run_window", interrupted)
    with pytest.raises(SystemExit, match="interrupted"):
        publish(old, "switch")
    assert read_json(root / "receipts/publish-switch.json")["phase"] == "applying"
    assert not scope_is_open(str(root / "plugin/plugins.json"), "chat:model")
    monkeypatch.setattr(release, "run_window", real_window)
    with pytest.raises(ValueError, match="synthetic probe failure"):
        publish(old, "switch")
    assert read_json(root / "active.json")["configuration_digest"] == old and read_sources(root / "desired") == after
    unexpected = deepcopy(after)
    unexpected["models.json"]["unpublished_edit"] = True
    write_json(root / "desired/models.json", unexpected["models.json"])
    assert publish(old, "switch")["phase"] == "complete"
    assert read_sources(root / "desired") == unexpected
    with pytest.raises(ValueError, match="其他发布"):
        publish(new, "switch")
    assert publish(old, "switch")["configuration_digest"] == new
    assert read_sources(root / "desired") == unexpected
    assert set(read_json(root / "plugin/model-checks.json")["checks"]) == {"independent", "text"}
    assert read_json(root / "plugin/model-generation.json") == model_projection_generation(
        (root / "plugin/model-catalog.json").read_bytes(), new)


@pytest.mark.usefixtures("portable_projection_files")
@pytest.mark.parametrize("failure", ("consumer", "capacity"))
def test_publish_resumes_interrupted_restore_before_reapplying_candidate(
    tmp_path: Path, node_machine_id: str, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """配置提交后证明失败且恢复中断，同号重试须先完成恢复，再接受后续操作。"""
    from agent_contracts.deployment.instance_spec import digest
    from deploy.control_plane import configuration_release as release
    from deploy.control_plane import configuration_switch as switching
    from deploy.control_plane.configuration_plan import publish_files, read_json, read_sources
    from deploy.control_plane.configuration_switch import write_json
    from host_filesystem.model_projection import model_projection_generation
    from runtime_control.capacity import capacity_selector_path
    from runtime_control.model_switch import MODEL_DRAIN_FILENAME

    root = tmp_path / "site"
    for directory in (root, root / "receipts", root / "generations", root / "plugin", root / "locks"):
        directory.mkdir(mode=0o700)
    lock = root / "deployment.lock"
    lock.touch()
    write_json(root / "receipts/runtime-owner.json", {"deployment_lock": str(lock)})
    before: ConfigurationObject = {"instance.json": {}, "plugins.source.json": {},
        "models.json": {"capacities": {}, "relay": {"routes": {"text": {"dial": "http://old"}}}}}
    if failure == "capacity":
        before["models.json"]["capacities"]["gpu"] = {
            "admission": "runtime", "lock_directory": str(root / "locks"), "slots": 1}
    after = deepcopy(before)
    after["models.json"]["relay"]["routes"]["text"]["dial"] = "http://new"
    if failure == "capacity":
        after["models.json"]["capacities"]["gpu"]["slots"] = 2
    old, new = digest(before), digest(after)

    def compile_plan(sources: ConfigurationObject) -> ConfigurationObject:
        sha = digest(sources)
        capacities = {"test:" + name: {"capacity_ref": name, "directory": cap["lock_directory"], "slots": cap["slots"]}
                      for name, cap in sources["models.json"]["capacities"].items()}
        return {"sources": sources, "configuration_digest": sha, "capacities": capacities,
            "relay": {"dial": sources["models.json"]["relay"]["routes"]["text"]["dial"]},
            "nodes": {"local": {"node": {"scope": "application"}}},
            "catalog": {"configuration_digest": sha, "services": [
                {"service_ref": "text", "capacity_ref": "gpu", "admission": "runtime" if capacities else "provider",
                 "bindings": [
                    {"purpose": "chat", "policy_ref": "text", "binding_ref": "text"}]}]}}

    def prepare(root: Path, sources: ConfigurationObject, **kwargs: object) -> tuple[
        ConfigurationObject, ConfigurationObject, ConfigurationObject
    ]:
        plan = compile_plan(sources)
        products = {"source-" + name: value for name, value in sources.items()}
        products["node-local.json"] = {"node_digest": plan["configuration_digest"]}
        return plan, products, {"node": "local", "docker_engine": {}, "plugin_dir": root / "plugin",
                               "locks": {str(root / "locks"): root / "locks"}}

    monkeypatch.setattr(release, "compile_configuration", compile_plan)
    monkeypatch.setattr(release, "prepare_site", prepare)
    monkeypatch.setattr(release, "bind_active_engine", lambda _root, _engine, runner: runner)
    monkeypatch.setattr(release, "active_configuration", lambda *_: {"differences": []})
    monkeypatch.setattr(release, "consumers_idle", lambda *_: True)
    running = "http://old"
    reloads: list[str] = []

    def reload(*args: Any, **kwargs: Any) -> None:
        nonlocal running
        running = args[-1]["dial"]
        reloads.append(running)

    def status(path: Path, action: str, *, expected_digest: str, **kwargs: object) -> dict[str, int]:
        assert action == "status"
        return {"exit_code": int(running != ("http://old" if expected_digest == old else "http://new"))}

    monkeypatch.setattr(release, "_reload", reload)
    monkeypatch.setattr(release, "manage_node_services", status)
    previous_unavailable = failure == "consumer"
    journal = root / "receipts/publish-switch.json"
    capacity_path = root / "locks/test.lock"
    if failure == "capacity":
        # 槽位所有权与 flock 在物理边界替换；实际 selector 写入和发布日志仍通过原状态机。
        monkeypatch.setattr(release, "prepare_capacity", lambda directory, ref, slots:
            (capacity_path, {"slots": slots}))
        monkeypatch.setattr(switching, "exclusive_capacity", lambda *_: nullcontext())
        write_json(capacity_selector_path(capacity_path), {"slots": 1}, 0o444)
        restoration_fails = True

        def write_with_interruption(path: Path, value: object, mode: int = 0o600) -> None:
            nonlocal restoration_fails
            if path == capacity_selector_path(capacity_path) and value == {"slots": 1}:
                assert read_json(journal)["phase"] == "restoring"
                if restoration_fails:
                    restoration_fails = False
                    raise OSError("old capacity selector unavailable during restore")
            write_json(path, value, mode)

        monkeypatch.setattr(switching, "write_json", write_with_interruption)

    def verify(
        host: ConfigurationObject, plan: ConfigurationObject, *args: object, **kwargs: object,
    ) -> ConfigurationObject:
        nonlocal previous_unavailable
        assert read_json(root / "plugin" / MODEL_DRAIN_FILENAME)["operation"] == "switch"
        if plan["configuration_digest"] == old and previous_unavailable:
            previous_unavailable = False
            raise ValueError("old consumer unavailable during restore")
        return {"configuration_digest": plan["configuration_digest"], "checks": {}}

    monkeypatch.setattr(release, "verify_consumers", verify)
    select = release._select_model_projection
    next_selection_fails = True

    def select_projection(directory: Path, plan: ConfigurationObject) -> None:
        nonlocal next_selection_fails
        assert read_json(root / "active.json")["configuration_digest"] == plan["configuration_digest"]
        if plan["configuration_digest"] == new and next_selection_fails:
            next_selection_fails = False
            raise OSError("selector unavailable after pointer commit")
        select(directory, plan)

    monkeypatch.setattr(release, "_select_model_projection", select_projection)
    for sources in (before, after):
        publish_files(root / "generations" / digest(sources)[7:], prepare(root, sources)[1])
    publish_files(root / "desired", after)
    write_json(root / "active.json", {"schema": "lyraflockActiveConfiguration/v1", "instance": "site",
        "configuration_digest": old, "nodes": {node_machine_id: "local"}})
    write_json(root / "plugin/model-catalog.json", compile_plan(before)["catalog"], 0o444)
    select(root / "plugin", compile_plan(before))

    def publish(*, receipts: bool = True) -> ConfigurationObject:
        return release.publish_release(root, root / "desired", root / "receipts" if receipts else None,
            old, "switch", 5, Mock())

    with pytest.raises((ValueError, OSError), match="unavailable during restore"):
        publish()
    assert read_json(journal)["phase"] == "restoring"
    assert read_json(root / "active.json")["configuration_digest"] == new
    assert running == ("http://old" if failure == "consumer" else "http://new")
    assert (root / "plugin" / MODEL_DRAIN_FILENAME).exists()
    if failure == "capacity":
        assert read_json(capacity_selector_path(capacity_path)) == {"slots": 2}
    restored = publish(receipts=False)
    assert restored["phase"] == "restored" and restored["exit_code"] == 1
    assert restored["configuration_digest"] == new and restored["expected"] == old
    restored_routes = ["http://new", "http://old", "http://old"] if failure == "consumer" else ["http://new", "http://old"]
    assert reloads == restored_routes
    assert read_json(root / "active.json")["configuration_digest"] == old
    assert not (root / "plugin" / MODEL_DRAIN_FILENAME).exists()
    assert read_json(root / "plugin/model-generation.json") == model_projection_generation(
        (root / "plugin/model-catalog.json").read_bytes(), old)
    if failure == "capacity":
        assert read_json(capacity_selector_path(capacity_path)) == {"slots": 1}
    assert read_sources(root / "desired") == after
    completed = publish()
    assert completed["phase"] == "complete" and completed["exit_code"] == 0
    assert publish() == completed
    assert reloads == [*restored_routes, "http://new"]


@pytest.mark.usefixtures("portable_projection_files")
@pytest.mark.parametrize("failure", (None, "expected", "frozen_source", "frozen_catalog", "registration",
                                    "foreign_drift", "consumer", "probe", "mounted_catalog"))
def test_projection_recovery_requires_current_frozen_inputs_and_actual_consumers(
    tmp_path: Path, node_machine_id: str, monkeypatch: pytest.MonkeyPatch, failure: str | None,
) -> None:
    """恢复只改变展示投影；当前代、冻结内容、非投影漂移和消费者失败均不能发布证明。"""
    from agent_contracts.deployment.instance_spec import digest
    from deploy.control_plane import configuration_release as release
    from deploy.control_plane.configuration_plan import SOURCE_FILES, product_bytes, publish_files, read_json
    from deploy.control_plane.configuration_switch import write_json
    from host_filesystem.model_projection import model_projection_generation

    root = tmp_path / "site"
    for directory in (root, root / "receipts", root / "generations", root / "plugin"):
        directory.mkdir(mode=0o700)
    lock = root / "deployment.lock"
    lock.touch(mode=0o600)
    write_json(root / "receipts/runtime-owner.json", {"deployment_lock": str(lock)})
    sources: ConfigurationObject = {name: {} for name in SOURCE_FILES}
    current = digest(sources)
    catalog = {"configuration_digest": current, "services": []}
    raw = product_bytes(catalog)
    plan = {"configuration_digest": current, "catalog": catalog}
    generation = root / "generations" / current[7:]
    target = "/run/plugin-config/model-catalog.json"
    catalog_sha = "sha256:" + hashlib.sha256(raw).hexdigest()
    compose = {"name": "site", "services": {"web": {"volumes": [
        {"type": "bind", "source": str(root / "plugin"), "target": "/run/plugin-config"}]}}}
    project = {"file": str(generation / "compose-site.json"), "services": {"web": ["workbench"]},
               "sha256": "sha256:" + hashlib.sha256(product_bytes(compose)).hexdigest()}
    publish_files(generation, {**{"source-" + name: value for name, value in sources.items()},
        "compose-site.json": compose,
        "model-catalog.json": catalog, "node-local.json": {"node": {"projects": [project], "runtime_files": {
            target: current if failure == "registration" else catalog_sha}}}})
    write_json(root / "active.json", {"schema": "lyraflockActiveConfiguration/v1", "instance": "site",
        "configuration_digest": current, "nodes": {node_machine_id: "local"}})
    if failure == "frozen_catalog":
        (generation / "model-catalog.json").write_bytes(raw + b"\n")
    paths = [root / "plugin" / name for name in ("model-catalog.json", "model-checks.json", "model-generation.json")]
    for path in paths:
        write_json(path, {"original": path.name}, 0o444)
    original = [path.read_bytes() for path in paths]
    monkeypatch.setattr(release, "compile_configuration", lambda data: {
        **plan, "configuration_digest": "sha256:" + "f" * 64 if failure == "frozen_source" else digest(data)})
    differences = ["runtime.model-catalog.json", "runtime.model-checks", "runtime.model-generation"]
    if failure == "foreign_drift":
        differences.append("runtime.capacity.shared")
    monkeypatch.setattr(release, "active_configuration", lambda *_: {"differences": differences})
    calls: list[bool] = []

    def status(*args: object, recovering_model_projections: bool = False, **kwargs: object) -> dict[str, int]:
        calls.append(recovering_model_projections)
        assert paths[-1].read_bytes() == original[-1]
        if not recovering_model_projections:
            assert paths[0].read_bytes() == raw
        return {"exit_code": int(failure == "consumer" or failure == "mounted_catalog" and len(calls) == 2)}

    monkeypatch.setattr(release, "manage_node_services", status)
    checks = {"configuration_digest": current, "checks": {}}
    verifier = Mock(return_value=checks, side_effect=ValueError("protocol unavailable") if failure == "probe" else None)
    monkeypatch.setattr(release, "verify_consumers", verifier)
    if failure:
        with pytest.raises(ValueError):
            release.restore_model_projections(root, "sha256:" + "e" * 64 if failure == "expected" else current, Mock())
        assert paths[-1].read_bytes() == original[-1]
        if failure != "mounted_catalog":
            assert [path.read_bytes() for path in paths] == original
        return
    result = release.restore_model_projections(root, current, Mock())
    assert result["exit_code"] == 0 and calls == [True, False]
    assert read_json(root / "active.json")["configuration_digest"] == current
    assert paths[0].read_bytes() == raw and read_json(paths[1]) == checks
    assert read_json(paths[2]) == model_projection_generation(raw, current)


@pytest.mark.platform_linux
@pytest.mark.requires_root
def test_capacity_status_reads_every_selected_member_without_repair(owned_directory: Path) -> None:
    from deploy.control_plane.configuration_switch import write_json
    from runtime_control.capacity import ResourceCapacityUnavailable, capacity_member_path, capacity_selector_path
    from runtime_control.resource_files import verify_capacity

    resource = "test:status"
    enable_capacity(owned_directory, resource, 1)
    path, selector = prepare_capacity(owned_directory, resource, 2)
    write_json(capacity_selector_path(path), selector, 0o444)
    with pytest.raises(ResourceCapacityUnavailable, match="count_mismatch"):
        verify_capacity(owned_directory, resource, 1)
    verify_capacity(owned_directory, resource, 2)
    selected = capacity_member_path(path, 2)
    missing = selected.with_name(selected.name + ".slot-01")
    missing.unlink()
    with pytest.raises(FileNotFoundError):
        verify_capacity(owned_directory, resource, 2)
    assert not missing.exists()


def test_invalid_draft_does_not_hide_active_drift(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from deploy.control_plane import configuration_status as status
    monkeypatch.setattr(status, "active_configuration", lambda *_: {
        "configuration_digest": "active", "services": {"chat": {}}, "differences": ["runtime.capacity.gpu"]})
    result = status.configuration_status(tmp_path, Mock())
    assert result["configuration_digest"] == "active" and result["desired_digest"] is None
    assert result["services"] == {"chat": {}} and result["exit_code"] == 1
    assert result["differences"] == ["runtime.capacity.gpu", "desired.invalid"]


@pytest.mark.platform_linux
@pytest.mark.requires_root
@pytest.mark.parametrize("previous_marker", (False, True))
def test_model_change_restore_recovers_original_bytes_and_absence(owned_directory: Path, previous_marker: bool) -> None:
    from deploy.control_plane.configuration_transaction import restore_files, snapshot_files
    from host_filesystem.managed_file import replace_file

    entry = owned_directory / "settings.json"
    catalog = owned_directory / "model-catalog.json"
    marker = owned_directory / "model-generation.json"
    replace_file(entry, b"before", 0o700)
    if previous_marker:
        replace_file(marker, b"original proof", 0o444)
    files = {entry: 0o700, catalog: 0o444, marker: 0o444}
    baseline = snapshot_files(files)
    replace_file(entry, b"after", 0o700)
    replace_file(catalog, b"candidate", 0o444)
    replace_file(marker, b"candidate proof", 0o444)
    restore_files(files, baseline)
    restore_files(files, baseline)
    assert entry.read_bytes() == b"before" and not catalog.exists()
    assert marker.read_bytes() == b"original proof" if previous_marker else not marker.exists()

def test_consumer_projects_only_replaces_changed_workbench_service(monkeypatch: pytest.MonkeyPatch) -> None:
    from deploy.control_plane import configuration_consumers as consumers
    old_image, new_image, data_image = ("sha256:" + c * 64 for c in "abc")
    project = {"file": "/old/compose-app.json", "services": {"web": ["workbench"], "db": ["postgres"]}}
    target = {**project, "file": "/new/compose-app.json"}
    original: ConfigurationObject = {
        "name": "site",
        "services": {"web": {"image": old_image, "environment": {}}, "db": {"image": data_image}},
    }
    updated = deepcopy(original)
    updated["services"]["web"]["environment"] = {"LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_REF": "served"}
    monkeypatch.setattr(consumers, "read_project_template", lambda p: deepcopy(original))
    args = ({"projects": [project]}, {"projects": [target]}, {"compose-app.json": updated})
    assert consumers.consumer_projects(*args, restart_web=False) == {"site": ["web"]}
    for service in ("web", "db"):
        other = deepcopy(updated)
        other["services"][service]["image"] = new_image
        with pytest.raises(ValueError, match="不能改变软件镜像"):
            consumers.consumer_projects(args[0], args[1], {"compose-app.json": other}, restart_web=False)


def test_embedding_probe_distinguishes_protocol_failure_from_transient_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
    from knowledge_base.ports.embedding import (
        EmbeddingResponseV1,
        EmbeddingServiceUnavailable,
        EmbeddingUpstreamUnavailable,
    )
    from lyraflock_server.oci import model_verification as verification
    from scripts.common.repository_layout import REPOSITORY_ROOT

    active = installed_embedding_profile_v1()
    lock = REPOSITORY_ROOT / "docs/knowledge_base/contract/candidate-lock.json"
    monkeypatch.setattr(verification, "KNOWLEDGE_CANDIDATE_LOCK_PATH", lock)
    monkeypatch.setattr(OciWorkbenchConfiguration, "load", Mock())
    embeddings = Mock(aclose=AsyncMock(), embed_single=AsyncMock())
    monkeypatch.setattr(verification, "create_embedding_client_v1", Mock(return_value=embeddings))
    use = {"purpose": "knowledge_embedding", "model_id": active.model_component}
    embeddings.embed_single.return_value = EmbeddingResponseV1(vector=(1.0,) + (0.0,) * (active.dimension - 1))
    assert asyncio.run(verification.probe(use))["result"] == "verified"
    embeddings.embed_single.return_value = EmbeddingResponseV1(vector=(1.0,) * active.dimension)
    assert asyncio.run(verification.probe(use))["result"] == "failed"
    embeddings.embed_single.return_value = EmbeddingResponseV1(vector=(1.0,))
    assert asyncio.run(verification.probe(use))["result"] == "failed"
    embeddings.embed_single.side_effect = EmbeddingUpstreamUnavailable("http_status_rejected")
    assert asyncio.run(verification.probe(use))["result"] == "failed"
    embeddings.embed_single.side_effect = EmbeddingServiceUnavailable("service_unavailable")
    with pytest.raises(EmbeddingServiceUnavailable):
        asyncio.run(verification.probe(use))
    assert embeddings.aclose.await_count == 5


@pytest.mark.parametrize(("adapter", "endpoint", "catalog", "body"), [
    ("vllm_chat_http_v1", "/services/a/v1/chat/completions", "/services/a/v1/models", {"data": [{"id": "text"}]}),
    ("ollama_native_http_v2", "/services/b/api/chat", "/services/b/api/tags",
     {"models": [{"name": "text"}, {"name": "unusable;name"}]}),
])
def test_registration_discovers_models_using_the_bound_endpoint(
    monkeypatch: pytest.MonkeyPatch, adapter: str, endpoint: str, catalog: str, body: ConfigurationObject,
) -> None:
    import httpx2

    from lyraflock_server.oci import model_verification as verification
    from safe_upstream import SafeUpstreamJsonClient

    async def upstream(request: httpx2.Request) -> httpx2.Response:
        assert (request.method, request.url.path, request.content) == ("GET", catalog, b"")
        return httpx2.Response(200, json=body)
    monkeypatch.setattr(verification, "SafeUpstreamJsonClient",
                        lambda: SafeUpstreamJsonClient(transport=httpx2.MockTransport(upstream)))
    command = {"adapter": adapter, "options": {"endpoint_url": "http://10.20.0.8" + endpoint,
               "allowed_hosts": "10.20.0.8", "allowed_ip_cidrs": "10.20.0.8/32"}}
    assert asyncio.run(verification.discover_models(command, None)) == {"models": ["text"], "status": "available"}


@pytest.mark.platform_linux
@pytest.mark.requires_root
def test_interrupted_model_registration_recovers_committed_receipt_or_original_request(owned_directory: Path) -> None:
    import io

    from deploy.control_plane import model_registration as registration
    from deploy.control_plane.configuration_plan import SOURCE_FILES, publish_files
    from deploy.control_plane.configuration_switch import write_json

    generation = "sha256:" + "a" * 64
    operation = "register-" + "b" * 40
    directory = owned_directory / "receipts" / operation
    directory.mkdir(parents=True)
    request = {"generation": generation, "service_ref": "native", "model_id": "example:latest"}
    write_json(directory / "request.json", {"request": request, "actor": "admin"})
    models = {"services": {"native": {"registration": {"adapter": "ollama_native_http_v2"}}}}
    (owned_directory / "generations").mkdir()
    publish_files(owned_directory / "generations" / generation[7:],
                  {"source-" + k: models if k == "models.json" else {} for k in SOURCE_FILES})

    def status() -> ConfigurationObject:
        registration._receipt(directory, "pending", "已受理")
        output = io.BytesIO()
        registration.handle(owned_directory, {"action": "status", "operation": operation}, output)
        return decode_configuration_object(output.getvalue().decode("utf-8"))

    assert status()["retry_request"] == request
    publication = "register-" + "c" * 40
    write_json(directory / "request.json", {"request": request, "actor": "admin", "publication": publication})
    write_json(directory.parent / f"publish-{publication}.json", {"phase": "complete", "expected": generation,
               "request": {"registration": {**request, "context_length": None}}})
    result = status()
    assert result["state"] == "registered" and result["model_ref"] == chat_model_ref(
        "ollama_native_http_v2", request["model_id"])
    assert "retry_request" not in result


@pytest.mark.platform_linux
@pytest.mark.requires_root
def test_register_revalidates_active_binding_and_keeps_committed_publication_after_config_change(
    owned_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import BytesIO

    from deploy.control_plane import model_registration as registration
    from deploy.control_plane.configuration_plan import read_json
    from deploy.control_plane.configuration_switch import write_json

    baseline, target, other = ("sha256:" + digit * 64 for digit in "abc")
    form = {"generation": baseline, "service_ref": "chat", "model_id": "Qwen"}
    current = baseline
    (owned_directory / "receipts").mkdir()
    monkeypatch.setattr(registration, "active_node", lambda root: (root / "node.json", current))
    publish = Mock(return_value="model-ref")
    monkeypatch.setattr(registration, "_publish_model", publish)

    def call(**command: object) -> ConfigurationObject:
        output = BytesIO()
        registration.handle(owned_directory, command, output)
        return decode_configuration_object(output.getvalue().decode("utf-8"))

    request = {"action": "register", "request": form, "actor": "administrator"}
    accepted = call(**request)
    operation = accepted["operation"]
    assert call(**request) == accepted and publish.call_count == 2
    directory = owned_directory / "receipts" / operation
    with registration._claim(directory):
        assert call(**request) == {"error": "registration_busy"}
    current = other
    with pytest.raises(registration.RegistrationGenerationChanged):
        call(**request)
    with pytest.raises(registration.RegistrationGenerationChanged):
        call(**{**request, "request": {**form, "model_id": "other"}})
    assert list(directory.parent.iterdir()) == [directory]
    assert call(action="status", operation=operation)["state"] == "registered"
    journal = directory.parent / f"publish-{operation}.json"
    published = {"phase": "complete", "expected": baseline, "configuration_digest": target,
                 "request": {"registration": {**form, "context_length": 8192}}}
    write_json(journal, published)
    current = target
    assert call(**request)["state"] == "registered" and publish.call_count == 2
    current = baseline
    assert call(**request)["state"] == "pending"
    new_publication = read_json(directory / "request.json")["publication"]
    assert new_publication != operation and publish.call_args.args[-2:] == (new_publication, None)
    assert read_json(journal) == published


def test_ollama_probe_uses_registered_stream_identity_and_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    from lyraflock_server.oci import model_verification as verification
    from model_gateway.providers.ollama import compile_ollama_model_provider_profile
    from tests.unit.model_gateway.test_ollama_protocol import _ollama_settings
    profile = compile_ollama_model_provider_profile(_ollama_settings())
    monkeypatch.setattr(verification, "profile_for_probe", lambda *_: profile)
    event = {"model": profile.model_id, "done": True, "done_reason": "stop",
             "message": {"role": "assistant", "content": "OK"}}
    class Client:
        async def __aenter__(self) -> Self:
            return self
        async def __aexit__(self, *args: object) -> None:
            pass

        async def post_ndjson_objects(
            self,
            url: str,
            payload: ConfigurationObject,
            *,
            receive: Callable[[ConfigurationObject], Awaitable[None]],
            **kwargs: object,
        ) -> None:
            assert url == profile.endpoint_url and payload["model"] == profile.model_id
            await receive(event)

    monkeypatch.setattr(verification, "SafeUpstreamJsonClient", Client)
    use = {"purpose": "chat", "policy_ref": "selected"}
    reason, content = "stop", "OK"
    assert asyncio.run(verification.probe(use))["result"] == "verified"
    for terminal, reason, content in [(False, "stop", "OK"), (True, "", "OK"), (True, "stop", "")]:
        event.update(done=terminal, done_reason=reason, message={"role": "assistant", "content": content})
        assert asyncio.run(verification.probe(use))["result"] == "failed"

@pytest.mark.usefixtures("portable_projection_files")
@pytest.mark.parametrize(("phase", "marker_owner"), (
    ("applying", "switch"), ("restoring", "switch"), ("prepared", "switch"),
    ("applying", None), ("restoring", None), ("applying", "another"), ("fresh", None),
))
def test_consumer_publish_resumes_drained_stage_without_running_workbench(
    tmp_path: Path, node_machine_id: str, monkeypatch: pytest.MonkeyPatch, phase: str, marker_owner: str | None,
) -> None:
    """持久阶段和同号关闭标记允许恢复已停止的消费者，尚未排空或标记丢失时仍查询在途工作。"""
    from agent_contracts.deployment.instance_spec import digest
    from deploy.control_plane import configuration_consumers as consumers
    from deploy.control_plane import configuration_release as release
    from deploy.control_plane.configuration_plan import publish_files, read_json
    from deploy.control_plane.configuration_switch import write_json
    from runtime_control.model_switch import MODEL_DRAIN_FILENAME

    root = tmp_path / "site"
    for directory in (root, root / "receipts", root / "generations", root / "plugin"):
        directory.mkdir(mode=0o700)
    lock = root / "deployment.lock"
    lock.touch()
    write_json(root / "receipts/runtime-owner.json", {"deployment_lock": str(lock)})
    before: ConfigurationObject = {"instance.json": {
        "nodes": {"local": {"scope": "application", "projects": {"web": {"image": "fixed"}}}}, "secret_slots": {}},
        "models.json": {"services": {}, "capacities": {}, "bindings": []}, "plugins.source.json": {}}
    after = deepcopy(before)
    after["models.json"]["bindings"].append({"binding_ref": "chat", "purpose": "chat"})
    old, new = digest(before), digest(after)

    def compile_plan(sources: ConfigurationObject) -> ConfigurationObject:
        sha = digest(sources)
        return {"sources": sources, "configuration_digest": sha, "capacities": {}, "plugins": {},
            "nodes": {"local": {"node": {"scope": "application"}}},
            "catalog": {"configuration_digest": sha, "services": [{"service_ref": "model", "bindings": [
                {"binding_ref": "chat", "policy_ref": "chat", "purpose": "chat"}]}]}}

    def prepare(root: Path, sources: ConfigurationObject, **kwargs: object) -> tuple[
        ConfigurationObject, ConfigurationObject, ConfigurationObject
    ]:
        plan = compile_plan(sources)
        products = {"source-" + name: value for name, value in sources.items()}
        products["node-local.json"] = {"node_digest": plan["configuration_digest"], "node": {}}
        return plan, products, {"node": "local", "docker_engine": {}, "plugin_dir": root / "plugin",
                               "web_project": "site", "web_service": "web"}

    monkeypatch.setattr(release, "compile_configuration", compile_plan)
    monkeypatch.setattr(release, "prepare_site", prepare)
    monkeypatch.setattr(release, "bind_active_engine", lambda _root, _engine, runner: runner)
    monkeypatch.setattr(release, "active_configuration", lambda *_: {"differences": []})
    monkeypatch.setattr(release, "read_trusted_root_regular_v1", lambda path, **_: path.read_bytes())
    update = consumers.ConsumerUpdate({"site": ["web"]}, [], {}, root / "plugin/plugins.json", {}, {})
    monkeypatch.setattr(consumers.ConsumerUpdate, "prepare", Mock(return_value=update))
    for sources in (before, after):
        publish_files(root / "generations" / digest(sources)[7:], prepare(root, sources)[1])
    publish_files(root / "desired", after)
    write_json(root / "active.json", {"schema": "lyraflockActiveConfiguration/v1", "instance": root.name,
        "configuration_digest": old, "nodes": {node_machine_id: "local"}})
    entry = instance_entry_bytes(root)
    (root / "lyfk").write_bytes(entry)
    (root / "lyfk").chmod(0o700)
    journal = root / "receipts/publish-switch.json"
    if phase != "fresh":
        publish_files(journal.with_suffix(".inputs"), {"edited.json": after,
            "checks.json": {"configuration_digest": old, "checks": {}}})
        write_json(journal, {"phase": phase, "expected": old, "configuration_digest": new,
            "affected": consumers.consumer_impact(compile_plan(before), compile_plan(after)),
            "request": {"action": "add-models", "deployment_lock": str(lock)}})
    marker = root / "plugin" / MODEL_DRAIN_FILENAME
    if marker_owner is not None:
        write_json(marker, {"operation": marker_owner, "scopes": ["chat:chat"]}, 0o444)
    queries: list[list[str]] = []
    applied: list[str] = []
    clock = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: clock)

    def docker(_host: object, arguments: list[str], *args: object, **kwargs: object) -> bytes:
        queries.append(arguments)
        if phase == "fresh":
            return b"c" * 64 if arguments[0] == "ps" else b'{"pending":0}'
        assert arguments[:2] == ["ps", "-q"]
        return b""

    def manage(path: Path, action: str, *, expected_digest: str, **kwargs: Any) -> dict[str, int]:
        if action == "apply":
            assert kwargs["recreate"] == {"site": ["web"]}
            assert kwargs["wait_budget"]() > 0
            assert read_json(marker) == {"operation": "switch", "scopes": ["chat:chat"]}
            applied.append(expected_digest)
        return {"exit_code": 0}

    def verify(
        host: ConfigurationObject, plan: ConfigurationObject, *args: object, **kwargs: object,
    ) -> ConfigurationObject:
        assert applied == [plan["configuration_digest"]]
        return {"configuration_digest": plan["configuration_digest"], "checks": {}}

    monkeypatch.setattr(release, "_docker", docker)
    monkeypatch.setattr(release, "manage_node_services", manage)
    monkeypatch.setattr(consumers, "manage_node_services", manage)
    monkeypatch.setattr(release, "verify_consumers", verify)
    def publish() -> ConfigurationObject:
        return release.publish_release(root, root / "desired", root / "receipts", old, "switch", 5,
                                       Mock(spec=["run"]), update_consumers=True)
    if phase != "fresh" and (phase == "prepared" or marker_owner != "switch"):
        message = "另一项模型切换" if marker_owner == "another" else "运行服务不唯一"
        with pytest.raises(ValueError, match=message):
            publish()
        assert not applied and bool(queries) is (marker_owner != "another")
        assert read_json(journal)["phase"] == phase
        return
    result = publish()
    target = old if phase == "restoring" else new
    assert applied == [target] and not marker.exists()
    assert [args[0] for args in queries] == (["ps", "exec"] if phase == "fresh" else [])
    assert read_json(root / "active.json")["configuration_digest"] == target
    assert result["phase"] == ("restored" if phase == "restoring" else "complete")


@pytest.mark.parametrize("operation", ("verify", "drain"))
@pytest.mark.parametrize("exhausted", (False, True))
def test_model_probe_discovery_and_commands_share_the_remaining_window(
    monkeypatch: pytest.MonkeyPatch, operation: str, exhausted: bool,
) -> None:
    """容器定位、候选身份查询和实际探针共用窗口；定位耗尽预算后不再发起下一条命令。"""
    import subprocess

    from deploy.control_plane import configuration_release as release

    clock = 100.0
    deadline = 101.0
    calls: list[tuple[str, float]] = []

    def run(arguments: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        nonlocal clock
        assert arguments[1:3] == ["--host", "unix:///run/probe/engine.sock"]
        action = arguments[3]
        timeout = options["timeout"]
        assert 0 < timeout <= deadline - clock
        calls.append((action, timeout))
        clock += 1.0 if exhausted else 0.2
        if action == "ps":
            raw = b"c" * 64
        elif operation == "drain":
            raw = b'{"pending":0}'
        else:
            raw = b'{"chat":{"result":"verified","checked_at":"2026-12-09T00:00:00Z"}}'
        return subprocess.CompletedProcess(arguments, 0, raw, b"")

    monkeypatch.setattr(time, "monotonic", lambda: clock)
    monkeypatch.setattr(subprocess, "run", run)
    from scripts.operations.edge_security import runtime as host_runtime
    monkeypatch.setattr(host_runtime, "host_control_environment", lambda paths: {"PATH": "/usr/bin"})
    monkeypatch.setattr(release, "resolve_host_control_executable", lambda env, name: "/usr/bin/" + name)
    host = {"web_project": "site", "web_service": "web",
            "docker_engine": {"endpoint": "unix:///run/probe/engine.sock", "systemd_unit": "probe.service",
                              "engine_id": "probe-engine"}}
    plan = {"configuration_digest": "current", "catalog": {"services": [{"bindings": [
        {"binding_ref": "chat", "purpose": "chat"}]}]}}

    def observe() -> object:
        if operation == "drain":
            return release.consumers_idle(host, ["chat:model"], False, deadline - clock)
        return release.verify_consumers(host, plan, deadline=deadline)

    if exhausted:
        with pytest.raises(ValueError, match="发布窗口"):
            observe()
        assert [action for action, _ in calls] == ["ps"]
    else:
        assert observe()
        assert [action for action, _ in calls] == ["ps", "exec"]
        assert all(first[1] > second[1] for first, second in zip(calls, calls[1:], strict=False))


@pytest.mark.platform_linux
@pytest.mark.requires_root
@pytest.mark.parametrize("slots", [1, 3])
def test_no_model_admission_without_the_published_gate(owned_directory: Path, slots: int) -> None:
    """同一容量组中门锁丢失时，无论剩余槽位是否完好都不能继续请求上游。"""
    from runtime_control.capacity import ResourceCapacityUnavailable

    resource = "shared:strict"
    enable_capacity(owned_directory, resource, slots)
    path, _ = prepare_capacity(owned_directory, resource, slots)
    controller = SwitchableFileCapacity(resource, path)
    gate = path
    gate.unlink()
    with pytest.raises(ResourceCapacityUnavailable):
        asyncio.run(controller.acquire(resource, remaining=lambda: 2, closing=lambda: False))
    with pytest.raises((ResourceCapacityUnavailable, FileNotFoundError)):
        enable_capacity(owned_directory, resource, slots)
    assert not gate.exists()


@pytest.mark.platform_linux
@pytest.mark.requires_root
@pytest.mark.parametrize("change", ["slot", "selector", "manifest", "duplicate", "unexpected", "raw_gate"])
def test_model_admission_rejects_damaged_current_capacity(owned_directory: Path, change: str) -> None:
    """丢失或篡改登记材料后，运行、安装和切换均须拒绝使用及自动补建。"""
    from runtime_control.capacity import ResourceCapacityUnavailable, capacity_member_path, capacity_selector_path

    resource = "shared:current"
    enable_capacity(owned_directory, resource, 1)
    gate, _ = prepare_capacity(owned_directory, resource, 1)
    controller = SwitchableFileCapacity(resource, gate)
    acquired = asyncio.run(controller.acquire(resource, remaining=lambda: 2, closing=lambda: False))
    acquired.close()
    selector = capacity_selector_path(gate)
    manifest = capacity_member_path(gate, 1)
    slot = manifest.with_name(manifest.name + ".slot-00")
    if change == "slot":
        slot.unlink()
    elif change == "manifest":
        manifest.unlink()
    elif change == "selector":
        selector.unlink()
    elif change == "duplicate":
        selector.write_bytes(b'{"slots":1,"slots":1}\n')
    elif change == "unexpected":
        selector.write_bytes(b'{"slots":1,"unknown":false}\n')
    else:
        for path in [selector, manifest, slot]:
            path.unlink()
    before = {p: (p.stat().st_ino, p.read_bytes()) for p in owned_directory.iterdir() if p.is_file()}
    with pytest.raises(ResourceCapacityUnavailable):
        asyncio.run(controller.acquire(resource, remaining=lambda: 2, closing=lambda: False))
    for action in (enable_capacity, prepare_capacity):
        with pytest.raises((ResourceCapacityUnavailable, FileNotFoundError, ValueError)):
            action(owned_directory, resource, 1)
    assert {p: (p.stat().st_ino, p.read_bytes()) for p in owned_directory.iterdir() if p.is_file()} == before


@pytest.mark.platform_linux
@pytest.mark.requires_root
@pytest.mark.parametrize("slots", [1, 2])
def test_application_and_worker_share_one_capacity_gate(owned_directory: Path, slots: int) -> None:
    """另一解释器不能突破共享容量，取得和归还许可都以实际调用为准。"""
    import subprocess
    import sys

    resource = "model:two-process"
    enable_capacity(owned_directory, resource, slots)
    gate, _ = prepare_capacity(owned_directory, resource, slots)
    controller = SwitchableFileCapacity(resource, gate)
    child = """
import asyncio
import sys
import time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from runtime_control.capacity import ResourceCapacityTimeout, SwitchableFileCapacity

async def check():
    resource = sys.argv[3]
    controller = SwitchableFileCapacity(resource, Path(sys.argv[2]))
    deadline = time.monotonic() + 0.2
    try:
        lease = await controller.acquire(resource, remaining=lambda: deadline - time.monotonic(), closing=lambda: False)
    except ResourceCapacityTimeout:
        print("busy")
    else:
        lease.close()
        print("available")

asyncio.run(check())
"""

    def probe() -> str:
        return subprocess.run(
            [sys.executable, "-IB", "-c", child, str(Path(__file__).resolve().parents[3] / "src"), str(gate), resource],
            check=True, capture_output=True, timeout=10, text=True,
        ).stdout.strip()

    held: list[ResourceLease] = []
    try:
        for _ in range(slots):
            held.append(asyncio.run(controller.acquire(resource, remaining=lambda: 1, closing=lambda: False)))
        assert probe() == "busy"
        held.pop().close()
        assert probe() == "available"
    finally:
        for lease in held:
            lease.close()
