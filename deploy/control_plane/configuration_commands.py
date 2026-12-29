"""从本次声明编译配置并创建独立的 OCI 实例控制目录。"""

import os
import tempfile
from pathlib import Path

from agent_contracts.deployment.instance_spec import (
    CONFIGURATION_SCHEMA,
    ConfigurationInputError,
    ConfigurationObject,
    image_digest,
)
from agent_contracts.deployment.runtime_layout import (
    MODEL_CATALOG_FILENAME,
    MODEL_CHECKS_FILENAME,
    MODEL_GENERATION_FILENAME,
)
from deploy.control_plane.configuration_activation import install_local_entry
from deploy.control_plane.configuration_plan import (
    compile_configuration,
    frozen_products,
    product_bytes,
    publish_files,
    read_sources,
)
from deploy.control_plane.configuration_transaction import deployment_lock
from host_filesystem.directory_lock import locked_directory
from host_filesystem.durability import fsync_directory
from host_filesystem.file_identity import rename_noreplace_at_v1
from host_filesystem.model_projection import model_projection_generation
from runtime_control.capacity import ResourceCapacityUnavailable
from runtime_control.model_switch import MODEL_DRAIN_FILENAME
from runtime_control.resource_files import enable_capacity, require_capacity_directory
from scripts.common.native_configuration import install_native_products, require_native_directory


def compile_instance(desired: Path, output: Path) -> ConfigurationObject:
    """编译本次声明并输出可复核的配置摘要，不修改活动实例。"""
    plan = compile_configuration(read_sources(desired))
    products = frozen_products(plan)
    publish_files(output, products)
    return {"schema": CONFIGURATION_SCHEMA, "configuration_digest": plan["configuration_digest"],
            "products": sorted(products), "differences": [], "exit_code": 0}


def _prepare_runtime_files(host: ConfigurationObject, plan: ConfigurationObject) -> None:
    """只在新配置目录发布目录和选择器，协议结果由运行中的工作台核实。"""
    directory = Path(host["plugin_dir"])
    require_native_directory(directory)
    if any(os.path.lexists(directory / name) for name in (
        MODEL_CATALOG_FILENAME, MODEL_CHECKS_FILENAME, MODEL_GENERATION_FILENAME, MODEL_DRAIN_FILENAME,
    )):
        raise ConfigurationInputError("模型目录已有运行投影或维护标记")
    capacities = [
        (Path(host["locks"][cap["directory"]]), ref, cap["slots"])
        for ref, cap in plan["capacities"].items() if cap["directory"]
    ]
    try:
        for folder, _, _ in capacities:
            require_capacity_directory(folder)
            if any(folder.iterdir()):
                raise ConfigurationInputError("首装需要独立空容量目录")
        for folder, ref, slots in capacities:
            enable_capacity(folder, ref, slots)
    except ResourceCapacityUnavailable as error:
        raise ConfigurationInputError("容量目录或配额校验失败") from error
    catalog = product_bytes(plan["catalog"])
    marker = model_projection_generation(catalog, plan["configuration_digest"])
    install_native_products([
        (directory / MODEL_CATALOG_FILENAME, catalog, 0o444, 0, 0),
        (directory / MODEL_GENERATION_FILENAME, product_bytes(marker), 0o444, 0, 0),
    ])


def _publish_instance(
    root: Path, sources: ConfigurationObject, plan: ConfigurationObject, products: ConfigurationObject,
    host: ConfigurationObject, lock: Path,
) -> None:
    """先持久化本次配置，再原子登记新实例。目录已存在时由内核拒绝替换。"""
    sha = plan["configuration_digest"]
    owners = {node["machine_id"]: name for name, node in sources["instance.json"]["nodes"].items()}
    pointer = {"schema": "lyraflockActiveConfiguration/v1", "instance": root.name,
               "configuration_digest": sha, "nodes": owners}
    with tempfile.TemporaryDirectory(dir=root.parent, prefix=".initialize-") as tmp:
        stage = Path(tmp) / "instance"
        stage.mkdir(mode=0o700)
        publish_files(stage / "desired", sources)
        (stage / "generations").mkdir(mode=0o700)
        publish_files(stage / "generations" / sha[7:], products)
        publish_files(stage / "receipts", {"runtime-owner.json": {"deployment_lock": str(lock)}})
        if plan["relay"] is not None:
            runtime = stage / "runtime"
            runtime.mkdir(mode=0o755)
            relay = runtime / "relay"
            relay.mkdir(mode=0o755)
            from deploy.control_plane.configuration_switch import write_json

            write_json(relay / "relay.json", plan["relay"], 0o444)
            fsync_directory(runtime)
        install_local_entry(stage, root)
        with open(os.open(stage / "active.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            stream.write(product_bytes(pointer))
            stream.flush()
            os.fsync(stream.fileno())
        fsync_directory(stage)
        _prepare_runtime_files(host, plan)
        source = os.open(tmp, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            destination = os.open(root.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                rename_noreplace_at_v1(source, stage.name, destination, root.name)
                os.fsync(destination)
            finally:
                os.close(destination)
        finally:
            os.close(source)


def initialize_instance(root: Path, desired: Path, expected: str, lock: Path) -> ConfigurationObject:
    """按编译摘要创建配置，拒绝覆盖已有实例。服务启用和模型核验分别执行。"""
    from deploy.control_plane.configuration_release import prepare_site

    image_digest(expected, "expected")
    if not root.is_absolute() or root.resolve() != root or root == root.parent:
        raise ConfigurationInputError("实例管理根路径无效")
    require_native_directory(root.parent)
    with deployment_lock(lock), locked_directory(root.parent):
        if os.path.lexists(root):
            raise ConfigurationInputError("实例管理根已存在")
        sources = read_sources(desired)
        plan, products, host = prepare_site(root, sources)
        if plan["configuration_digest"] != expected:
            raise ConfigurationInputError("编译摘要与当前配置不符")
        _publish_instance(root, sources, plan, products, host, lock)
    return {"schema": CONFIGURATION_SCHEMA, "configuration_digest": expected,
            "node_digest": products["node-" + host["node"] + ".json"]["node_digest"],
            "differences": [], "exit_code": 0}
