"""投影 Docker mirror，并核验项目专用 Buildx/BuildKit 身份与配置。"""

from __future__ import annotations

import ipaddress
import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol
from urllib.parse import urlsplit

from agent_contracts.deployment.configuration import DEPLOYMENT_SAFE_REFERENCE_PATTERN_TEXT

_BUILDX_LIST_COMMAND: Final[tuple[str, ...]] = (
    "docker",
    "buildx",
    "ls",
    "--no-trunc",
    "--format",
    "json",
)
_BUILDX_VERSION_COMMAND: Final[tuple[str, ...]] = ("docker", "buildx", "version")
_DOCKER_REGISTRY_MIRRORS_COMMAND: Final[tuple[str, ...]] = (
    "docker",
    "info",
    "--format",
    "{{json .RegistryConfig.Mirrors}}",
)
_BUILDX_VERSION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
)
_DOCKER_LIST_FORMAT: Final[str] = "{{json .}}"
# 正式部署只允许 root Docker 的固定 Unix socket；创建和身份复核共同消费，禁止登记证据指向另一 daemon。
PROJECT_BUILDER_DOCKER_ENDPOINT: Final[str] = "unix:///var/run/docker.sock"
# BuildKit daemon 容器所连 bridge 不能替代 RUN worker 网络；创建参数和身份解析共同冻结该值。
PROJECT_BUILDKITD_WORKER_NETWORK: Final[str] = "bridge"
PROJECT_BUILDKITD_WORKER_NETWORK_FLAG: Final[str] = (
    f"--oci-worker-net={PROJECT_BUILDKITD_WORKER_NETWORK}"
)
# Buildx 0.35 的 docker-container driver 以登记 node 名生成容器名；该外部适配只允许存在于本模块。
_BUILDX_DRIVER_CONTAINER_PREFIX: Final[str] = "buildx_buildkit_"
_BUILDKIT_STATE_DESTINATION: Final[str] = "/var/lib/buildkit"
_COMPOSE_LABEL_PREFIX: Final[str] = "com.docker.compose."
_SAFE_NODE_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(
    DEPLOYMENT_SAFE_REFERENCE_PATTERN_TEXT
)
_FULL_CONTAINER_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}")
_FULL_IMAGE_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")
_PINNED_IMAGE_REFERENCE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[^@\s]+@sha256:[0-9a-f]{64}"
)
_WORKER_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"[^\s]{8,256}")
_BUILDKIT_WORKER_LABEL_PREFIX: Final[str] = "org.mobyproject.buildkit.worker."
_BUILDKIT_CONFIG_PATH: Final[str] = "/etc/buildkit/buildkitd.toml"
# Buildx 0.35 会在 docker-container driver 未显式声明任何 daemon entitlement 时，
# 为隔离的 driver 网络自动追加 network.host 的“可申请能力”。正式 build argv 不传
# ``--allow network.host``，因此构建步骤并未获得该能力；这里仍精确冻结实际 daemon argv，
# 同时拒绝 security.insecure、额外参数、重复项和顺序漂移。
_BUILDX_AUTOMATIC_NETWORK_HOST_ENTITLEMENT_FLAG: Final[str] = (
    "--allow-insecure-entitlement=network.host"
)
_PROJECT_BUILDKITD_CONTAINER_COMMAND: Final[tuple[str, ...]] = (
    "--config",
    _BUILDKIT_CONFIG_PATH,
    PROJECT_BUILDKITD_WORKER_NETWORK_FLAG,
    _BUILDX_AUTOMATIC_NETWORK_HOST_ENTITLEMENT_FLAG,
)
_MAX_REGISTRY_MIRRORS: Final[int] = 16
_MAX_REGISTRY_MIRROR_LENGTH: Final[int] = 2048
_MAX_BUILDKIT_CONFIG_BYTES: Final[int] = 64 * 1024
_MAX_BUILDX_LIST_BYTES: Final[int] = 256 * 1024
_REQUIRED_BUILDKIT_WORKER_LABELS: Final[frozenset[str]] = frozenset(
    {
        f"{_BUILDKIT_WORKER_LABEL_PREFIX}executor",
        f"{_BUILDKIT_WORKER_LABEL_PREFIX}snapshotter",
    }
)


class _CommandResult(Protocol):
    """身份解析所需的最小外部命令结果。"""

    @property
    def returncode(self) -> int:
        """返回外部进程退出码。"""

        ...

    @property
    def stdout(self) -> str:
        """返回已经受控解码的标准输出。"""

        ...

    @property
    def stderr(self) -> str:
        """返回已经受控解码的标准错误。"""

        ...


class BuildxIdentityCommandRunner(Protocol):
    """Buildx 身份解析使用的无 shell 命令边界。"""

    def run(
        self,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        check: bool = True,
    ) -> _CommandResult:
        """执行拆分后的命令并返回结构化结果。

        参数:
            args（Sequence[str]）表示已由身份适配器闭合的无 shell 命令。
            cwd（Path | None）表示可选工作目录。
            env（Mapping[str, str] | None）表示可选完整环境映射。
            check（bool）表示是否由运行器对非零退出码抛出异常。

        返回:
            _CommandResult: 包含退出码及受控解码输出的最小命令结果。
        """

        ...


class BuildxIdentityError(ValueError):
    """Buildx 登记或 BuildKit 容器证据缺失、非法或发生漂移。"""


class BuildxWorkerNetworkDriftError(BuildxIdentityError):
    """BuildKit daemon 启动命令（含 worker bridge 与 entitlement）发生漂移。"""


class BuildkitRegistryConfigError(ValueError):
    """Docker registry mirror 无法安全投影为专用 BuildKit 配置。"""


@dataclass(frozen=True, slots=True)
class BuildkitRegistryConfig:
    """保存不对外展示端点的 BuildKit registry 配置投影。"""

    _mirrors: tuple[str, ...] = field(repr=False)

    @property
    def mirror_count(self) -> int:
        """返回已验证镜像源数量，不暴露其地址。

        返回:
            int: 当前语义投影包含的镜像源数。
        """

        return len(self._mirrors)

    def rendered_bytes(self) -> bytes:
        """生成只供受控临时文件写入的规范 TOML。

        返回:
            bytes: 保持 Engine 优先级顺序的 UTF-8 BuildKit 配置。
        """

        mirrors = ", ".join(json.dumps(item) for item in self._mirrors)
        return (f'[registry."docker.io"]\n  mirrors = [{mirrors}]\n').encode()

    def matches_document(self, document: object) -> bool:
        """判断容器内 TOML 是否精确等于当前镜像源投影。

        参数:
            document（object）表示从唯一 BuildKit 容器读取并解析的未信任 TOML 根值。

        返回:
            bool: 根结构、docker.io 键和镜像源有序列表均精确相等时为真。
        """

        return document == {"registry": {"docker.io": {"mirrors": list(self._mirrors)}}}


def _registry_config_error() -> BuildkitRegistryConfigError:
    """生成不携带 registry 地址或宿主配置值的稳定异常。

    返回:
        BuildkitRegistryConfigError: 可安全进入诊断链的固定错误。
    """

    return BuildkitRegistryConfigError("Docker registry mirror 不能形成受控 BuildKit 配置")


def _normalized_registry_mirror(value: object) -> str:
    """把 Docker Engine 的 HTTPS mirror URL 收口为 BuildKit authority。

    参数:
        value（object）表示 ``docker info`` 返回的单个未信任 mirror 值。

    返回:
        str: 已移除协议和根斜杠、可直接写入 BuildKit mirror 列表的 authority。

    异常:
        BuildkitRegistryConfigError: URL 含明文协议、凭据、路径、歧义主机或非法端口时抛出。
    """

    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_REGISTRY_MIRROR_LENGTH
        or value != value.strip()
        or any(character.isspace() or ord(character) < 32 for character in value)
    ):
        raise _registry_config_error()
    try:
        parsed = urlsplit(value)
        port = parsed.port
        hostname = parsed.hostname
    except ValueError as exc:
        raise _registry_config_error() from exc
    if (
        parsed.scheme.casefold() != "https"
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or port == 0
        or "%" in hostname
    ):
        raise _registry_config_error()
    try:
        normalized_hostname = hostname.encode("idna").decode("ascii").casefold()
    except UnicodeError as exc:
        raise _registry_config_error() from exc
    try:
        ipaddress.ip_address(normalized_hostname)
    except ValueError:
        labels = normalized_hostname.split(".")
        if len(normalized_hostname) > 253 or any(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) is None
            for label in labels
        ):
            raise _registry_config_error() from None
    authority = (
        f"[{normalized_hostname}]"
        if ":" in normalized_hostname
        else normalized_hostname
    )
    if port is not None:
        authority = f"{authority}:{port}"
    return authority


def resolve_engine_buildkit_registry_config(
    runner: BuildxIdentityCommandRunner,
) -> BuildkitRegistryConfig:
    """从 Docker Engine 实际 mirror 投影专用 BuildKit 的最小 registry 配置。

    Docker API 未配置 mirror 时可能返回 ``null`` 或空数组，两者统一投影为空集合。返回对象的公开
    表示只有数量；原始地址仅在内存与 root-only 临时配置中短暂存在。

    参数:
        runner（BuildxIdentityCommandRunner）表示执行固定 ``docker info`` 查询的无 shell 边界。

    返回:
        BuildkitRegistryConfig: 保持 Engine 优先级顺序的受控语义投影。

    异常:
        BuildkitRegistryConfigError: 查询失败、JSON 非闭集或任一 URL 不安全时抛出。
    """

    result = runner.run(_DOCKER_REGISTRY_MIRRORS_COMMAND, check=False)
    if result.returncode != 0:
        raise _registry_config_error()
    try:
        raw_mirrors = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise _registry_config_error() from exc
    # Docker Engine 未配置 registry mirror 时可能投影为 JSON null；它与空数组具有相同业务语义。
    # 在进入列表闭集校验前完成一次协议归一化，避免默认宿主被误判为配置损坏。
    if raw_mirrors is None:
        raw_mirrors = []
    if (
        not isinstance(raw_mirrors, list)
        or len(raw_mirrors) > _MAX_REGISTRY_MIRRORS
    ):
        raise _registry_config_error()
    mirrors: list[str] = []
    for raw_mirror in raw_mirrors:
        authority = _normalized_registry_mirror(raw_mirror)
        if authority in mirrors:
            raise _registry_config_error()
        mirrors.append(authority)

    config = BuildkitRegistryConfig(tuple(mirrors))
    content = config.rendered_bytes()
    if len(content) > _MAX_BUILDKIT_CONFIG_BYTES:
        raise _registry_config_error()
    return config


def project_builder_registry_config_matches(
    runner: BuildxIdentityCommandRunner,
    *,
    container_id: str,
    expected: BuildkitRegistryConfig,
) -> bool:
    """比较唯一 BuildKit 容器内配置与当前 Engine mirror 的语义投影。

    参数:
        runner（BuildxIdentityCommandRunner）表示执行精确容器内只读查询的无 shell 边界。
        container_id（str）表示已由 Buildx 身份解析器闭合的完整容器 ID。
        expected（BuildkitRegistryConfig）表示从当前 Engine mirror 生成的期望配置。

    返回:
        bool: 对象身份、命令、大小、TOML 结构与有序镜像源全部合规时为真。
    """

    if _FULL_CONTAINER_ID_PATTERN.fullmatch(container_id) is None:
        return False
    command = (
        "docker",
        "container",
        "exec",
        container_id,
        "cat",
        _BUILDKIT_CONFIG_PATH,
    )
    result = runner.run(command, check=False)
    if (
        result.returncode != 0
        or not result.stdout
        or len(result.stdout.encode("utf-8")) > _MAX_BUILDKIT_CONFIG_BYTES
    ):
        return False
    try:
        document = tomllib.loads(result.stdout)
    except tomllib.TOMLDecodeError:
        return False
    return expected.matches_document(document)


def buildx_version_matches(
    runner: BuildxIdentityCommandRunner,
    *,
    expected_version: str,
) -> bool:
    """查询 Buildx 并匹配供应链锁冻结的规范三段版本。

    参数:
        runner（BuildxIdentityCommandRunner）表示执行固定 Buildx 版本命令的无 shell 边界。
        expected_version（str）表示供应链锁冻结的三段数字版本。

    返回:
        bool: 预期值合法、命令成功且完整输出包含独立同版本标记时返回 ``True``。
    """

    if _BUILDX_VERSION_PATTERN.fullmatch(expected_version) is None:
        return False
    result = runner.run(_BUILDX_VERSION_COMMAND, check=False)
    if result.returncode != 0:
        return False
    output = f"{result.stdout}\n{result.stderr}"
    return (
        re.search(
            rf"(?<![0-9A-Za-z.+-])v?{re.escape(expected_version)}(?![0-9A-Za-z.+-])",
            output,
        )
        is not None
    )


def project_builder_registration_exists(
    runner: BuildxIdentityCommandRunner,
    *,
    builder_name: str,
) -> bool:
    """从成功的结构化 Buildx 清单判断项目 builder 是否已经登记。

    不使用 ``buildx inspect <name>`` 的非零退出码表示“不存在”：daemon、配置存储或
    输出失败都必须与合法的零匹配分离，避免把查询故障误当成可重建状态。

    参数:
        runner（BuildxIdentityCommandRunner）表示执行固定结构化清单查询的命令边界。
        builder_name（str）表示 plan 冻结的项目专用 builder 名称。

    返回:
        bool: 成功清单中精确存在一次目标名称时为真，合法零匹配时为假。

    异常:
        BuildxIdentityError: 查询失败、清单非法、名称重复或出现不安全名称时抛出。
    """

    if _SAFE_NODE_NAME_PATTERN.fullmatch(builder_name) is None:
        raise _identity_error()
    result = runner.run(_BUILDX_LIST_COMMAND, check=False)
    builders = _load_buildx_list(result)
    names: list[str] = []
    for document in builders:
        name = document.get("Name")
        if not isinstance(name, str) or _SAFE_NODE_NAME_PATTERN.fullmatch(name) is None:
            raise _identity_error()
        names.append(name)
    if len(names) != len(set(names)):
        raise _identity_error()
    return builder_name in names


@dataclass(frozen=True, slots=True)
class BuildxBuilderIdentity:
    """经过 Buildx、Docker 容器和镜像三方证据闭合的内部身份。"""

    builder_name: str
    node_name: str
    container_id: str
    image_id: str
    worker_id_count: int
    worker_label_count: int
    container_label_count: int
    worker_network: str


def _identity_error() -> BuildxIdentityError:
    """生成不携带端点、路径、标签或对象 ID 的稳定失败。

    返回:
        BuildxIdentityError: 可安全持久化和展示的统一身份合同异常。
    """

    return BuildxIdentityError("项目专用 Buildx/BuildKit 身份证据不符合冻结合同")


def _worker_network_error() -> BuildxWorkerNetworkDriftError:
    """生成允许同名 builder 受控重建的 daemon 启动命令漂移。"""

    return BuildxWorkerNetworkDriftError(
        "BuildKit daemon 启动命令（含 worker bridge 与 entitlement）未冻结"
    )


def _load_json_lines(value: str) -> list[Mapping[str, object]]:
    """解析外部命令产生的逐行 JSON object，拒绝空输出和非对象记录。

    参数:
        value（str）表示 Buildx 或 Docker 产生的逐行 JSON 标准输出。

    返回:
        list[Mapping[str, object]]: 至少包含一项且每项均为 object 的解析文档。

    异常:
        BuildxIdentityError: JSON 语法、顶层结构或非空约束不成立时抛出。
    """

    documents: list[Mapping[str, object]] = []
    for line in value.splitlines():
        if not line.strip():
            continue
        try:
            document = json.loads(line)
        except json.JSONDecodeError as exc:
            raise _identity_error() from exc
        if not isinstance(document, dict):
            raise _identity_error()
        documents.append(document)
    if not documents:
        raise _identity_error()
    return documents


def _load_buildx_list(result: _CommandResult) -> list[Mapping[str, object]]:
    """验证 Buildx 结构化清单回执并在有界 stdout 内解析记录。"""

    try:
        output_size = len(result.stdout.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise _identity_error() from exc
    if (
        result.returncode != 0
        or result.stderr
        or output_size > _MAX_BUILDX_LIST_BYTES
    ):
        raise _identity_error()
    return _load_json_lines(result.stdout)


def _load_single_inspect_document(value: str) -> Mapping[str, object]:
    """解析 Docker inspect 的单对象数组合同。

    参数:
        value（str）表示 Docker inspect 返回的完整 JSON 文本。

    返回:
        Mapping[str, object]: 单元素数组中的唯一对象文档。

    异常:
        BuildxIdentityError: 输出不是包含唯一 object 的 JSON 数组时抛出。
    """

    try:
        documents = json.loads(value)
    except json.JSONDecodeError as exc:
        raise _identity_error() from exc
    if (
        not isinstance(documents, list)
        or len(documents) != 1
        or not isinstance(documents[0], dict)
    ):
        raise _identity_error()
    return documents[0]


def _validated_string_mapping(
    value: object,
    *,
    allow_empty: bool,
) -> Mapping[str, str]:
    """验证外部标签或 driver option 为有界字符串映射。

    参数:
        value（object）表示 Docker 或 Buildx 文档中的未知映射字段。
        allow_empty（bool）表示是否接受缺失、``None`` 或空映射。

    返回:
        Mapping[str, str]: 键值长度均通过边界验证的独立字符串映射。

    异常:
        BuildxIdentityError: 映射形状、空值策略或键值长度不符合合同时抛出。
    """

    if value is None and allow_empty:
        return {}
    if not isinstance(value, dict) or (not allow_empty and not value):
        raise _identity_error()
    result: dict[str, str] = {}
    for key, item in value.items():
        if (
            not isinstance(key, str)
            or not key
            or len(key) > 256
            or not isinstance(item, str)
            or len(item) > 2048
        ):
            raise _identity_error()
        result[key] = item
    return result


def _buildx_node_document(
    runner: BuildxIdentityCommandRunner,
    *,
    builder_name: str,
    buildkit_image: str,
) -> tuple[str, tuple[str, ...], Mapping[str, str]]:
    """从 Buildx 0.35 的 JSON 列表精确选择唯一 builder 与唯一节点。

    参数:
        runner（BuildxIdentityCommandRunner）表示执行固定 Buildx 查询的命令边界。
        builder_name（str）表示 plan 登记的项目专用 builder 名称。
        buildkit_image（str）表示供应链锁冻结的 BuildKit digest 引用。

    返回:
        tuple[str, tuple[str, ...], Mapping[str, str]]: 唯一节点名、非空 worker ID 集及 worker 标签。

    异常:
        BuildxIdentityError: builder、driver、节点、镜像选项或 worker 证据无法唯一闭合时抛出。
    """

    result = runner.run(_BUILDX_LIST_COMMAND, check=False)
    builders = _load_buildx_list(result)
    matches = [document for document in builders if document.get("Name") == builder_name]
    if len(matches) != 1:
        raise _identity_error()
    builder = matches[0]
    nodes = builder.get("Nodes")
    if (
        builder.get("Driver") != "docker-container"
        or builder.get("Dynamic") is not False
        or builder.get("Err") not in (None, "")
        or not isinstance(nodes, list)
        or len(nodes) != 1
        or not isinstance(nodes[0], dict)
    ):
        raise _identity_error()
    node = nodes[0]
    node_name = node.get("Name")
    endpoint = node.get("Endpoint")
    worker_ids = node.get("IDs")
    labels = _validated_string_mapping(node.get("Labels"), allow_empty=False)
    driver_opts = _validated_string_mapping(
        node.get("DriverOpts"),
        allow_empty=False,
    )
    if (
        not isinstance(node_name, str)
        or _SAFE_NODE_NAME_PATTERN.fullmatch(node_name) is None
        or endpoint != PROJECT_BUILDER_DOCKER_ENDPOINT
        or node.get("Status") != "running"
        or node.get("Err") not in (None, "")
        or driver_opts != {"image": buildkit_image}
        or not isinstance(worker_ids, list)
        or not worker_ids
        or any(
            not isinstance(worker_id, str)
            or _WORKER_ID_PATTERN.fullmatch(worker_id) is None
            for worker_id in worker_ids
        )
        or len(set(worker_ids)) != len(worker_ids)
        or any(not labels.get(key) for key in _REQUIRED_BUILDKIT_WORKER_LABELS)
    ):
        raise _identity_error()
    return node_name, tuple(worker_ids), labels


def _container_list_document(
    runner: BuildxIdentityCommandRunner,
    *,
    node_name: str,
) -> tuple[str, str]:
    """按 Buildx 登记节点生成锚定名称过滤器并恢复唯一完整容器 ID。

    参数:
        runner（BuildxIdentityCommandRunner）表示执行固定 Docker 容器列表查询的命令边界。
        node_name（str）表示已经通过 Buildx 登记校验的唯一节点名。

    返回:
        tuple[str, str]: Buildx driver 容器名和对应的 64 位完整容器 ID。

    异常:
        BuildxIdentityError: 列表查询失败或名称不能唯一绑定完整 ID 时抛出。
    """

    container_name = f"{_BUILDX_DRIVER_CONTAINER_PREFIX}{node_name}"
    escaped_container_name = container_name.replace(".", r"\.")
    name_filter = f"name=^/{escaped_container_name}$"
    command = (
        "docker",
        "container",
        "ls",
        "--all",
        "--no-trunc",
        "--filter",
        name_filter,
        "--format",
        _DOCKER_LIST_FORMAT,
    )
    result = runner.run(command, check=False)
    if result.returncode != 0:
        raise _identity_error()
    documents = _load_json_lines(result.stdout)
    matches = [
        document
        for document in documents
        if document.get("Names") == container_name
        and isinstance(document.get("ID"), str)
        and _FULL_CONTAINER_ID_PATTERN.fullmatch(str(document["ID"])) is not None
    ]
    if len(matches) != 1:
        raise _identity_error()
    return container_name, str(matches[0]["ID"])


def _container_labels(value: object) -> Mapping[str, str]:
    """验证容器标签结构，并拒绝把 Compose 所有权伪装成 Buildx 身份。

    参数:
        value（object）表示 Docker inspect 中的未知容器标签字段。

    返回:
        Mapping[str, str]: 已验证且不含 Compose 所有权前缀的字符串标签映射。

    异常:
        BuildxIdentityError: 标签结构非法或存在 Compose 标签时抛出。
    """

    labels = _validated_string_mapping(value, allow_empty=True)
    if any(key.startswith(_COMPOSE_LABEL_PREFIX) for key in labels):
        raise _identity_error()
    return labels


def _validate_container_document(
    document: Mapping[str, object],
    *,
    container_name: str,
    container_id: str,
    buildkit_image: str,
) -> tuple[str, int, str]:
    """闭合 BuildKit 容器的完整 ID、标签、镜像、状态、挂载和端口证据。

    参数:
        document（Mapping[str, object]）表示唯一 Docker 容器 inspect 文档。
        container_name（str）表示由已验证 Buildx 节点派生的精确容器名。
        container_id（str）表示列表查询绑定的完整容器 ID。
        buildkit_image（str）表示供应链锁冻结的 BuildKit digest 引用。

    返回:
        tuple[str, int, str]: 容器实际使用的完整镜像 ID、非 Compose 标签数量及 worker 网络。

    异常:
        BuildxIdentityError: 身份、运行状态、特权、网络、挂载或镜像引用任一证据漂移时抛出。
    """

    config = document.get("Config")
    host_config = document.get("HostConfig")
    state = document.get("State")
    network_settings = document.get("NetworkSettings")
    mounts = document.get("Mounts")
    if (
        document.get("Id") != container_id
        or document.get("Name") != f"/{container_name}"
        or not isinstance(document.get("Image"), str)
        or _FULL_IMAGE_ID_PATTERN.fullmatch(str(document["Image"])) is None
        or not isinstance(config, dict)
        or config.get("Image") != buildkit_image
        or not isinstance(host_config, dict)
        or host_config.get("Privileged") is not True
        or host_config.get("PublishAllPorts") is not False
        or host_config.get("PortBindings") not in (None, {})
        or host_config.get("NetworkMode") not in {"default", "bridge"}
        or not isinstance(state, dict)
        or state.get("Running") is not True
        or not isinstance(network_settings, dict)
        or not isinstance(mounts, list)
    ):
        raise _identity_error()
    ports = network_settings.get("Ports")
    networks = network_settings.get("Networks")
    if ports is not None and (
        not isinstance(ports, dict)
        or any(bindings not in (None, []) for bindings in ports.values())
    ):
        raise _identity_error()
    if (
        not isinstance(networks, dict)
        or set(networks) != {"bridge"}
        or not isinstance(networks.get("bridge"), dict)
    ):
        raise _identity_error()
    expected_volume = f"{container_name}_state"
    # 特权 BuildKit 的物理访问面必须闭合：只允许默认 bridge 和唯一可写 local 状态卷。
    if len(mounts) != 1 or not isinstance(mounts[0], dict):
        raise _identity_error()
    state_mount = mounts[0]
    if (
        state_mount.get("Type") != "volume"
        or state_mount.get("Name") != expected_volume
        or state_mount.get("Destination") != _BUILDKIT_STATE_DESTINATION
        or state_mount.get("RW") is not True
        or state_mount.get("Driver") != "local"
    ):
        raise _identity_error()
    labels = _container_labels(config.get("Labels"))
    command = config.get("Cmd")
    if command != list(_PROJECT_BUILDKITD_CONTAINER_COMMAND):
        raise _worker_network_error()
    return (
        str(document["Image"]),
        len(labels),
        PROJECT_BUILDKITD_WORKER_NETWORK,
    )


def _validate_image_document(
    runner: BuildxIdentityCommandRunner,
    *,
    buildkit_image: str,
    expected_image_id: str,
) -> None:
    """证明冻结 digest 引用解析到容器实际使用的同一完整镜像 ID。

    参数:
        runner（BuildxIdentityCommandRunner）表示执行固定 Docker 镜像 inspect 的命令边界。
        buildkit_image（str）表示供应链锁冻结的 BuildKit digest 引用。
        expected_image_id（str）表示容器 inspect 记录的完整镜像 ID。

    异常:
        BuildxIdentityError: 镜像查询失败或 digest 引用未解析到预期镜像 ID 时抛出。
    """

    command = ("docker", "image", "inspect", buildkit_image)
    result = runner.run(command, check=False)
    if result.returncode != 0:
        raise _identity_error()
    document = _load_single_inspect_document(result.stdout)
    if document.get("Id") != expected_image_id:
        raise _identity_error()


def resolve_project_builder_identity(
    runner: BuildxIdentityCommandRunner,
    *,
    builder_name: str,
    buildkit_image: str,
) -> BuildxBuilderIdentity:
    """以 Buildx 登记为真源闭合唯一 BuildKit 容器及镜像身份。

    参数:
        runner（BuildxIdentityCommandRunner）表示执行 Buildx 与 Docker 精确查询的无 shell 边界。
        builder_name（str）表示 plan 冻结的项目专用 builder 名称。
        buildkit_image（str）表示供应链锁冻结的 BuildKit tag 与 sha256 digest 引用。

    返回:
        BuildxBuilderIdentity: 仅供控制面内部使用的完整对象 ID 与计数证据。

    异常:
        BuildxIdentityError: Buildx 登记、唯一节点、容器或镜像任一证据无法闭合时抛出。
    """

    if (
        _SAFE_NODE_NAME_PATTERN.fullmatch(builder_name) is None
        or _PINNED_IMAGE_REFERENCE_PATTERN.fullmatch(buildkit_image) is None
    ):
        raise _identity_error()
    node_name, worker_ids, worker_labels = _buildx_node_document(
        runner,
        builder_name=builder_name,
        buildkit_image=buildkit_image,
    )
    container_name, container_id = _container_list_document(
        runner,
        node_name=node_name,
    )
    inspect_command = ("docker", "container", "inspect", container_id)
    inspected = runner.run(inspect_command, check=False)
    if inspected.returncode != 0:
        raise _identity_error()
    container = _load_single_inspect_document(inspected.stdout)
    image_id, container_label_count, worker_network = _validate_container_document(
        container,
        container_name=container_name,
        container_id=container_id,
        buildkit_image=buildkit_image,
    )
    _validate_image_document(
        runner,
        buildkit_image=buildkit_image,
        expected_image_id=image_id,
    )
    return BuildxBuilderIdentity(
        builder_name=builder_name,
        node_name=node_name,
        container_id=container_id,
        image_id=image_id,
        worker_id_count=len(worker_ids),
        worker_label_count=len(worker_labels),
        container_label_count=container_label_count,
        worker_network=worker_network,
    )


__all__ = [
    "BuildkitRegistryConfig",
    "BuildkitRegistryConfigError",
    "BuildxBuilderIdentity",
    "BuildxIdentityCommandRunner",
    "BuildxIdentityError",
    "BuildxWorkerNetworkDriftError",
    "PROJECT_BUILDKITD_WORKER_NETWORK",
    "PROJECT_BUILDKITD_WORKER_NETWORK_FLAG",
    "PROJECT_BUILDER_DOCKER_ENDPOINT",
    "buildx_version_matches",
    "project_builder_registration_exists",
    "project_builder_registry_config_matches",
    "resolve_engine_buildkit_registry_config",
    "resolve_project_builder_identity",
]
