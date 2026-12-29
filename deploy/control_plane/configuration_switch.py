"""按实际服务和准入容量计算切换范围，以持久标记、原子投影和有界等待控制切换。"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Literal

from agent_contracts.deployment.instance_spec import ConfigurationInputError, ConfigurationObject
from agent_contracts.foundation.strict_json import canonical_json_bytes
from deploy.control_plane.configuration_plan import read_json
from host_filesystem.durability import fsync_directory
from host_filesystem.managed_file import replace_file
from runtime_control.capacity import CapacitySelector, capacity_selector_path
from runtime_control.model_switch import MODEL_DRAIN_FILENAME
from runtime_control.resource_files import _require_existing_member


def write_json(path: Path, value: object, mode: int = 0o600) -> None:
    replace_file(path, canonical_json_bytes(value) + b"\n", mode)


def impact(previous: ConfigurationObject, candidate: ConfigurationObject) -> ConfigurationObject:
    """运行中的模型窗口仅变更真实中继地址和受管席位。其他交付走实例软件发布。"""
    before, after = previous["sources"], candidate["sources"]
    if any(before[k] != after[k] for k in ("instance.json", "plugins.source.json")):
        raise ConfigurationInputError("在线模型切换不能代为变更应用发布或其他插件")
    old, new = before["models.json"], deepcopy(after["models.json"])
    changed_caps, rerouted = set(), set()
    for ref, cap in new["capacities"].items():
        if ref in old["capacities"] and cap["slots"] != old["capacities"][ref]["slots"]:
            if cap["admission"] != "runtime" or not cap["lock_directory"]:
                raise ConfigurationInputError("容量切换需要调用端共同挂载的准入目录")
            changed_caps.add(ref)
            cap["slots"] = old["capacities"][ref]["slots"]
    old_routes = old.get("relay", {}).get("routes", {})
    for ref, route in new.get("relay", {}).get("routes", {}).items():
        if ref in old_routes and route["dial"] != old_routes[ref]["dial"]:
            rerouted.add(ref)
            route["dial"] = old_routes[ref]["dial"]
    if new != old:
        raise ConfigurationInputError("模型协议、权重、凭据或客户端授权路径变化须重新发布消费者")
    if changed_caps - {c["capacity_ref"] for c in candidate["capacities"].values()}:
        raise ConfigurationInputError("变更的容量没有实际调用端槽位")
    services_by_ref = {svc["service_ref"]: svc for svc in candidate["catalog"]["services"]}
    if any(not services_by_ref[ref]["bindings"] for ref in rerouted):
        raise ConfigurationInputError("服务换址前须登记消费者与协议探针")
    drained_caps = changed_caps | {services_by_ref[ref]["capacity_ref"] for ref in rerouted
                                  if services_by_ref[ref]["admission"] == "runtime"}
    refs, scopes, services = set(), set(), set(rerouted)
    for svc in candidate["catalog"]["services"]:
        if svc["capacity_ref"] not in drained_caps and svc["service_ref"] not in rerouted:
            continue
        services.add(svc["service_ref"])
        for use in svc["bindings"]:
            if use["purpose"] not in ("chat", "ocr"):
                raise ConfigurationInputError("知识索引绑定需要并行索引验收")
            scopes.add(use["purpose"] + ":" + use["policy_ref"])
            refs.add(use["binding_ref"])
    return {"capacities": sorted(changed_caps), "routes": sorted(rerouted), "services": sorted(services),
            "scopes": sorted(scopes), "bindings": sorted(refs)}


@contextmanager
def exclusive_capacity(path: Path, resource: str, deadline: float) -> Iterator[None]:
    """排空所有真实调用后才允许变更容量，等锁期间门锁文件不得换绑。"""
    import fcntl

    body = (resource + "\n").encode("ascii")
    _require_existing_member(path, body)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                wait_for_drain(deadline)
        _require_existing_member(path, body)
        if not os.path.samestat(os.fstat(fd), path.lstat()):
            raise ConfigurationInputError("模型容量门锁在排空期间发生变化")
        yield
    finally:
        os.close(fd)


def wait_for_drain(deadline: float) -> None:
    left = deadline - time.monotonic()
    if left <= 0:
        raise ConfigurationInputError("受影响用途排空超时")
    time.sleep(min(.15, left))


def run_window(
    *,
    marker_dir: Path,
    operation: str,
    change: ConfigurationObject,
    layouts: list[tuple[Path, str, CapacitySelector, CapacitySelector]],
    timeout: float,
    idle: Callable[[float], bool],
    apply: Callable[[], None],
    verify: Callable[[], None],
    restore: Callable[[], None],
    commit: Callable[[], None],
    phase_changed: Callable[[Literal["applying", "restoring"]], None] | None = None,
    recovering: bool = False,
    restoring: bool = False,
) -> None:
    """同一操作按已记录阶段继续发布或回退，恢复失败时保留关闭标记和操作身份。"""
    marker = marker_dir / MODEL_DRAIN_FILENAME
    ownership = {"operation": operation, "scopes": change["scopes"]}
    if marker.exists() and read_json(marker) != ownership:
        raise ConfigurationInputError("另一项模型切换尚未恢复")
    write_json(marker, ownership, 0o444)
    reopen = False
    deadline = time.monotonic() + timeout
    try:
        with ExitStack() as held:
            mutated = False
            try:
                while not idle(max(.01, deadline - time.monotonic())):
                    wait_for_drain(deadline)
                for path, ref, _, _ in sorted(layouts):
                    held.enter_context(exclusive_capacity(path, ref, deadline))
                if time.monotonic() >= deadline:
                    raise ConfigurationInputError("受影响用途排空超时")
                if restoring:
                    if phase_changed is not None:
                        phase_changed("restoring")
                    for path, _, old, _ in layouts:
                        write_json(capacity_selector_path(path), old, 0o444)
                    restore()
                    reopen = True
                    return
                if phase_changed is not None:
                    phase_changed("applying")
                mutated = True
                for path, _, _, new in layouts:
                    write_json(capacity_selector_path(path), new, 0o444)
                apply()
                verify()
                if time.monotonic() >= deadline:
                    raise ConfigurationInputError("模型切换核验超过发布窗口")
                commit()
                reopen = True
            except BaseException:
                if restoring or recovering and not mutated:
                    raise
                if mutated:
                    if phase_changed is not None:
                        phase_changed("restoring")
                    for path, _, old, _ in layouts:
                        write_json(capacity_selector_path(path), old, 0o444)
                    restore()
                reopen = True
                raise
    finally:
        if reopen:
            marker.unlink()
            fsync_directory(marker_dir)
