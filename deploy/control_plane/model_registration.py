"""从工作台的本地套接字受理模型注册，在宿主发布冻结配置并保存可重查回执。"""

from __future__ import annotations

import argparse
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from typing import BinaryIO

# 实例入口以隔离模式运行，固定从入口所属的发布加载宿主代码。
if __name__ == "__main__":
    source = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(source / "src"), str(source)]

from agent_contracts.deployment.instance_spec import (
    ConfigurationInputError,
    ConfigurationObject,
    decode_configuration_object,
    fields,
    identifier,
    image_digest,
)
from agent_contracts.deployment.model_services import ChatModelRegistration, registration_options
from agent_contracts.deployment.runtime_layout import MODEL_CATALOG_FILENAME
from agent_contracts.foundation.strict_json import canonical_json_bytes
from agent_contracts.runtime.model_configuration import (
    MAX_CHAT_CONTEXT_LENGTH,
    REGISTRATION_OPERATION_PATTERN,
    VLLM_CHAT_HTTP_PROVIDER_REF,
    chat_model_ref,
    is_registered_model_id,
)
from deploy.control_plane.configuration_activation import active_node
from deploy.control_plane.configuration_plan import publish_files, read_json
from deploy.control_plane.configuration_switch import write_json
from deploy.control_plane.configuration_transaction import frozen_sources
from deploy.node_services import read_node_plan, read_project_template
from scripts.common.repository_layout import REPOSITORY_ROOT


class RegistrationGenerationChanged(ConfigurationInputError):
    """管理员读取的授权清单已被其他发布替换。"""


@contextmanager
def _claim(directory: Path) -> Iterator[bool]:
    """同一申请同时只执行一次，进程退出后文件锁由内核释放。"""
    import fcntl

    with (directory / "worker.lock").open("a+b") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def _send(stream: BinaryIO, value: object) -> None:
    stream.write(canonical_json_bytes(value) + b"\n")
    stream.flush()


def _registration_request(value: object) -> ConfigurationObject:
    request = fields(value, "generation service_ref model_id", "registration")
    image_digest(request["generation"], "registration.generation")
    identifier(request["service_ref"], "registration.service_ref")
    if not is_registered_model_id(request["model_id"]):
        raise ConfigurationInputError("模型名无效")
    return request


def _receipt(directory: Path, state: str, message: str, model_ref: str | None = None,
             retry: ConfigurationObject | None = None) -> ConfigurationObject:
    receipt: ConfigurationObject = {"operation": directory.name, "state": state, "message": message}
    if model_ref is not None:
        receipt["model_ref"] = model_ref
    if retry is not None:
        receipt["retry_request"] = retry
    write_json(directory / "result.json", receipt)
    return receipt


def _active_workbench(path: Path, generation: str) -> ConfigurationObject:
    """只读活动分片及工作台所属项目，发现和实测无需重新编译整套实例。"""
    package = read_node_plan(read_json(path))
    node = package["node"]
    if node["scope"] != "application" or package["configuration_digest"] != generation:
        raise ConfigurationInputError("本机工作台分片与活动代不符")
    matches = [(project, name) for project in node["projects"] for name, roles in project["services"].items()
               if "workbench" in roles]
    if len(matches) != 1:
        raise ConfigurationInputError("活动分片缺少唯一工作台")
    project, service = matches[0]
    return {"web_project": read_project_template(project)["name"], "web_service": service,
            "docker_engine": node.get("docker_engine")}


def _service_probe(host: ConfigurationObject, sources: ConfigurationObject, service: str,
                   action: str, model_id: str = "") -> ConfigurationObject:
    registration = sources["models.json"]["services"].get(service, {}).get("registration")
    if not registration:
        raise ConfigurationInputError("所选服务未开放模型注册")
    slot = registration["credential_slot"]
    payload = {
        "action": action,
        "model_id": model_id,
        "adapter": registration.get("adapter", VLLM_CHAT_HTTP_PROVIDER_REF),
        "options": registration_options(registration),
        "credential_file": sources["instance.json"]["secret_slots"][slot] if slot else "",
    }
    from deploy.control_plane.configuration_release import application_probe

    return application_probe(host, payload, time.monotonic() + 12)


def _measure(host: ConfigurationObject, sources: ConfigurationObject, form: ConfigurationObject) -> int:
    result = _service_probe(host, sources, form["service_ref"], "measure", form["model_id"])
    size = result.get("context_length")
    if type(size) is int and 2 <= size <= MAX_CHAT_CONTEXT_LENGTH:
        return size
    status = result.get("http_status")
    if status == 404:
        raise ConfigurationInputError("所选服务未找到该模型，请核对服务和模型名")
    if status in (401, 403):
        raise ConfigurationInputError("模型服务拒绝访问，请核对该服务的凭据槽")
    raise ConfigurationInputError("工作台未能从该模型取得有效的上下文窗口")


def _publish_model(root: Path, directory: Path, form: ConfigurationObject, path: Path,
                   publication: str, journal: ConfigurationObject | None) -> str:
    baseline = frozen_sources(root, form["generation"])
    access = baseline["models.json"]["services"].get(form["service_ref"], {}).get("registration")
    if not access:
        raise ConfigurationInputError("所选服务未开放模型注册")
    adapter = access.get("adapter", VLLM_CHAT_HTTP_PROVIDER_REF)
    ref = chat_model_ref(adapter, form["model_id"])
    if journal:
        # 已冻结的发布按原实测值恢复；受理前失败的申请重新探测当前上游。
        size = journal["request"]["registration"]["context_length"]
    else:
        host = _active_workbench(path, form["generation"])
        size = _measure(host, baseline, form) if adapter == VLLM_CHAT_HTTP_PROVIDER_REF else None
    registration = ChatModelRegistration(form["service_ref"], form["model_id"], size)
    candidate = registration.apply(baseline)
    if candidate is baseline:
        if journal:
            raise ConfigurationInputError("冻结发布与登记绑定不一致")
        catalog = read_json(path.parent / MODEL_CATALOG_FILENAME)
        if catalog["configuration_digest"] != form["generation"]:
            raise ConfigurationInputError("模型目录与活动代不符")
        bindings = [
            b["binding_ref"]
            for svc in catalog["services"] if svc["service_ref"] == form["service_ref"]
            for b in svc["bindings"]
            if b["purpose"] == "chat" and b["policy_ref"] == ref
        ]
        if len(bindings) != 1:
            raise ConfigurationInputError("已有模型的对话绑定不唯一")
        from deploy.control_plane.configuration_release import verify_consumers

        verify_consumers(host, {"catalog": catalog, "configuration_digest": form["generation"]}, bindings)
        if active_node(root)[1] != form["generation"]:
            raise ConfigurationInputError("验证期间活动配置已变化，请刷新模型服务")
        return ref
    from deploy.control_plane.configuration_release import publish_release
    from deploy.control_plane.local_io import SubprocessCommandRunner
    from deploy.control_plane.planning import deployment_host_control_environment, load_release_runtime_policy

    runner = SubprocessCommandRunner(
        control_environment=deployment_host_control_environment(load_release_runtime_policy(REPOSITORY_ROOT))
    )
    with TemporaryDirectory(dir=directory) as staging:
        stage = Path(staging) / "candidate"
        publish_files(stage, candidate)
        result = publish_release(
            root, stage, None, form["generation"], publication, 120, runner,
            update_consumers=True, registration=registration,
        )
    if result["phase"] != "complete":
        raise ConfigurationInputError("工作台已恢复原配置，模型注册未完成")
    return ref


def _interrupted_receipt(root: Path, directory: Path) -> ConfigurationObject:
    """最后一次回执可能落后于发布日志，已提交的操作从冻结申请恢复结果。"""
    record = read_json(directory / "request.json")
    form = _registration_request(record["request"])
    operation = record.get("publication", directory.name)
    journal = root / "receipts" / f"publish-{operation}.json"
    publication = read_json(journal) if journal.exists() else None
    if publication and publication["phase"] == "complete":
        recorded = publication["request"].get("registration", {})
        if publication["expected"] != form["generation"] or any(recorded.get(k) != v for k, v in form.items()):
            raise ConfigurationInputError("发布日志与注册申请不一致")
        sources = frozen_sources(root, form["generation"], ("models.json",))
        service = sources["models.json"]["services"][form["service_ref"]]
        adapter = service["registration"].get("adapter", VLLM_CHAT_HTTP_PROVIDER_REF)
        return _receipt(directory, "registered", "模型已注册", chat_model_ref(adapter, form["model_id"]))
    return _receipt(directory, "failed", "注册处理已中断，可重试原申请", retry=form)


def _register(root: Path, command: ConfigurationObject, output: BinaryIO) -> None:
    """受理当前服务上的验证；同一申请共用回执，回退后重新发布使用新日志。"""
    form = _registration_request(command["request"])
    operation = "register-" + sha256(canonical_json_bytes(form)).hexdigest()[:40]
    directory = root / "receipts" / operation
    node, current = active_node(root)
    if current != form["generation"] and not directory.is_dir():
        raise RegistrationGenerationChanged("活动配置已变化，请刷新模型服务")
    directory.mkdir(mode=0o700, exist_ok=True)
    with _claim(directory) as owned:
        path = directory / "result.json"
        prior = read_json(path) if path.exists() else None
        if not owned:
            # 另一连接只有在申请已持久化后才可复用其编号。
            _send(output, prior if prior and prior["state"] == "pending" else {"error": "registration_busy"})
            return
        request_file = directory / "request.json"
        record = read_json(request_file) if request_file.exists() else {}
        publication = record.get("publication", operation)
        journal_file = directory.parent / f"publish-{publication}.json"
        journal = read_json(journal_file) if journal_file.exists() else None
        if current != form["generation"]:
            if not journal or current != journal["configuration_digest"] or journal["phase"] == "restored":
                raise RegistrationGenerationChanged("活动配置已变化，请刷新模型服务")
            if journal["phase"] == "complete":
                result = prior if prior and prior["state"] == "registered" else _interrupted_receipt(root, directory)
                _send(output, result)
                return
        elif journal and journal["phase"] == "complete":
            # 实例已回退到申请的原代。保留原发布日志，给本次发布独立的恢复编号。
            publication = "register-" + token_hex(20)
            record = {"request": form, "actor": command["actor"], "publication": publication}
            write_json(request_file, record)
            journal = None
        elif not record:
            write_json(request_file, {"request": form, "actor": command["actor"]})
        pending = _receipt(directory, "pending", "正在验证服务并发布模型")
        # Web 容器可能在发布中重建。持久化申请后先向页面返回编号，再独立完成发布。
        with suppress(BrokenPipeError, ConnectionResetError):
            _send(output, pending)
        try:
            ref = _publish_model(root, directory, form, node, publication, journal)
        except BlockingIOError:
            _receipt(directory, "failed", "另一项实例配置正在发布，请稍后重新提交")
        except ConfigurationInputError as error:
            _receipt(directory, "failed", str(error)[:256])
        except Exception as error:
            print("模型注册失败", operation, type(error).__name__, file=sys.stderr)
            _receipt(directory, "failed", "发布未完成，请核对实例状态后重试")
        else:
            _receipt(directory, "registered", "模型已注册", ref)


def handle(root: Path, command: ConfigurationObject, output: BinaryIO) -> None:
    """从活动实例列出服务、发现候选、受理注册或按申请编号查询回执。HTTP 账户授权由工作台执行。"""
    action = command.get("action")
    if action == "services":
        _, generation = active_node(root)
        services = frozen_sources(root, generation, ("models.json",))["models.json"]["services"]
        allowed = sorted(ref for ref, svc in services.items() if "registration" in svc)
        _send(output, {"generation": generation, "services": allowed})
        return
    if action == "discover":
        path, generation = active_node(root)
        if command.get("generation") != generation:
            raise RegistrationGenerationChanged("活动配置已变化，请刷新服务")
        sources = frozen_sources(root, generation, ("instance.json", "models.json"))
        service = command["service_ref"]
        registration = sources["models.json"]["services"].get(service, {}).get("registration")
        if not registration:
            raise ConfigurationInputError("所选服务未开放模型注册")
        host = _active_workbench(path, generation)
        adapter = registration.get("adapter", VLLM_CHAT_HTTP_PROVIDER_REF)
        try:
            result = _service_probe(host, sources, service, "discover")
        except ConfigurationInputError:
            result = {"status": "unavailable"}
        _send(output, {"provider_ref": adapter, "status": result["status"], "models": result.get("models", [])})
        return
    if action == "status":
        operation = command.get("operation")
        if not isinstance(operation, str) or not re.fullmatch(REGISTRATION_OPERATION_PATTERN, operation):
            raise ConfigurationInputError("注册回执编号无效")
        directory = root / "receipts" / operation
        try:
            result = read_json(directory / "result.json")
        except FileNotFoundError:
            _send(output, {"operation": operation, "state": "failed", "message": "未找到本实例的注册回执"})
            return
        if result["state"] == "pending":
            with _claim(directory) as owned:
                if owned:
                    # 独占锁证明原工作进程已退出；读取日志裁定它是否已提交。
                    result = read_json(directory / "result.json")
                    if result["state"] == "pending":
                        result = _interrupted_receipt(root, directory)
        _send(output, result)
        return
    if action != "register":
        raise ConfigurationInputError("注册操作无效")
    _register(root, command, output)


def main() -> None:
    """systemd 为每条已授权的本地连接启动独立进程。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--instance-root", required=True, type=Path)
    root = parser.parse_args().instance_root
    line = sys.stdin.buffer.readline(4097)
    try:
        if len(line) > 4096 or not line.endswith(b"\n"):
            raise ValueError
        handle(root, decode_configuration_object(line.decode("utf-8")), sys.stdout.buffer)
    except RegistrationGenerationChanged:
        _send(sys.stdout.buffer, {"error": "stale_generation"})
    except (ValueError, OSError, KeyError) as error:
        print("模型注册请求失败", type(error).__name__, file=sys.stderr)
        _send(sys.stdout.buffer, {"error": "无法读取注册服务或回执，请刷新后重试"})


if __name__ == "__main__":
    main()
