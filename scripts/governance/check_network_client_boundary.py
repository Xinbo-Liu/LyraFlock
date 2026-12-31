"""以代码级能力闭包约束统一安全出站边界。

常规生产代码和交付脚本只能通过 :mod:`safe_upstream` 的受控对象发起网络访问。门禁反向发现全部
Python 真集并解析导入、别名、仓库内重导出和调用路径；只有显式登记且限制导入方的最小具体能力
模块可以持有原始网络依赖。未登记的 transport、本地端点探针或其他网络相关文件均不受信任。

本门禁覆盖代码中可静态证明的 Python 网络 sink 与已分类网络命令调用，不能替代容器网络策略、
防火墙或操作系统级 egress 隔离。动态执行只有登记的最小职责入口可持有，其余失败关闭。
"""

from __future__ import annotations

import ast
import inspect
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Final

from agent_contracts.deployment.managed_sudo import WORKBENCH_SUDO_COMMANDS_V1
from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_EVALUATION_CONTROL_HELPER_PATH,
    KNOWLEDGE_OPERATION_AUTHORITY_HELPER_PATH,
    WORKBENCH_DIAGNOSTICS_HELPER_PATH,
    WORKBENCH_IMPORT_PREPARATION_HELPER_PATH,
    WORKBENCH_OPERATION_HELPER_PATH,
    WORKBENCH_PREVIEW_HELPER_PATH,
)
from scripts.common.console import print_detail, print_fail, print_pass
from scripts.common.python_dynamic_loading import (
    DYNAMIC_CODE_SYMBOLS,
    DYNAMIC_IMPORT_SYMBOLS,
    DYNAMIC_LOADING_DIRECT_NAMES,
    DYNAMIC_LOADING_FALLBACK_ATTRIBUTES,
)
from scripts.common.repository_files import (
    ValidatedCandidateBatch,
    git_candidate_batch,
    validated_candidate_batch,
)
from scripts.common.repository_layout import REPOSITORY_ROOT as ROOT
from scripts.common.validation_targets import network_boundary_source_roots
from scripts.operations.edge_security.runtime import HOST_CONTROL_EXECUTABLES

SAFE_NETWORK_BOUNDARY_ROOT: Final[str] = "safe_upstream"
# 这是经过审查的安全能力授权表，不是目录发现清单：键决定可持有原始网络能力的实现模块，值决定
# 可直接导入具体能力的生产模块。空集合表示只能作为独立入口执行，不能由其他生产模块导入。文件
# 路径由键派生，避免模块名与路径维护两份真源。
_CONCRETE_NETWORK_CAPABILITY_IMPORTERS: Final[Mapping[str, frozenset[str]]] = {
    "scripts.assets.download": frozenset({"scripts/assets/files.py"}),
    "scripts.assets.distribution": frozenset({
        "scripts/assets/__main__.py", "scripts/assets/oci_prepare.py", "scripts/assets/publication.py",
        "scripts/release/workbench_compose_images.py",
    }),
    "safe_upstream._network": frozenset({"safe_upstream/client.py", "safe_upstream/sdk_http.py"}),
    "safe_upstream._transmission": frozenset({"safe_upstream/client.py"}),
    "safe_upstream._lifecycle": frozenset({"safe_upstream/client.py"}),
    "safe_upstream.client": frozenset({"safe_upstream/__init__.py"}),
    # SDK 只取得固定端点的受控连接池；协议实现不能自行创建普通 HTTP 客户端。
    "safe_upstream.sdk_http": frozenset({"app/infrastructure/plugins/mcp/runtime.py"}),
    "app.infrastructure.plugins.mcp.runtime": frozenset({
        "app/infrastructure/plugins/mcp/__init__.py", "app/composition/plugins.py",
    }),
    "scripts.testing.mcp_fixture": frozenset(),
    # OCI 端口只开放固定挂载的本地 Unix 套接字和本实例的只读日志采集视图。
    "lyraflock_server.oci.unix_http": frozenset({
        "lyraflock_server/oci/diagnostics.py", "lyraflock_server/oci/imports.py",
        "lyraflock_server/oci/materials.py", "lyraflock_server/oci/operations.py",
    }),
    "lyraflock_server.oci.diagnostic_collector": frozenset({"lyraflock_server/oci/diagnostics.py"}),
    "lyraflock_server.oci.ports": frozenset({"lyraflock_server/oci/web.py"}),
    "business_workbench.model_registration_client": frozenset({"business_workbench/model_configuration.py"}),
    "app.infrastructure.plugins.control": frozenset({
        "app/composition/plugins.py", "scripts/operations/runtime/plugin_management.py",
        "deploy/workbench_host/plugin_management.py",
    }),
    "safe_upstream.loopback_probe": frozenset({
        "scripts/operations/runtime/backend_maintenance_probe.py",
        "scripts/operations/workbench/services.py",
        "lyraflock_server/oci/standalone.py",
    }),
    "safe_upstream.compose_database": frozenset({
        "scripts/operations/workbench_compose/cluster.py",
        "lyraflock_server/oci/standalone.py",
    }),
    "scripts.operations.edge_security.local_bind": frozenset({
        "deploy/control_plane/planning.py", "scripts/postgres_backup/host.py",
        "scripts/operations/workbench/instance.py", "scripts/operations/workbench/services.py",
    }),
    "scripts.operations.edge_security._docker_socket_peer": frozenset({
        "scripts/operations/edge_security/engine_control.py",
    }),
    "scripts.operations.runtime.tls_edge_probe": frozenset(),
    # Unix seqpacket/SCM_RIGHTS 只在同机受控进程间传递已认证 FD；逐模块登记其
    # 唯一消费者，避免把本机进程能力误扩成通用出站能力。
    "knowledge_base.adapters.execution._posix_unix_stream": frozenset(
        {"knowledge_base/adapters/evaluation/control_channel.py"}
    ),
    "knowledge_base.adapters.execution._clamav_peer": frozenset({
        "knowledge_base/adapters/execution/content_task_broker_host.py",
    }),
    "knowledge_base.adapters.execution.visual_relay": frozenset(
        {
            "knowledge_base/workers/document_parser_once.py",
            "knowledge_base/adapters/execution/content_task_broker.py",
            "knowledge_base/workers/content_task_broker_once.py",
            "knowledge_base/adapters/governance/visual_recognition.py",
        }
    ),
    "knowledge_base.adapters.governance.visual_recognition": frozenset(
        {
            "knowledge_base/adapters/execution/operation_authority_relay.py",
        }
    ),
    "knowledge_base.adapters.execution._posix_scm_rights": frozenset(
        {
            "knowledge_base/adapters/execution/content_task_broker.py",
            "knowledge_base/adapters/execution/content_task_broker_process.py",
            "knowledge_base/adapters/postgres/malware_scan_time.py",
            "knowledge_base/workers/content_task_broker_once.py",
            "knowledge_base/workers/document_parser_once.py",
            "knowledge_base/adapters/execution/operation_authority_relay.py",
            "knowledge_base/adapters/execution/visual_relay.py",
        }
    ),
    "knowledge_base.adapters.execution.operation_authority_relay": frozenset({
        "knowledge_base/adapters/execution/content_task_broker_process.py",
        "knowledge_base/workers/content_task_broker_once.py",
    }),
    "app.infrastructure.postgres.connection": frozenset({
        "app/infrastructure/postgres/__init__.py", "app/infrastructure/postgres/capacity.py",
        "app/infrastructure/postgres/catalog.py", "app/infrastructure/postgres/migration.py",
        "app/infrastructure/storage/postgres_backup/service.py",
        "scripts/operations/database_descriptions.py",
        "scripts/operations/storage_generation/service.py",
        "scripts/operations/runtime/application_postgres_install.py",
        "scripts/operations/workbench/database.py",
        "scripts/operations/workbench_compose/cluster.py",
    }),
    "knowledge_base.adapters.execution.content_task_broker": frozenset({"knowledge_base/composition.py"}),
    "knowledge_base.adapters.execution.content_task_broker_process": frozenset(
        {
            "knowledge_base/adapters/execution/content_task_broker_host.py",
            "knowledge_base/adapters/execution/linux_task_engine.py",
        }
    ),
    "knowledge_base.adapters.execution.linux_launcher": frozenset(
        {
            "knowledge_base/adapters/build/build_broker_client.py",
            "knowledge_base/adapters/execution/content_task_broker_host.py",
            "knowledge_base/adapters/execution/linux_launcher_proofs.py",
            "lyraflock_server/oci/task_executor.py",
            "knowledge_base/cli/linux_launcher.py",
            "knowledge_base/composition.py",
        }
    ),
    "knowledge_base.workers.content_task_broker_once": frozenset({"knowledge_base/cli/linux_launcher.py"}),
    "knowledge_base.workers.document_parser_once": frozenset(),
    # 三个服务客户端各自固定内部端点、凭据与协议，不能经通用 safe_upstream 转发。
    "knowledge_base.adapters.postgres.connection": frozenset(
        {
            "knowledge_base/adapters/postgres/build_attempts.py",
            "knowledge_base/adapters/build/vector_reuse_reader.py",
            "knowledge_base/adapters/postgres/cas_publication.py",
            "knowledge_base/adapters/postgres/build_finalization.py",
            "knowledge_base/adapters/postgres/deletion.py",
            "knowledge_base/adapters/postgres/evaluation_preparation.py",
            "knowledge_base/adapters/postgres/evaluation_query.py",
            "knowledge_base/adapters/postgres/evaluation_runs.py",
            "knowledge_base/adapters/postgres/evaluation_storage.py",
            "knowledge_base/adapters/postgres/preview.py",
            "knowledge_base/adapters/postgres/processing.py",
            "knowledge_base/adapters/postgres/publication.py",
            "knowledge_base/adapters/postgres/read_scope.py",
            "knowledge_base/adapters/postgres/build_input.py",
            "knowledge_base/adapters/postgres/control.py",
            "knowledge_base/adapters/postgres/database_migration.py",
            "knowledge_base/adapters/postgres/import_catalog.py",
            "knowledge_base/adapters/postgres/import_claim_window.py",
            "knowledge_base/adapters/postgres/malware_scan_time.py",
            "knowledge_base/adapters/postgres/outbox.py",
            "knowledge_base/adapters/postgres/operation_authority.py",
            "knowledge_base/adapters/postgres/visual_backfill.py",
            "knowledge_base/cli/database_descriptions.py",
        }
    ),
    "knowledge_base.adapters.qdrant.client": frozenset({"knowledge_base/adapters/build_runtime.py"}),
    "knowledge_base.adapters.qdrant.query": frozenset({"knowledge_base/composition.py"}),
    # 三个组合入口只能取得受约束的嵌入工厂。具体协议留在工厂内。
    "knowledge_base.adapters.tei.client": frozenset({"knowledge_base/adapters/embedding_client.py"}),
    "knowledge_base.adapters.embedding_client": frozenset(
        {
            "lyraflock_server/oci/model_verification.py",
            "knowledge_base/adapters/build_runtime.py",
            "knowledge_base/composition.py",
        }
    ),
    "knowledge_base.adapters.qdrant.control_client": frozenset({
        "knowledge_base/adapters/qdrant/descriptions.py",
        "knowledge_base/workers/qdrant_control_once.py",
        "knowledge_base/cli/database_descriptions.py",
    }),
}
# 消费者只取得实际使用的公开连接操作；维护自动提交不对只读查询开放。
_CONCRETE_NETWORK_CONSUMER_SYMBOLS: Final[Mapping[tuple[str, str], frozenset[str]]] = {
    ("scripts.assets.distribution", "scripts/release/workbench_compose_images.py"): frozenset({"source_identity"}),
    ("knowledge_base.adapters.tei.client", "knowledge_base/adapters/embedding_client.py"): frozenset(
        {"FixedTeiEmbeddingClientV1"}
    ),
    ("knowledge_base.adapters.execution.linux_launcher", "lyraflock_server/oci/task_executor.py"): frozenset(
        {"PosixDockerLauncherRuntimeV1", "PosixInvocationScopedTaskBrokerFactoryV1", "hold_control_container_slot_v1"}
    ),
    ("scripts.assets.distribution", "scripts/assets/publication.py"): frozenset(
        {
            "ARTIFACT_TYPE",
            "MAX_LAYER_BYTES",
            "BlobVerification",
            "GitHub",
            "Oras",
            "canonical_bytes",
            "file_layers",
            "group_manifest",
            "manifest_descriptor",
            "release_transfer_failed",
        }
    ),
    ("safe_upstream.loopback_probe", "scripts/operations/runtime/backend_maintenance_probe.py"): frozenset(
        {"read_loopback_probe"}
    ),
    ("app.infrastructure.postgres.connection", "scripts/operations/workbench/database.py"): frozenset(
        {"initialize_loopback_cluster"}
    ),
    ("app.infrastructure.postgres.connection", "scripts/operations/workbench_compose/cluster.py"): frozenset(
        {"open_installation_transaction", "open_workbench_cluster"}
    ),
    ("scripts.operations.edge_security.local_bind", "scripts/operations/workbench/instance.py"): frozenset(
        {"loopback_port"}
    ),
    ("scripts.operations.edge_security.local_bind", "scripts/operations/workbench/services.py"): frozenset(
        {"loopback_port"}
    ),
    ("safe_upstream.loopback_probe", "scripts/operations/workbench/services.py"): frozenset(
        {"read_workbench_probe"}
    ),
    ("safe_upstream.loopback_probe", "lyraflock_server/oci/standalone.py"): frozenset(
        {"read_workbench_probe"}
    ),
    ("safe_upstream.compose_database", "lyraflock_server/oci/standalone.py"): frozenset(
        {"resolve_database_address"}
    ),
    ("safe_upstream.compose_database", "scripts/operations/workbench_compose/cluster.py"): frozenset(
        {"resolve_database_address"}
    ),
    ("app.infrastructure.plugins.control", "deploy/workbench_host/plugin_management.py"): frozenset(
        {"PluginControlClient"}
    ),
    ("app.infrastructure.postgres.connection", "scripts/operations/database_descriptions.py"): frozenset(
        {"open_installation_transaction"}
    ),
    ("safe_upstream.sdk_http", "app/infrastructure/plugins/mcp/runtime.py"): frozenset({"create_sdk_http_client"}),
    ("knowledge_base.adapters.postgres.connection", "knowledge_base/adapters/build/vector_reuse_reader.py"): frozenset(
        {"open_postgres_async_transaction_connection"}
    ),
    (
        "knowledge_base.adapters.postgres.connection",
        "knowledge_base/adapters/postgres/operation_authority.py",
    ): frozenset({"open_postgres_async_transaction_connection"}),
    ("knowledge_base.adapters.postgres.connection", "knowledge_base/cli/database_descriptions.py"): frozenset(
        {"open_postgres_transaction_connection"}
    ),
    (
        "knowledge_base.adapters.execution._posix_unix_stream",
        "knowledge_base/adapters/evaluation/control_channel.py",
    ): frozenset(
        {
            "open_posix_unix_connection_v1",
            "posix_unix_peer_credentials_v1",
            "start_posix_unix_server_v1",
        }
    ),
    ("knowledge_base.adapters.postgres.connection", "knowledge_base/adapters/postgres/cas_publication.py"): frozenset(
        {"open_postgres_async_transaction_connection"}
    ),
    (
        "knowledge_base.adapters.postgres.connection",
        "knowledge_base/adapters/postgres/build_finalization.py",
    ): frozenset({"open_postgres_async_transaction_connection"}),
    ("knowledge_base.adapters.postgres.connection", "knowledge_base/adapters/postgres/control.py"): frozenset(
        {"open_postgres_async_transaction_connection", "postgres_file_work_notifications_v1"}
    ),
    (
        "knowledge_base.adapters.execution._clamav_peer",
        "knowledge_base/adapters/execution/content_task_broker_host.py",
    ): frozenset({"ping_clamav_peer_v1"}),
    ("knowledge_base.adapters.postgres.connection", "knowledge_base/adapters/postgres/deletion.py"): frozenset(
        {"open_postgres_maintenance_connection_v1", "open_postgres_transaction_connection"}
    ),
    (
        "knowledge_base.adapters.postgres.connection",
        "knowledge_base/adapters/postgres/evaluation_preparation.py",
    ): frozenset({"open_postgres_async_transaction_connection", "postgres_async_transaction_cursor_v1"}),
    ("knowledge_base.adapters.postgres.connection", "knowledge_base/adapters/postgres/evaluation_query.py"): frozenset(
        {"open_postgres_async_transaction_connection"}
    ),
    ("knowledge_base.adapters.postgres.connection", "knowledge_base/adapters/postgres/evaluation_runs.py"): frozenset(
        {"open_postgres_async_transaction_connection"}
    ),
    (
        "knowledge_base.adapters.postgres.connection",
        "knowledge_base/adapters/postgres/evaluation_storage.py",
    ): frozenset({"open_postgres_async_transaction_connection"}),
    ("knowledge_base.adapters.postgres.connection", "knowledge_base/adapters/postgres/visual_backfill.py"): frozenset(
        {"open_postgres_async_transaction_connection"}
    ),
    ("knowledge_base.adapters.postgres.connection", "knowledge_base/adapters/postgres/preview.py"): frozenset(
        {"open_postgres_async_transaction_connection"}
    ),
    ("knowledge_base.adapters.postgres.connection", "knowledge_base/adapters/postgres/processing.py"): frozenset(
        {"open_postgres_async_transaction_connection"}
    ),
    ("knowledge_base.adapters.postgres.connection", "knowledge_base/adapters/postgres/publication.py"): frozenset(
        {"open_postgres_async_transaction_connection"}
    ),
    ("knowledge_base.adapters.postgres.connection", "knowledge_base/adapters/postgres/read_scope.py"): frozenset(
        {"open_postgres_async_transaction_connection", "postgres_async_connection_idle_v1"}
    ),
}
_SCOPED_THIRD_PARTY_SYMBOL_IMPORTS: Final[Mapping[str, Mapping[str, frozenset[tuple[str, str]]]]] = {
    "scripts.governance.check_type_escape_policy": {"_audit_mypy_suppression_comments": frozenset({
        ("mypy.config_parser", "parse_mypy_comments"), ("mypy.options", "Options"), ("mypy.util", "get_mypy_comments"),
    })},
    # 会话图片进程在关闭文件访问前预载编解码器，仅允许此模块的直接导入。
    "knowledge_base.workers.attachment_image": {"<module>": frozenset({
        ("PIL", "Image"), ("PIL", "ImageOps"), ("PIL", "JpegImagePlugin"),
        ("PIL", "PngImagePlugin"), ("PIL", "TiffImagePlugin"),
    })},
    "knowledge_base.workers.document_parser_once": {
        "_self_test": frozenset({("cv2", "__version__")}),
        "_image_metadata_nodes": frozenset({("PIL", "Image")}),
        "_normalized_pixels": frozenset({("PIL", "Image"), ("PIL", "ImageOps")}),
        "_office_visual_nodes": frozenset({("PIL", "Image")}),
    },
    # 专用 OCR 子进程只从本地固定快照加载模型；主应用不能导入这些 GPU 依赖。
    "deploy.ocr.worker": {"run_worker": frozenset({
        ("PIL", "Image"), ("PIL", "ImageOps"),
        ("torch", "bfloat16"), ("torch", "cuda"), ("torch", "inference_mode"),
        ("transformers", "AutoModel"), ("transformers", "AutoTokenizer"),
    })},
    "deploy.ocr.unlimited_decode": {
        "_block_summaries": frozenset({
            ("torch", "bool"), ("torch", "exp"), ("torch", "finfo"), ("torch", "nan_to_num"),
            ("torch", "where"), ("torch", "zeros_like"), ("torch.nn.functional", "pad"),
        }),
        "_cached_scorer": frozenset({("torch", "arange"), ("torch", "matmul")}),
    },
    # Windows 私密文件只取得身份、DACL 查询和收紧原语，不授予整个原生模块能力。
    "app.filesystem.windows_acl": {
        "protect_windows_private_file": frozenset({
            ("pywintypes", "error"), ("win32con", "GENERIC_ALL"),
            ("win32security", "ACL"), ("win32security", "ACL_REVISION"),
            ("win32security", "DACL_SECURITY_INFORMATION"),
            ("win32security", "PROTECTED_DACL_SECURITY_INFORMATION"),
            ("win32security", "SE_FILE_OBJECT"), ("win32security", "ConvertStringSidToSid"),
            ("win32security", "SetNamedSecurityInfo"),
        }),
        "_query_windows_acl": frozenset({
            ("pywintypes", "error"), ("winerror", "ERROR_NO_TOKEN"), ("win32con", "TOKEN_QUERY"),
            ("win32api", "CloseHandle"), ("win32api", "GetCurrentProcess"), ("win32api", "GetCurrentThread"),
            ("win32security", "OpenThreadToken"), ("win32security", "OpenProcessToken"),
            ("win32security", "ConvertSidToStringSid"), ("win32security", "GetTokenInformation"),
            ("win32security", "TokenUser"), ("win32security", "GetNamedSecurityInfo"),
            ("win32security", "SE_FILE_OBJECT"), ("win32security", "OWNER_SECURITY_INFORMATION"),
            ("win32security", "DACL_SECURITY_INFORMATION"), ("win32security", "SE_DACL_PROTECTED"),
        }),
        "_parse_native_acl_rule": frozenset({
            ("win32security", "ACCESS_ALLOWED_ACE_TYPE"), ("win32security", "ACCESS_DENIED_ACE_TYPE"),
            ("win32security", "INHERITED_ACE"), ("win32security", "ConvertSidToStringSid"),
        }),
    },
}
APPROVED_NETWORK_CAPABILITY_PATHS: Final[frozenset[str]] = frozenset(
    f"{module_name.replace('.', '/')}.py" for module_name in _CONCRETE_NETWORK_CAPABILITY_IMPORTERS
)
_FORBIDDEN_NETWORK_MODULES: Final[frozenset[str]] = frozenset(
    {
        "_socket",
        "aiohttp",
        "ftplib",
        "grpc",
        "http.client",
        "http.server",
        "httpcore2",
        "httpx",
        "httpx2",
        "imaplib",
        "mcp",
        "paramiko",
        "poplib",
        "psycopg",
        "psycopg_pool",
        "requests",
        "smtplib",
        "socket",
        "socketserver",
        "telnetlib",
        "urllib.request",
        "urllib3",
        "websockets",
        "xmlrpc.client",
    }
)
_FORBIDDEN_NETWORK_PREFIXES: Final[tuple[str, ...]] = tuple(f"{name}." for name in _FORBIDDEN_NETWORK_MODULES)
# 这些具名对象不创建连接：协议会话使用外部提供的传输，类型、错误和策略不持有客户端工厂。
# 豁免仅匹配完整符号；模块对象、未分类属性及同包传输工厂仍属于原始网络能力。
_NON_NETWORK_SYMBOLS: Final[frozenset[str]] = frozenset({
    "httpx2.AsyncByteStream", "httpx2.SyncByteStream", "httpx2.Request", "httpx2.Response",
    "httpx2.HTTPError", "httpx2.RequestError", "httpx2.ConnectError", "httpx2.ReadError", "httpx2.ReadTimeout",
    "mcp.client.session.ClientSession", "mcp.shared.exceptions.MCPError",
    "safe_upstream.sdk_http.Address", "safe_upstream.sdk_http.SdkHttpPolicy", "safe_upstream.sdk_http.LimitedStream",
})
_ALLOWED_NON_NETWORK_THIRD_PARTY_MODULES: Final[frozenset[str]] = frozenset(
    {
        "_typeshed",
        "coverage",
        "cryptography",
        "docling",
        "fastapi",
        "jsonschema",
        "markdown_it",
        "mcp_types",
        "openapi_spec_validator",
        "packaging",
        "pydantic",
        "pydantic_core",
        "pydantic_settings",
        "pikepdf",
        "pypdfium2",
        "referencing",
        "regex",
        "starlette",
        "tokenizers",
        "uvicorn",
        "yaml",
    }
)
_NETWORK_SINKS: Final[frozenset[str]] = frozenset(
    {
        "_socket.getaddrinfo",
        "_socket.socket",
        "asyncio.loop.create_connection",
        "asyncio.loop.create_datagram_endpoint",
        "asyncio.loop.create_server",
        "asyncio.loop.create_unix_connection",
        "asyncio.loop.create_unix_server",
        "asyncio.loop.sock_connect",
        "asyncio.loop.sock_recv",
        "asyncio.loop.sock_recv_into",
        "asyncio.loop.sock_recvfrom",
        "asyncio.loop.sock_sendall",
        "asyncio.loop.sock_sendfile",
        "asyncio.loop.sock_sendto",
        "asyncio.open_connection",
        "asyncio.open_unix_connection",
        "asyncio.start_server",
        "asyncio.start_unix_server",
        "http.client.HTTPConnection",
        "http.client.HTTPSConnection",
        "socket.create_connection",
        "socket.create_server",
        "socket.getaddrinfo",
        "socket.gethostbyaddr",
        "socket.gethostbyname",
        "socket.gethostbyname_ex",
        "socket.getnameinfo",
        "socket.socket",
        "urllib.request.OpenerDirector.open",
        "urllib.request.build_opener",
        "urllib.request.urlopen",
        "urllib.request.urlretrieve",
        "xmlrpc.client.ServerProxy",
    }
)
_CALL_RESULT_SYMBOLS: Final[Mapping[str, str]] = {
    "asyncio.get_event_loop": "asyncio.loop",
    "asyncio.get_event_loop_policy": "asyncio.policy",
    "asyncio.get_running_loop": "asyncio.loop",
    "asyncio.new_event_loop": "asyncio.loop",
    "asyncio.policy.new_event_loop": "asyncio.loop",
    "urllib.request.build_opener": "urllib.request.OpenerDirector",
}
_PROCESS_EXECUTION_SINKS: Final[frozenset[str]] = frozenset(
    {
        "asyncio.create_subprocess_exec",
        "asyncio.create_subprocess_shell",
        "os.popen",
        "os.system",
        "subprocess.Popen",
        "subprocess.call",
        "subprocess.check_call",
        "subprocess.check_output",
        "subprocess.getoutput",
        "subprocess.getstatusoutput",
        "subprocess.run",
    }
)
_POPEN_POSITIONAL_PARAMETERS: Final[tuple[str, ...]] = tuple(
    name for name, parameter in inspect.signature(subprocess.Popen).parameters.items()
    if parameter.kind in {inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD}
)
_SHELL_EXECUTABLES: Final[frozenset[str]] = frozenset(
    {
        "bash",
        "bash.exe",
        "cmd",
        "cmd.exe",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
        "sh",
        "sh.exe",
    }
)
_LOCAL_PROCESS_EXECUTABLES: Final[frozenset[str]] = (
    frozenset(
        {
            "current-python-runtime",
            "docker.exe",
            KNOWLEDGE_EVALUATION_CONTROL_HELPER_PATH.name,
            KNOWLEDGE_OPERATION_AUTHORITY_HELPER_PATH.name,
            "findmnt",
            "git.exe",
            "journalctl",
            "ip.exe",
            "kb-binding-probe",
            "kbctl-launch",
            "node",
            "mountpoint",
            "node.exe",
            "powershell.exe",
            "python",
            "python.exe",
            "python3",
            "python3.exe",
            "setpriv",
            "sudo",
            "uv",
            "visudo",
        }
    )
    | HOST_CONTROL_EXECUTABLES
    | frozenset(command.executable.name for command in WORKBENCH_SUDO_COMMANDS_V1 if not command.denied)
)
_HOST_CONTROL_PROCESS_EXECUTABLES: Final[frozenset[str]] = HOST_CONTROL_EXECUTABLES
_HOST_CONTROL_EXECUTABLE_RESOLVER: Final[str] = (
    "scripts.operations.edge_security.runtime.resolve_host_control_executable"
)
# 这些 factory 是审查过的封闭命令构造器，不是模块豁免。只有同模块、唯一顶层定义且未被
# 当前词法作用域遮蔽时，factory 结果的 ``argv`` 才保留对应本机可执行文件身份。
_TRUSTED_PROCESS_COMMAND_FACTORIES: Final[Mapping[str, Mapping[str, str]]] = {
    "deploy.bounded_subprocess": {"_registered_python_command": "python"},
    "scripts.assets.distribution": {"_asset_git_identity_command": "git"},
    "scripts.knowledge_base.generate_import_image_build_context": {
        "_git_command_v1": "git",
        "_uv_command_v1": "uv",
    },
    "runtime_control.docker": {"_docker_command_v1": "docker"},
    "lyraflock_server.native.material_reader": {"_preview_reader_command": WORKBENCH_PREVIEW_HELPER_PATH.name},
    "lyraflock_server.native.operation_runtime": {
        "_operation_helper_command": WORKBENCH_OPERATION_HELPER_PATH.name,
    },
    "lyraflock_server.native.import_preparation_client": {
        "_import_preparation_command": WORKBENCH_IMPORT_PREPARATION_HELPER_PATH.name,
    },
    "lyraflock_server.native.diagnostic_reader": {
        "_diagnostic_reader_command": WORKBENCH_DIAGNOSTICS_HELPER_PATH.name,
    },
    "knowledge_base.adapters.execution.launcher_host_observation": {
        "_sudo_observation_command_v1": "sudo",
        "_systemctl_observation_command_v1": "systemctl",
        "_busctl_observation_command_v1": "busctl",
        "installation_visudo_command_v1": "visudo",
        "installation_maintenance_probe_command_v1": "setpriv",
    },
    "knowledge_base.adapters.execution.linux_launcher": {
        "_launcher_docker_command_v1": "docker",
        "_launcher_environment_files_command_v1": "busctl",
        "_launcher_management_start_command_v1": "systemctl",
        "_launcher_systemctl_command_v1": "systemctl",
    },
    "knowledge_base.adapters.execution.linux_launcher_proofs": {
        "_binding_probe_command_v1": "kb-binding-probe",
    },
    "knowledge_base.adapters.execution._docker_attach": {
        "_evaluation_docker_executable_v1": "docker",
    },
    "knowledge_base.adapters.evaluation.host_control": {
        "require_installed_evaluation_control_v1": KNOWLEDGE_EVALUATION_CONTROL_HELPER_PATH.name,
    },
}
# 与原始网络模块权限分开：这里仅授权唯一声明内的一处执行 sink（凭据读取是两处）。
# 锁定 wheel 的字节资格由规划器校验；ORAS 的工具身份由原生资产入口校验；用户命令
# 明确保留其自身网络行为。本表不证明操作系统断网，也不允许同模块的其他动态执行。
_SCOPED_EXECUTION_CAPABILITIES: Final[Mapping[str, Mapping[str, str]]] = {
    # 只装配 AutoModel 已加载的本地同包解码实现；模型目录与源码摘要由部署记录固定。
    "deploy.ocr.worker": {"_load_decoder_module": "loaded-ocr-decoder"},
    "deploy.install_system_packages": {"_run": "locked-system-package-install"},
    # 单机包只启动已验证安装树中的本地服务、读取物理库状态或从锁定材料离线编译。
    "scripts.operations.workbench.pg_offline": {"require_stopped_postgres": "packaged-pg-controldata"},
    "scripts.operations.workbench.services": {"_launch": "workbench-local-systemd-unit"},
    "scripts.release.workbench_package": {"_command": "workbench-offline-build"},
    "scripts.assets.planning": {"_PackagingLoader.exec_module": "locked-wheel"},
    "scripts.operations.runtime.application_postgres": {
        "_run_postgres_install_command": "registered-postgres-install-command",
    },
    "app.infrastructure.storage.postgres_backup.tools": {"_command": "postgres-backup-client"},
    "knowledge_base.adapters.governance.visual_recognition": {
        "HostVisualSession._connect": "installed-visual-recognition"
    },
    "deploy.workbench_host.visual_backfill": {"_receipt": "installed-knowledge-launcher"},
    "knowledge_base.adapters.governance.operation_authority": {
        "resolve_operation_authority_v1": "installed-operation-authority",
    },
    "knowledge_base.adapters.evaluation.postgres_lifecycle": {"_invoke": "installed-evaluation-postgres"},
    "knowledge_base.adapters.execution.storage_capacity": {"_local_gpu_sample": "gpu-memory-query"},
    "scripts.assets.distribution": {"credential": "github-credential", "Oras.raw": "oras"},
    "scripts.assets.runtime": {"execute": "user-command"},
    "scripts.common.install_source_identity": {"tracked_git_source_identity.read_git": "validation-source-git"},
    "knowledge_base.adapters.governance.access_change_repository": {"_run_restic": "restic-repository"},
    "deploy.knowledge_base.install_support": {"run_install_command": "installation-host-command"},
    "deploy.knowledge_base.install_linux": {
        "_verify_install_source.read_git": "installation-host-command",
    },
    "deploy.workbench_host.manage_linux": {"_run": "installation-host-command"},
    "deploy.workbench_host.model_configuration": {"manage_models": "installation-host-command"},
    "deploy.workbench_host.database_channel": {"manage_channel": "workbench-database-channel"},
    "scripts.common.install_candidate": {
        "_run_installation_command": "installation-host-command",
        "_run_rebuild_process": "installation-rebuild-process",
    },
    "deploy.workbench_host.operation_entry": {"_start_fixed_unit": "workbench-fixed-unit"},
    "deploy.workbench_host.install_linux": {
        "_run_caddy": "workbench-caddy",
        "_require_service_interpreter": "workbench-python-access",
        "_run_host": "workbench-host-command",
    },
    # 原生维护只执行受信安装记录中绑定的助手；路径、摘要及父目录已由持有的安装上下文核对。
    "knowledge_base.adapters.governance.native_application_control": {
        "native_request_v1": "installed-application-control",
    },
}
_EXECUTION_ENTRY_IMPORTERS: Final[Mapping[str, frozenset[str]]] = {
    "deploy.ocr.worker._load_decoder_module": frozenset(),
    "deploy.install_system_packages._run": frozenset(),
    "scripts.operations.workbench.pg_offline.require_stopped_postgres": frozenset({
        "scripts/operations/workbench/recovery.py",
        "scripts/operations/workbench_compose/maintenance.py",
        "scripts/operations/workbench_compose/recovery.py",
    }),
    "scripts.operations.workbench.services._launch": frozenset(),
    "scripts.release.workbench_package._command": frozenset(),
    "knowledge_base.adapters.governance.access_change_repository._run_restic": frozenset(),
    "knowledge_base.adapters.governance.access_change_repository.publish_or_observe_access_change_v1":
        frozenset({"knowledge_base/workers/access_change_publish_once.py"}),
    "knowledge_base.adapters.governance.access_change_repository.observe_access_change_record_v1":
        frozenset({"knowledge_base/workers/access_change_publish_once.py"}),
    "knowledge_base.adapters.governance.native_application_control.native_request_v1": frozenset({
        "knowledge_base/adapters/governance/application_maintenance_context.py",
        "knowledge_base/adapters/execution/linux_task_engine.py",
    }),
    "scripts.assets.planning._PackagingLoader": frozenset(),
    "app.infrastructure.storage.postgres_backup.tools._command": frozenset({"scripts/postgres_backup/host.py"}),
    "scripts.operations.runtime.application_postgres._run_postgres_install_command": frozenset({
        "scripts/operations/runtime/application_postgres_install.py",
    }),
    "knowledge_base.adapters.evaluation.postgres_lifecycle._invoke": frozenset(),
    "scripts.assets.planning.enable_planner_dependencies": frozenset(
        {"scripts/assets/__main__.py", "scripts/assets/dependency_inputs.py",
         "scripts/release/standard_package.py", "scripts/release/workbench_compose_images.py"}
    ),
    "scripts.assets.runtime.execute": frozenset({"scripts/assets/__main__.py"}),
}
_LOCAL_GIT_SUBCOMMANDS: Final[frozenset[str]] = frozenset(
    {"cat-file", "diff", "ls-files", "ls-tree", "rev-list", "rev-parse", "status"}
)
_GIT_GLOBAL_OPTIONS_WITH_VALUE: Final[frozenset[str]] = frozenset(
    {"-C", "-c", "--config-env", "--exec-path", "--git-dir", "--namespace", "--work-tree"}
)
_STATIC_INTERPRETER_PAYLOAD_FLAGS: Final[Mapping[str, frozenset[str]]] = {
    "current-python-runtime": frozenset({"-c", "-m"}),
    "node": frozenset({"--eval", "--print", "--require", "-e", "-p", "-r"}),
    "node.exe": frozenset({"--eval", "--print", "--require", "-e", "-p", "-r"}),
    "powershell.exe": frozenset({"-command", "-encodedcommand", "-file"}),
    "python": frozenset({"-c", "-m"}),
    "python.exe": frozenset({"-c", "-m"}),
    "python3": frozenset({"-c", "-m"}),
    "python3.exe": frozenset({"-c", "-m"}),
}
_UNCLASSIFIED_COMMAND: Final[str] = "\x00unclassified-process-command"


@dataclass(frozen=True, slots=True)
class _ParsedSource:
    """单个纳入代码级网络边界的仓库文件。

    字段:
        relative_path（Path）表示仓库相对路径。
        canonical_path（Path）表示由统一源码根派生的 canonical import 相对路径。
        module_name（str）表示可用于重导出解析的 Python 模块名。
        package_name（str）表示解析相对导入使用的当前包名；根模块为空字符串。
        tree（ast.Module）表示已成功解析的语法树。
        nodes（tuple[ast.AST, ...]）表示同一语法树只遍历一次形成的不可变节点快照。
        imports 记录快照中所有作用域的导入语句。
    """

    relative_path: Path
    canonical_path: Path
    module_name: str
    package_name: str
    tree: ast.Module
    nodes: tuple[ast.AST, ...] = field(init=False, repr=False)
    imports: tuple[ast.Import | ast.ImportFrom, ...] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """保留完整语法树的遍历顺序，导入规则共享同一组语句。"""
        nodes = tuple(ast.walk(self.tree))
        object.__setattr__(self, "nodes", nodes)
        object.__setattr__(self, "imports", tuple(node for node in nodes if isinstance(node, _IMPORT_NODE_TYPES)))


type _SymbolBindings = dict[str, set[str]]
type _CommandScopeNode = ast.Module | ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef

# 按作用域、导入、赋值和引用分组的 AST 类型，供 isinstance 识别节点及其子类。
_BODY_SCOPE_TYPES: Final = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_NESTED_SCOPE_TYPES: Final = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
_IMPORT_NODE_TYPES: Final = (ast.Import, ast.ImportFrom)
_ASSIGNMENT_NODE_TYPES: Final = (ast.Assign, ast.AnnAssign, ast.NamedExpr)
_REFERENCE_NODE_TYPES: Final = (ast.Name, ast.Attribute)


def _complete_ast_nodes(
    tree: ast.Module,
    cached_nodes: Sequence[ast.AST] | None,
) -> Sequence[ast.AST]:
    """返回调用方同树节点快照，未提供时为单点测试执行一次完整遍历。"""

    return tuple(ast.walk(tree)) if cached_nodes is None else cached_nodes


@dataclass(frozen=True, slots=True)
class _CommandScopeIndex:
    """进程命令静态分析使用的词法作用域索引。

    字段:
        members（Mapping[_CommandScopeNode, tuple[ast.AST, ...]]）保存每个作用域直接拥有的语法节点，
        不混入嵌套函数、Lambda 或类体。
        scope_by_node（Mapping[ast.AST, _CommandScopeNode]）保存任一语法节点实际执行所在的作用域。
        parent_by_scope（Mapping[_CommandScopeNode, _CommandScopeNode | None]）保存作用域定义所在的外层
        作用域；模块根的父级为 ``None``。
    """

    members: Mapping[_CommandScopeNode, tuple[ast.AST, ...]]
    scope_by_node: Mapping[ast.AST, _CommandScopeNode]
    parent_by_scope: Mapping[_CommandScopeNode, _CommandScopeNode | None]


class _RepositorySymbolIndex:
    """解析仓库内部模块级别名，使网络能力不能借重导出改名绕过。

    字段:
        _module_bindings（Mapping[str, Mapping[str, set[str]]）保存模块公开名称到原始符号路径的静态映射。
    """

    def __init__(self, sources: Sequence[_ParsedSource]) -> None:
        """从一次源码快照建立索引，解析缓存与该快照共用生命周期。"""

        self._module_bindings: dict[str, _SymbolBindings] = {}
        self._resolution_cache: dict[str, frozenset[str]] = {}
        self._lookahead_components = 0
        for source in sources:
            if source.module_name in self._module_bindings:
                raise ValueError(f"Python 模块路径重复: {source.module_name}")
            self._module_bindings[source.module_name] = _source_symbol_bindings(source, module_only=True)
            # 最长模块前缀加一个导出名称，足以决定任何重导出步骤。
            self._lookahead_components = max(self._lookahead_components, source.module_name.count(".") + 2)

    def resolve(self, symbol_path: str) -> frozenset[str]:
        """展开仓库重导出；等值环与未知名称保留原路径，持续增长环报告分析失败。"""

        resolved = self._resolution_cache.get(symbol_path)
        if resolved is None:
            resolved = frozenset(self._resolve(symbol_path))
            self._resolution_cache[symbol_path] = resolved
        return resolved

    def _resolve(self, symbol_path: str) -> set[str]:
        """按最长前缀展开，复用无环汇合路径；等值环与增长环仍依当前分支裁决。"""

        pending: list[tuple[str, frozenset[str], tuple[tuple[str, int], ...], bool]] = [
            (symbol_path, frozenset(), (), False)
        ]
        expanded: set[str] = set()
        branch_results: list[set[str]] = []
        completed: dict[str, frozenset[str]] = {}
        path_dependent: set[str] = set()
        while pending:
            current, ancestors, history, finished = pending.pop()
            if finished:
                branch = branch_results.pop()
                if current not in path_dependent:
                    completed[current] = frozenset(branch)
                (branch_results[-1] if branch_results else expanded).update(branch)
                continue
            result = branch_results[-1] if branch_results else expanded
            if current in ancestors:
                # 等值环终点随进入路径变化，上游分支不能作为独立结果复用。
                path_dependent.update(ancestors)
                result.add(current)
                continue
            cached = completed.get(current)
            if cached is not None:
                result.update(cached)
                continue
            prefix_end = current.rfind(".")
            while prefix_end >= 0:
                module_bindings = self._module_bindings.get(current[:prefix_end])
                if module_bindings is None:
                    prefix_end = current.rfind(".", 0, prefix_end)
                    continue
                first_name, separator, suffix = current[prefix_end + 1 :].partition(".")
                targets = module_bindings.get(first_name)
                break
            else:
                result.add(current)
                continue
            if not targets:
                result.add(current)
                continue

            depth = current.count(".") + 1
            history = tuple((prefix, length) for prefix, length in history if length <= depth)
            if self._lookahead_components and depth >= self._lookahead_components:
                prefix = ".".join(current.split(".", self._lookahead_components)[:self._lookahead_components])
                # 若期间从未降到原深度以下，最长查找前缀以外的原后缀始终未被消费。
                # 同一可决策前缀再次出现且路径更长，后续可重复同样的增长步骤。
                if any(previous == prefix and length < depth for previous, length in history):
                    raise ValueError(f"仓库重导出路径循环增长：{symbol_path}")
                history += ((prefix, depth),)
            next_ancestors = ancestors | {current}
            # 完成事件在所有子分支之后交回结果，缓存只接收完整的无环展开。
            branch_results.append(set())
            pending.append((current, ancestors, history, True))
            pending.extend(
                (f"{target}.{suffix}" if separator else target, next_ancestors, history, False)
                for target in targets
            )
        return expanded


def _module_is_forbidden(module_name: str) -> bool:
    """判断绝对模块或符号路径是否等于禁止的网络模块，或位于其子模块。"""

    return module_name in _FORBIDDEN_NETWORK_MODULES or module_name.startswith(_FORBIDDEN_NETWORK_PREFIXES)


def _is_raw_network_capability(symbol_path: str) -> bool:
    """排除已分类的具名对象后，判断符号是否属于原始网络能力。"""
    return symbol_path in _NETWORK_SINKS or (
        _module_is_forbidden(symbol_path) and symbol_path not in _NON_NETWORK_SYMBOLS
    )


def _constant_string(node: ast.expr) -> str | None:
    """折叠纯字符串常量、常量加法和无插值 f-string；含运行时值则返回 None。"""

    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _constant_string(node.left)
        right = _constant_string(node.right)
        return left + right if left is not None and right is not None else None
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                return None
            parts.append(value.value)
        return "".join(parts)
    return None


def _import_bindings(
    node: ast.Import | ast.ImportFrom,
    *,
    package_name: str,
) -> _SymbolBindings:
    """把 import 绑定转换为本地名称到绝对符号路径集合的映射。

    按当前包名解析相对导入；越过顶层时返回空映射。
    """

    bindings: _SymbolBindings = {}
    if isinstance(node, ast.Import):
        for alias in node.names:
            local_name = alias.asname or alias.name.split(".", 1)[0]
            target = alias.name if alias.asname else local_name
            bindings.setdefault(local_name, set()).add(target)
        return bindings
    if node.level == 0:
        if node.module is None:
            return bindings
        import_base = node.module
    else:
        package_parts = package_name.split(".") if package_name else []
        parents_to_remove = node.level - 1
        if parents_to_remove >= len(package_parts):
            return bindings
        resolved_parts = package_parts[: len(package_parts) - parents_to_remove]
        if node.module:
            resolved_parts.extend(node.module.split("."))
        import_base = ".".join(resolved_parts)
    for alias in node.names:
        if alias.name == "*":
            continue
        local_name = alias.asname or alias.name
        bindings.setdefault(local_name, set()).add(f"{import_base}.{alias.name}")
    return bindings


def _expression_path_step(node: ast.expr) -> tuple[ast.expr, str | None, bool] | None:
    """返回符号路径的下一层输入、追加属性及反射回退资格；属性为空表示有限工厂映射。"""

    if isinstance(node, ast.Attribute):
        return node.value, node.attr, False
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2:
            attribute = _constant_string(node.args[1])
            return (node.args[0], attribute, True) if attribute is not None else None
        return node.func, None, False
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
        base = node.value
        if isinstance(base, ast.Attribute) and base.attr == "__dict__":
            base = base.value
        elif isinstance(base, ast.Call) and isinstance(base.func, ast.Name) and base.func.id == "vars" and base.args:
            base = base.args[0]
        return base, node.slice.value, True
    return None


def _resolve_expression_paths(node: ast.expr, bindings: Mapping[str, set[str]]) -> set[str]:
    """解析名称、属性、受控反射和已知工厂结果；无法证明时返回空集合。"""

    if isinstance(node, ast.Name):
        if node.id in DYNAMIC_LOADING_DIRECT_NAMES:
            return {node.id}
        if node.id == "__builtins__":
            return {"builtins"}
        return set(bindings.get(node.id, ()))
    step = _expression_path_step(node)
    if step is None:
        return set()
    base, attribute, reflection = step
    paths = _resolve_expression_paths(base, bindings)
    if attribute is None:
        return {result for path in paths if (result := _CALL_RESULT_SYMBOLS.get(path)) is not None}
    if not paths and reflection and attribute in DYNAMIC_LOADING_FALLBACK_ATTRIBUTES:
        return {DYNAMIC_LOADING_FALLBACK_ATTRIBUTES[attribute]}
    return {f"{path}.{attribute}" for path in paths}


def _symbol_dependency(value: ast.expr) -> tuple[str, bool] | None:
    """提取保留原路径的名称依赖；工厂映射生成有限结果，不参与路径增长环。"""

    grows = False
    while (step := _expression_path_step(value)) is not None:
        value, attribute, _ = step
        if attribute is None:
            return None
        grows = True
    if isinstance(value, ast.Name) and value.id not in DYNAMIC_LOADING_DIRECT_NAMES and value.id != "__builtins__":
        return value.id, grows
    return None


def _record_symbol_dependency(
    graph: dict[str, dict[str, bool]], origin: str, target: str, grows: bool, *, line: int,
) -> None:
    """只登记已能传播符号的依赖；包含属性追加的有向环不存在有限固定点。"""

    outgoing = graph.setdefault(origin, {})
    previous = outgoing.get(target)
    if previous is not None and (previous or not grows):
        return
    outgoing[target] = grows
    pending = [(target, grows)]
    visited: set[tuple[str, bool]] = set()
    while pending:
        name, growing_path = pending.pop()
        if name == origin and growing_path:
            raise ValueError(f"{line}: 符号别名路径循环增长：{origin} -> {target}")
        if (name, growing_path) in visited:
            continue
        visited.add((name, growing_path))
        pending.extend((following, growing_path or growth) for following, growth in graph.get(name, {}).items())


def _assignment_targets(node: ast.Assign | ast.AnnAssign | ast.NamedExpr) -> tuple[ast.expr, ...]:
    """提取普通、带类型或海象赋值的目标；调用方只向简单名称传播别名。"""

    if isinstance(node, ast.Assign):
        return tuple(node.targets)
    return (node.target,)


def _collect_symbol_bindings(
    tree: ast.Module,
    *,
    module_only: bool,
    package_name: str,
    nodes: Sequence[ast.AST] | None = None,
    initial_bindings: Mapping[str, set[str]] | None = None,
) -> _SymbolBindings:
    """固定点传播导入和简单赋值别名，名称冲突保守保留全部候选。

    跨文件重导出只消费 module_only 的顶层绑定；相对导入按 package_name 解析。
    initial_bindings 只接收本次已核唯一声明的身份，缺省仅信任实际导入。
    nodes 可复用同一语法树的完整节点快照；可传播的属性增长环无法形成有限闭集，报告分析失败。
    """

    inspected_nodes: Sequence[ast.AST] = tree.body if module_only else _complete_ast_nodes(tree, nodes)
    bindings: _SymbolBindings = {name: set(paths) for name, paths in (initial_bindings or {}).items()}
    assignments: list[tuple[ast.expr, tuple[str, ...], tuple[str, bool] | None]] = []
    for node in inspected_nodes:
        if isinstance(node, _IMPORT_NODE_TYPES):
            for local_name, paths in _import_bindings(node, package_name=package_name).items():
                bindings.setdefault(local_name, set()).update(paths)
        elif isinstance(node, _ASSIGNMENT_NODE_TYPES) and node.value is not None:
            names = tuple(target.id for target in _assignment_targets(node) if isinstance(target, ast.Name))
            if names:
                assignments.append((node.value, names, _symbol_dependency(node.value)))
    graph: dict[str, dict[str, bool]] = {}
    changed = True
    while changed:
        changed = False
        for value, names, dependency in assignments:
            paths = _resolve_expression_paths(value, bindings)
            if not paths:
                continue
            if dependency is not None and bindings.get(dependency[0]):
                origin, grows = dependency
                for name in names:
                    _record_symbol_dependency(graph, origin, name, grows, line=value.lineno)
            for name in names:
                current = bindings.setdefault(name, set())
                before = len(current)
                current.update(paths)
                changed = changed or len(current) != before
    return bindings


def _source_symbol_bindings(source: _ParsedSource, *, module_only: bool) -> _SymbolBindings:
    """从同一源快照解析绑定，并为无法闭合的符号关系保留源文件定位。"""

    try:
        return _collect_symbol_bindings(
            source.tree, module_only=module_only, package_name=source.package_name, nodes=source.nodes,
        )
    except ValueError as error:
        raise ValueError(f"{source.relative_path.as_posix()}:{error}") from error


def _repository_module_name(canonical_path: Path) -> str:
    """从导入路径派生模块名，包的 __init__.py 使用所属包名。"""
    module_path = canonical_path.parent if canonical_path.stem == "__init__" else canonical_path.with_suffix("")
    return ".".join(module_path.parts)


def _canonical_repository_source_path(
    relative_path: Path,
    source_roots: Sequence[Path],
) -> Path:
    """从布局声明的物理源码根派生 canonical import 路径，保留后续包路径。

    文件不属于任何源码根，或同时匹配多个同长度根时抛出 ValueError。
    """

    matches: list[Path] = []
    for root in source_roots:
        if root.suffix == ".py":
            if relative_path == root:
                matches.append(root)
            continue
        if relative_path.parts[: len(root.parts)] == root.parts:
            matches.append(root)
    if not matches:
        raise ValueError(f"Python 文件不属于统一源码根: {relative_path.as_posix()}")
    longest = max(len(root.parts) for root in matches)
    owners = tuple(root for root in matches if len(root.parts) == longest)
    if len(owners) != 1:
        raise ValueError(f"Python 文件源码根不唯一: {relative_path.as_posix()}")
    owner = owners[0]
    if owner.suffix == ".py":
        return owner
    remainder = relative_path.parts[len(owner.parts) :]
    return Path(owner.name, *remainder)


def _source_root_import_name(source_root: str) -> str:
    """从布局声明的包目录或根模块去除生命周期目录，得到 canonical 顶级 import 名。"""

    root = Path(source_root)
    return root.name.removesuffix(".py")


def _repository_package_name(relative_path: Path, module_name: str) -> str:
    """派生相对导入的包名：包入口使用自身，普通模块使用父包，仓库根模块为空。"""

    if relative_path.stem == "__init__":
        return module_name
    package_name, _separator, _leaf_name = module_name.rpartition(".")
    return package_name


def _path_in_source_roots(path: Path, source_roots: Sequence[str]) -> bool:
    """判断 Git 候选的仓库相对路径是否等于声明的根模块，或位于声明的包目录内。"""

    normalized = path.as_posix()
    return any(normalized == root or normalized.startswith(f"{root.rstrip('/')}/") for root in source_roots)


def _parse_sources(
    candidate_batch: ValidatedCandidateBatch,
    roots: Sequence[str],
) -> tuple[_ParsedSource, ...]:
    """通过稳定候选批次读取范围内 Python 文件，返回按路径排序的解析快照。

    读取失败、源码损坏或文件身份非法分别传播 OSError、SyntaxError、ValueError，不跳过候选。
    """

    parsed: list[_ParsedSource] = []
    root_paths = tuple(map(Path, roots))
    for relative_path in candidate_batch.paths:
        if relative_path.suffix.lower() != ".py" or not _path_in_source_roots(relative_path, roots):
            continue
        tree = ast.parse(
            candidate_batch.read_text(relative_path),
            filename=relative_path.as_posix(),
        )
        canonical_path = _canonical_repository_source_path(relative_path, root_paths)
        module_name = _repository_module_name(canonical_path)
        parsed.append(
            _ParsedSource(
                relative_path=relative_path,
                canonical_path=canonical_path,
                module_name=module_name,
                package_name=_repository_package_name(relative_path, module_name),
                tree=tree,
            )
        )
    return tuple(sorted(parsed, key=lambda source: source.relative_path.as_posix()))


def _direct_network_imports(imports: Sequence[ast.Import | ast.ImportFrom]) -> tuple[tuple[int, str], ...]:
    """提取直接网络导入，包括 from package import submodule，按行号与模块名排序去重。"""

    findings: set[tuple[int, str]] = set()
    for node in imports:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _module_is_forbidden(alias.name):
                    findings.add((node.lineno, alias.name))
        elif node.level == 0 and node.module:
            candidates = {
                node.module if alias.name == "*" else f"{node.module}.{alias.name}" for alias in node.names
            }
            for module_name in candidates:
                if _is_raw_network_capability(module_name):
                    findings.add((node.lineno, module_name))
    return tuple(sorted(findings))


def _star_import_lines(imports: Sequence[ast.Import | ast.ImportFrom]) -> tuple[int, ...]:
    """返回星号导入的去重、升序行号。

    真实导出受目标模块 __all__ 和初始化状态影响，不能在不执行生产代码的前提下证明，
    因此生产与交付范围统一禁止该语法。
    """

    return tuple(sorted({node.lineno for node in imports if isinstance(node, ast.ImportFrom)
                         and any(alias.name == "*" for alias in node.names)}))


def _unapproved_third_party_imports(
    source: _ParsedSource,
    internal_roots: frozenset[str],
) -> tuple[tuple[int, str], ...]:
    """返回未分类第三方顶层导入的稳定、去重诊断。

    仓库布局给出内部包名。按模块顶层或登记函数逐个核对第三方导入的来源和符号。
    """

    findings: set[tuple[int, str]] = set()
    approved: set[ast.AST] = set()
    configured = _SCOPED_THIRD_PARTY_SYMBOL_IMPORTS.get(source.module_name, {})
    if configured:
        scopes = _build_command_scope_index(source.tree, source.nodes)
        for name, symbols in configured.items():
            if name == "<module>":
                members: Sequence[ast.AST] = source.tree.body
            else:
                scope = _reviewed_execution_scope(source.tree, scopes, name)
                if scope is None:
                    continue
                members = scopes.members[scope]
            for node in members:
                if (isinstance(node, ast.ImportFrom) and node.level == 0 and node.names
                        and all((node.module, alias.name) in symbols for alias in node.names)):
                    approved.add(node)
    for node in source.imports:
        if node in approved:
            continue
        imports: tuple[str, ...]
        if isinstance(node, ast.Import):
            imports = tuple(alias.name for alias in node.names)
        elif node.level == 0 and node.module:
            imports = (node.module,)
        else:
            continue
        for module_name in imports:
            root_name = module_name.split(".", 1)[0]
            if (
                _module_is_forbidden(module_name)
                or root_name in internal_roots
                or root_name in sys.stdlib_module_names
                or root_name in _ALLOWED_NON_NETWORK_THIRD_PARTY_MODULES
            ):
                continue
            findings.add((node.lineno, module_name))
    return tuple(sorted(findings))


def _resolved_paths(
    node: ast.expr,
    bindings: Mapping[str, set[str]],
    symbol_index: _RepositorySymbolIndex,
) -> set[str]:
    """沿当前文件别名表解析表达式，再由仓库模块索引展开重导出，返回最终符号路径集合。"""

    resolved: set[str] = set()
    for path in _resolve_expression_paths(node, bindings):
        resolved.update(symbol_index.resolve(path))
    return resolved


def _network_capability_findings(
    tree: ast.Module,
    bindings: Mapping[str, set[str]],
    symbol_index: _RepositorySymbolIndex,
    nodes: Sequence[ast.AST] | None = None,
) -> tuple[tuple[int, str], ...]:
    """发现原始网络 sink 的直接调用、导入别名和赋值重导出。

    使用当前文件绑定和仓库重导出索引，可复用同树节点快照；按行号、最终能力路径去重排序。
    """

    findings: set[tuple[int, str]] = set()
    for node in _complete_ast_nodes(tree, nodes):
        if isinstance(node, ast.Call):
            for path in _resolved_paths(node.func, bindings, symbol_index):
                if _is_raw_network_capability(path):
                    findings.add((node.lineno, path))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                if alias.name == "*":
                    continue
                path = f"{node.module}.{alias.name}"
                for resolved in symbol_index.resolve(path):
                    if _is_raw_network_capability(resolved):
                        findings.add((node.lineno, resolved))
        elif isinstance(node, _ASSIGNMENT_NODE_TYPES):
            if node.value is None:
                continue
            for path in _resolved_paths(node.value, bindings, symbol_index):
                if _is_raw_network_capability(path):
                    findings.add((node.lineno, path))
    return tuple(sorted(findings))


def _dynamic_execution_findings(
    tree: ast.Module,
    bindings: Mapping[str, set[str]],
    symbol_index: _RepositorySymbolIndex,
    nodes: Sequence[ast.AST] | None = None,
    *,
    module_name: str = "",
) -> tuple[tuple[int, str], ...]:
    """发现动态导入和代码执行，包括 importlib、runpy、别名及 getattr 路径。

    当前模块身份缺省时不授予登记能力。可复用同树节点快照；结果按行号及
    dynamic-import / dynamic-code 原因去重排序。
    """

    findings: set[tuple[int, str]] = set()
    inspected_nodes = _complete_ast_nodes(tree, nodes)
    reviewed_calls: frozenset[ast.Call] | None = None
    for node in inspected_nodes:
        if not isinstance(node, ast.Call):
            continue
        paths = _resolved_paths(node.func, bindings, symbol_index)
        if isinstance(node.func, ast.Name) and node.func.id in DYNAMIC_LOADING_DIRECT_NAMES:
            paths.add(node.func.id)
        if (
            isinstance(node.func, ast.Call)
            and isinstance(node.func.func, ast.Name)
            and node.func.func.id == "getattr"
            and len(node.func.args) >= 2
        ):
            dynamic_name = _constant_string(node.func.args[1])
            if dynamic_name is not None and dynamic_name in DYNAMIC_LOADING_FALLBACK_ATTRIBUTES:
                paths.add(DYNAMIC_LOADING_FALLBACK_ATTRIBUTES[dynamic_name])
        dynamic_code = not paths.isdisjoint(DYNAMIC_CODE_SYMBOLS)
        dynamic_import = not paths.isdisjoint(DYNAMIC_IMPORT_SYMBOLS)
        if not (dynamic_code or dynamic_import):
            continue
        if reviewed_calls is None:
            reviewed_calls = _reviewed_execution_calls(tree, module_name, inspected_nodes)
        if dynamic_code and node not in reviewed_calls:
            findings.add((node.lineno, "dynamic-code"))
        if dynamic_import and not (
            node in reviewed_calls and paths == {"importlib.import_module"}
        ):
            findings.add((node.lineno, "dynamic-import"))
    return tuple(sorted(findings))


def _dynamic_imported_attribute_findings(
    tree: ast.Module,
    bindings: Mapping[str, set[str]],
    symbol_index: _RepositorySymbolIndex,
    nodes: Sequence[ast.AST] | None = None,
) -> tuple[int, ...]:
    """返回从已导入对象动态选择属性或 __dict__ 成员的去重、升序行号。

    静态属性名继续由普通符号解析分类。动态名称无法证明不选择网络、进程或代码执行能力，
    仅在 base 已由当前绑定及仓库索引解析为导入或重导出时拒绝，普通业务对象不受影响。
    nodes 可复用同树完整节点快照。
    """

    findings: set[int] = set()
    for node in _complete_ast_nodes(tree, nodes):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and _constant_string(node.args[1]) is None
            and _resolved_paths(node.args[0], bindings, symbol_index)
        ):
            findings.add(node.lineno)
            continue
        if not isinstance(node, ast.Subscript) or (
            isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str)
        ):
            continue
        bases: set[str] = set()
        if isinstance(node.value, ast.Attribute) and node.value.attr == "__dict__":
            bases.update(_resolved_paths(node.value.value, bindings, symbol_index))
        elif (
            isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "vars"
            and len(node.value.args) == 1
            and not node.value.keywords
        ):
            bases.update(_resolved_paths(node.value.args[0], bindings, symbol_index))
        if bases:
            findings.add(node.lineno)
    return tuple(sorted(findings))


def _has_unshadowed_current_python_symbol(
    tree: ast.Module,
    nodes: Sequence[ast.AST] | None = None,
) -> bool:
    """证明 ``sys.executable`` 的 ``sys`` 只由模块级标准库导入绑定。"""

    trusted_imports = {
        id(node)
        for node in tree.body
        if isinstance(node, ast.Import)
        and any(alias.name == "sys" and (alias.asname is None or alias.asname == "sys") for alias in node.names)
    }
    if len(trusted_imports) != 1:
        return False
    for node in _complete_ast_nodes(tree, nodes):
        if isinstance(node, ast.Import | ast.ImportFrom):
            binds_sys = any((alias.asname or alias.name.partition(".")[0]) == "sys" for alias in node.names)
            if binds_sys and id(node) not in trusted_imports:
                return False
            continue
        named_binding = (
            node.arg
            if isinstance(node, ast.arg)
            else node.name
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.ExceptHandler)
            else None
        )
        shadows_sys = (
            (isinstance(node, ast.Name) and node.id == "sys" and isinstance(node.ctx, ast.Store | ast.Del))
            or named_binding == "sys"
            or (isinstance(node, ast.MatchAs | ast.MatchStar) and node.name == "sys")
            or (isinstance(node, ast.MatchMapping) and node.rest == "sys")
        )
        if shadows_sys:
            return False
    return True


def _static_command_text(
    node: ast.expr,
    *,
    allow_current_python: bool = False,
) -> str | None:
    """提取字符串命令或 argv 的静态文本；无法确定可执行文件或完整 shell 命令时返回 None。

    普通 argv 只取可执行文件，避免把参数中的 curl 等文本误判为执行；shell argv 保留
    完整命令，以识别 cmd /c、sh -c 和 PowerShell 命令串。
    """

    direct = _constant_command_component(node, allow_current_python=allow_current_python)
    if direct is not None:
        return direct
    if isinstance(node, ast.List | ast.Tuple) and node.elts:
        parts = [
            _constant_command_component(element, allow_current_python=allow_current_python) for element in node.elts
        ]
        first_part = parts[0]
        if first_part is None:
            return None
        executable_name = first_part.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if executable_name in _SHELL_EXECUTABLES:
            if not all(part is not None for part in parts):
                return None
            return " ".join(part for part in parts if part is not None)
        return first_part
    return None


def _constant_command_component(
    node: ast.expr,
    *,
    allow_current_python: bool = False,
) -> str | None:
    """折叠字符串或未被重绑定的当前解释器身份。

    可证明时返回静态文本；构造器、查找 helper 和其他运行时值返回 None。
    """

    direct = _constant_string(node)
    if direct is not None:
        return direct
    if (
        allow_current_python
        and isinstance(node, ast.Attribute)
        and node.attr == "executable"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    ):
        return "current-python-runtime"
    return None


def _host_executable_path_constants(sources: Sequence[_ParsedSource]) -> Mapping[str, str]:
    """从本次源码快照折叠唯一静态 POSIX 路径；缺失、遮蔽或动态定义不授予身份。"""

    source = next((item for item in sources if item.module_name == "agent_contracts.deployment.runtime_layout"), None)
    if source is None:
        return {}
    tree = source.tree
    scope_index = _build_command_scope_index(tree, source.nodes)
    nodes = _module_binding_nodes(tree, scope_index)
    unclassified = _unclassified_scope_bindings(tree, nodes) | {
        name for node in nodes if isinstance(node, ast.Global) for name in node.names
    }
    assignments = Counter(
        node.id for node in nodes if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del)
    )
    if "PurePosixPath" not in _trusted_module_imports(tree, "pathlib", {"PurePosixPath": "PurePosixPath"}, nodes):
        return {}
    resolved: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
            continue
        name = node.target.id
        value = node.value
        path = None
        if (isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
                and value.func.id == "PurePosixPath" and len(value.args) == 1 and not value.keywords):
            path = _constant_string(value.args[0])
        elif (isinstance(value, ast.BinOp) and isinstance(value.op, ast.Div)
              and isinstance(value.left, ast.Name)):
            parent = resolved.get(value.left.id)
            child = _constant_string(value.right)
            if parent and child and child not in {".", ".."} and "/" not in child:
                path = str(PurePosixPath(parent) / child)
        if path and path.startswith("/") and name not in unclassified and assignments[name] == 1:
            resolved[name] = path
    return {name: path for name, path in resolved.items()
            if name.endswith("_PATH") and PurePosixPath(path).name in _LOCAL_PROCESS_EXECUTABLES}


def _trusted_module_imports(
    tree: ast.Module, module_name: str, values: Mapping[str, str], nodes: Sequence[ast.AST],
) -> Mapping[str, str]:
    """为唯一直接模块导入返回已核身份；其他模块绑定或 global 声明取消信任。"""

    found: dict[str, list[tuple[str, ast.ImportFrom]]] = {}
    for node in tree.body:
        if (not isinstance(node, ast.ImportFrom) or node.level != 0
                or node.module != module_name):
            continue
        for item in node.names:
            local_name = item.asname or item.name
            identity = values.get(item.name)
            if identity:
                found.setdefault(local_name, []).append((identity, node))
    trusted: dict[str, str] = {}
    for name, declarations in found.items():
        if len(declarations) != 1:
            continue
        identity, declaration = declarations[0]
        if (
            sum((item.asname or item.name) == name for item in declaration.names) == 1
            and not _scope_binds_execution_name(
                tree, tuple(node for node in nodes if node is not declaration), name,
            )
        ):
            trusted[name] = identity
    return trusted


def _lexical_command_scope(
    node: ast.AST,
    *,
    tree: ast.Module,
    parents: Mapping[ast.AST, ast.AST],
    resolved: Mapping[ast.AST, _CommandScopeNode],
) -> _CommandScopeNode:
    """沿父节点索引定位模块、函数、Lambda 或类体作用域，只复用本次 AST 的归属结果。

    将函数默认值、注解、装饰器，以及类基类、关键字、装饰器归入定义所在的外层作用域。
    只有 body 内节点进入函数或类体；Lambda 也仅将自身 body 纳入新作用域。
    """

    if node is tree:
        return tree
    cached = resolved.get(node)
    if cached is not None:
        return cached
    current = node
    parent = parents.get(current)
    while parent is not None:
        if isinstance(parent, ast.Module):
            return parent
        if isinstance(parent, ast.Lambda):
            if current is parent.body:
                return parent
        elif (
            isinstance(
                parent,
                _BODY_SCOPE_TYPES,
            )
            and current in parent.body
        ):
            return parent
        # 先判定当前边是否进入新作用域，再复用父节点归属；默认值和装饰器属于外层。
        cached = resolved.get(parent)
        if cached is not None:
            return cached
        current = parent
        parent = parents.get(current)
    return tree


def _build_command_scope_index(
    tree: ast.Module,
    nodes: Sequence[ast.AST] | None = None,
) -> _CommandScopeIndex:
    """构建节点归属、直接作用域成员及外层关系索引，供同树分析只读复用。

    可传入完整节点快照；嵌套函数、Lambda 和类体不会污染外层成员。
    """

    inspected_nodes = _complete_ast_nodes(tree, nodes)
    parents = {child: parent for parent in inspected_nodes for child in ast.iter_child_nodes(parent)}
    scopes: tuple[_CommandScopeNode, ...] = (
        tree,
        *(
            node
            for node in inspected_nodes
            if isinstance(
                node,
                _NESTED_SCOPE_TYPES,
            )
        ),
    )
    scope_by_node: dict[ast.AST, _CommandScopeNode] = {}
    for node in inspected_nodes:
        scope_by_node[node] = _lexical_command_scope(node, tree=tree, parents=parents, resolved=scope_by_node)
    mutable_members: dict[_CommandScopeNode, list[ast.AST]] = {scope: [] for scope in scopes}
    for node, scope in scope_by_node.items():
        mutable_members[scope].append(node)
    parent_by_scope: dict[_CommandScopeNode, _CommandScopeNode | None] = {tree: None}
    for scope in scopes:
        if scope is not tree:
            parent_scope = scope_by_node[scope]
            if isinstance(
                scope,
                _NESTED_SCOPE_TYPES,
            ):
                while isinstance(parent_scope, ast.ClassDef):
                    parent_scope = scope_by_node[parent_scope]
            parent_by_scope[scope] = parent_scope
    return _CommandScopeIndex(
        members={scope: tuple(nodes) for scope, nodes in mutable_members.items()},
        scope_by_node=scope_by_node,
        parent_by_scope=parent_by_scope,
    )


def _module_binding_nodes(tree: ast.Module, index: _CommandScopeIndex) -> tuple[ast.AST, ...]:
    """合并模块直接成员与嵌套 global 声明；嵌套作用域的普通局部绑定不影响模块名称。"""
    return (
        *index.members[tree],
        *(node for node, scope in index.scope_by_node.items() if isinstance(node, ast.Global) and scope is not tree),
    )


def _bound_target_names(target: ast.AST) -> frozenset[str]:
    """提取赋值、循环或上下文管理器目标绑定的名称，包括解包和星号目标。

    属性和下标写入不创建局部名称。
    """

    if isinstance(target, ast.Name):
        return frozenset({target.id})
    if isinstance(target, ast.Starred):
        return _bound_target_names(target.value)
    if isinstance(target, ast.Tuple | ast.List):
        return frozenset(name for element in target.elts for name in _bound_target_names(element))
    return frozenset()


def _scope_parameter_names(scope: _CommandScopeNode) -> frozenset[str]:
    """取得函数或 Lambda 的全部调用参数名；这些外部输入不能作为静态命令身份。"""

    if not isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
        return frozenset()
    arguments = scope.args
    names = {
        argument.arg
        for argument in (
            *arguments.posonlyargs,
            *arguments.args,
            *arguments.kwonlyargs,
        )
    }
    if arguments.vararg is not None:
        names.add(arguments.vararg.arg)
    if arguments.kwarg is not None:
        names.add(arguments.kwarg.arg)
    return frozenset(names)


def _unclassified_scope_bindings(
    scope: _CommandScopeNode,
    nodes: Sequence[ast.AST],
) -> frozenset[str]:
    """从当前作用域直接节点中提取不可作为静态命令信任的动态绑定。

    包括参数、解包、循环、导入和模式匹配；输入不含嵌套作用域主体。
    """

    names = set(_scope_parameter_names(scope))
    for node in nodes:
        targets: tuple[ast.AST, ...] = ()
        if isinstance(node, ast.Assign):
            targets = tuple(target for target in node.targets if not isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign):
            if node.value is None or not isinstance(node.target, ast.Name):
                targets = (node.target,)
        elif isinstance(node, ast.AugAssign | ast.For | ast.AsyncFor | ast.comprehension):
            targets = (node.target,)
        elif isinstance(node, ast.With | ast.AsyncWith):
            targets = tuple(item.optional_vars for item in node.items if item.optional_vars is not None)
        elif isinstance(node, ast.Delete):
            targets = tuple(node.targets)
        elif isinstance(node, ast.ExceptHandler) and node.name is not None:
            names.add(node.name)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            names.update(alias.asname or alias.name.partition(".")[0] for alias in node.names if alias.name != "*")
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.MatchAs | ast.MatchStar):
            if node.name is not None:
                names.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest is not None:
            names.add(node.rest)
        elif isinstance(node, ast.TypeAlias):
            targets = (node.name,)
        for target in targets:
            names.update(_bound_target_names(target))
    return frozenset(names)


def _static_command_aliases_from_scope(
    scope: _CommandScopeNode,
    nodes: Sequence[ast.AST],
    *,
    inherited: Mapping[str, set[str]],
    external_names: frozenset[str],
    forced_unknown: frozenset[str],
    allow_current_python: bool,
    trusted_host_resolver_names: frozenset[str],
    trusted_host_path_imports: Mapping[str, str],
    trusted_process_factory_executables: Mapping[str, str],
) -> dict[str, set[str]]:
    """在单个作用域内传播静态命令和外层只读别名，返回全部候选或未分类标记。

    inherited 是已闭合的外层候选；external_names 标识 global / nonlocal 绑定，
    forced_unknown 在别名传播前标记跨作用域的不确定名称。
    当前解释器须未被遮蔽，宿主解析器须精确匹配信任入口，命令 factory 须为本模块唯一
    顶层声明且具有固定可执行身份。nodes 只包含当前作用域直接节点。
    """

    aliases = {name: set(values) for name, values in inherited.items()}
    alias_edges: list[tuple[str, str]] = []
    deferred_assignments: list[tuple[ast.expr, tuple[ast.Name, ...]]] = []
    unclassified_names = _unclassified_scope_bindings(scope, nodes)
    assignments: list[
        tuple[
            ast.expr,
            tuple[ast.Name, ...],
        ]
    ] = []
    local_names = set(unclassified_names)
    for node in nodes:
        if (
            not isinstance(
                node,
                ast.Assign | ast.AnnAssign | ast.NamedExpr,
            )
            or node.value is None
        ):
            continue
        targets = tuple(
            target
            for target in _assignment_targets(node)
            if isinstance(target, ast.Name) and target.id not in external_names
        )
        if targets:
            assignments.append((node.value, targets))
            local_names.update(target.id for target in targets)
    local_names.difference_update(external_names)
    for name in local_names:
        aliases.pop(name, None)
    for name in unclassified_names - external_names:
        if isinstance(scope, ast.Module) and name in trusted_host_path_imports:
            aliases.setdefault(name, set()).add(trusted_host_path_imports[name])
        else:
            aliases.setdefault(name, set()).add(_UNCLASSIFIED_COMMAND)
    for name in forced_unknown:
        aliases.setdefault(name, set()).add(_UNCLASSIFIED_COMMAND)
    for value, target_nodes in assignments:
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id in trusted_process_factory_executables
            and value.func.id not in local_names
        ):
            executable = trusted_process_factory_executables[value.func.id]
            for target_node in target_nodes:
                aliases.setdefault(target_node.id, set()).add(executable)
            continue
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id in trusted_host_resolver_names
            and value.func.id not in local_names
            and len(value.args) == 2
            and not value.keywords
        ):
            resolved_executable = _constant_string(value.args[1])
            if resolved_executable in _HOST_CONTROL_PROCESS_EXECUTABLES:
                for target_node in target_nodes:
                    aliases.setdefault(target_node.id, set()).add(resolved_executable)
                continue
        literal = _static_command_text(value, allow_current_python=allow_current_python)
        if literal is not None:
            for target_node in target_nodes:
                aliases.setdefault(target_node.id, set()).add(
                    _UNCLASSIFIED_COMMAND
                    if _process_command_has_explicit_unsafe_shape(
                        value,
                        aliases,
                        allow_current_python=allow_current_python,
                    )
                    else literal
                )
            continue
        if isinstance(value, ast.Name):
            alias_edges.extend((target_node.id, value.id) for target_node in target_nodes)
            continue
        deferred_assignments.append((value, target_nodes))

    def propagate_candidates() -> None:
        """把已证明候选传播到名称别名和依赖其他赋值的 argv 表达式。"""

        changed = True
        while changed:
            changed = False
            for target_name, source_name in alias_edges:
                candidates = aliases.get(source_name)
                if not candidates:
                    continue
                current = aliases.setdefault(target_name, set())
                before = len(current)
                current.update(candidates)
                changed = changed or len(current) != before
            frozen_aliases = {name: frozenset(values) for name, values in aliases.items()}
            for value, target_nodes in deferred_assignments:
                command_candidates = _static_command_candidates(
                    value,
                    frozen_aliases,
                    allow_current_python=allow_current_python,
                )
                if not command_candidates:
                    continue
                proven_candidates = (
                    {_UNCLASSIFIED_COMMAND}
                    if _process_command_has_explicit_unsafe_shape(
                        value,
                        aliases,
                        allow_current_python=allow_current_python,
                    )
                    else command_candidates
                )
                for target_node in target_nodes:
                    current = aliases.setdefault(target_node.id, set())
                    before = len(current)
                    current.update(proven_candidates)
                    changed = changed or len(current) != before

    propagate_candidates()
    for target_name, source_name in alias_edges:
        if source_name not in aliases:
            aliases.setdefault(target_name, set()).add(_UNCLASSIFIED_COMMAND)
    frozen_aliases = {name: frozenset(values) for name, values in aliases.items()}
    for value, target_nodes in deferred_assignments:
        if not _static_command_candidates(
            value,
            frozen_aliases,
            allow_current_python=allow_current_python,
        ):
            for target_node in target_nodes:
                aliases.setdefault(target_node.id, set()).add(_UNCLASSIFIED_COMMAND)
    propagate_candidates()
    return aliases


def _static_command_aliases_by_scope(
    index: _CommandScopeIndex,
    *,
    allow_current_python: bool = False,
    trusted_host_resolver_names: frozenset[str] = frozenset(),
    trusted_host_path_imports: Mapping[str, str] | None = None,
    trusted_process_factory_executables: Mapping[str, str] | None = None,
) -> Mapping[_CommandScopeNode, Mapping[str, frozenset[str]]]:
    """按词法索引生成各作用域独立、不可变的命令候选集合。

    只消费已核的当前解释器、宿主解析器、路径导入和本模块命令 factory 身份。
    可信调用名称沿实际词法父级继承，任一级局部绑定都会撤销该名称的调用身份。
    global / nonlocal 的写入无法由局部控制流证明，相关名称在声明作用域及可到达的
    外层作用域统一标为未分类。
    """

    module_scope = next(scope for scope in index.members if isinstance(scope, ast.Module))
    forced_unknown: dict[_CommandScopeNode, set[str]] = {scope: set() for scope in index.members}
    external_names: dict[_CommandScopeNode, set[str]] = {scope: set() for scope in index.members}
    for scope, nodes in index.members.items():
        global_names = {name for node in nodes if isinstance(node, ast.Global) for name in node.names}
        nonlocal_names = {name for node in nodes if isinstance(node, ast.Nonlocal) for name in node.names}
        external_names[scope].update(global_names | nonlocal_names)
        forced_unknown[scope].update(global_names | nonlocal_names)
        forced_unknown[module_scope].update(global_names)
        parent = index.parent_by_scope[scope]
        while parent is not None and nonlocal_names:
            if isinstance(parent, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
                forced_unknown[parent].update(nonlocal_names)
            parent = index.parent_by_scope[parent]
    resolved: dict[_CommandScopeNode, dict[str, set[str]]] = {}
    factories = {} if trusted_process_factory_executables is None else trusted_process_factory_executables
    module_callables = trusted_host_resolver_names | frozenset(factories)
    visible_callables: dict[_CommandScopeNode, frozenset[str]] = {}
    pending = list(index.members)
    while pending:
        completed_scopes: list[_CommandScopeNode] = []
        for scope in pending:
            parent = index.parent_by_scope[scope]
            if parent is not None and parent not in resolved:
                continue
            inherited = {} if parent is None else resolved[parent]
            available = module_callables if parent is None else frozenset(
                name for name in visible_callables[parent]
                if not _scope_binds_execution_name(scope, index.members[scope], name)
            )
            visible_callables[scope] = available - forced_unknown[scope]
            aliases = _static_command_aliases_from_scope(
                scope,
                index.members[scope],
                inherited=inherited,
                external_names=frozenset(external_names[scope]),
                forced_unknown=frozenset(forced_unknown[scope]),
                allow_current_python=allow_current_python,
                trusted_host_resolver_names=trusted_host_resolver_names & visible_callables[scope],
                trusted_host_path_imports={} if trusted_host_path_imports is None else trusted_host_path_imports,
                trusted_process_factory_executables={
                    name: executable for name, executable in factories.items() if name in visible_callables[scope]
                },
            )
            resolved[scope] = aliases
            completed_scopes.append(scope)
        if not completed_scopes:
            raise ValueError("进程命令词法作用域关系存在循环")
        pending = [scope for scope in pending if scope not in completed_scopes]
    return {scope: {name: frozenset(values) for name, values in aliases.items()} for scope, aliases in resolved.items()}


def _static_command_candidates(
    node: ast.expr,
    aliases: Mapping[str, frozenset[str]],
    *,
    allow_current_python: bool = False,
) -> frozenset[str]:
    """结合当前作用域别名解析命令表达式，返回可执行文件或完整 shell 命令候选。

    本函数对普通 argv 只取首项；shell argv 须每段均可证明才拼接。
    组合超过 64 个时返回空集合，避免源码造成组合爆炸。
    """

    if isinstance(node, ast.Starred):
        return _static_command_candidates(node.value, aliases, allow_current_python=allow_current_python)
    direct = _static_command_text(node, allow_current_python=allow_current_python)
    if direct is not None:
        return frozenset({direct})
    if isinstance(node, ast.Call):
        return _command_component_candidates(node, aliases, allow_current_python=allow_current_python)
    if isinstance(node, ast.Name):
        return aliases.get(node.id, frozenset())
    if isinstance(node, ast.Attribute) and node.attr == "argv" and isinstance(node.value, ast.Name):
        return aliases.get(node.value.id, frozenset())
    if not isinstance(node, ast.List | ast.Tuple) or not node.elts:
        return frozenset()
    component_candidates = [
        _command_component_candidates(
            element,
            aliases,
            allow_current_python=allow_current_python,
        )
        for element in node.elts
    ]
    first_candidates = component_candidates[0]
    results: set[str] = set()
    for executable in first_candidates:
        executable_name = executable.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if executable_name not in _SHELL_EXECUTABLES:
            results.add(executable)
            continue
        if any(not candidates for candidates in component_candidates):
            continue
        combinations = {""}
        for candidates in component_candidates:
            combinations = {f"{prefix} {candidate}".strip() for prefix in combinations for candidate in candidates}
            if len(combinations) > 64:
                return frozenset()
        results.update(combinations)
    return frozenset(results)


def _command_component_candidates(
    node: ast.expr,
    aliases: Mapping[str, set[str] | frozenset[str]],
    *,
    allow_current_python: bool,
) -> frozenset[str]:
    """返回单个 argv 分段可证明的静态候选。"""

    literal = _constant_command_component(node, allow_current_python=allow_current_python)
    if literal is not None:
        return frozenset({literal})
    if isinstance(node, ast.Name):
        return frozenset(aliases.get(node.id, ()))
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "str"
            and len(node.args) == 1 and not node.keywords and isinstance(node.args[0], ast.Name)):
        return frozenset(aliases.get(node.args[0].id, ()))
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "as_posix"
        and isinstance(node.func.value, ast.Name)
        and not node.args
        and not node.keywords
    ):
        return frozenset(aliases.get(node.func.value.id, ()))
    return frozenset()


def _normalized_process_executable(command: str) -> str:
    """从静态命令候选提取不含目录且大小写归一的可执行文件名。"""

    executable = command.split(maxsplit=1)[0]
    return executable.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _static_git_subcommand(
    elements: Sequence[ast.expr],
    aliases: Mapping[str, set[str] | frozenset[str]],
    *,
    allow_current_python: bool,
) -> str | None:
    """跳过 Git 全局选项并返回唯一静态子命令，动态命令位置失败关闭。"""

    index = 1
    while index < len(elements):
        candidates = _command_component_candidates(
            elements[index],
            aliases,
            allow_current_python=allow_current_python,
        )
        if len(candidates) != 1 or _UNCLASSIFIED_COMMAND in candidates:
            return None
        component = next(iter(candidates))
        if component in _GIT_GLOBAL_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if any(
            component.startswith(f"{option}=") for option in _GIT_GLOBAL_OPTIONS_WITH_VALUE if option.startswith("--")
        ):
            index += 1
            continue
        if component.startswith("-"):
            index += 1
            continue
        return component.casefold()
    return None


def _flatten_literal_argv(node: ast.expr) -> ast.expr:
    """展开 argv 中语法明确的列表或元组，不求值名称、调用或其他运行时表达式。"""
    if not isinstance(node, ast.List | ast.Tuple) or not any(
        isinstance(part, ast.Starred) and isinstance(part.value, ast.List | ast.Tuple) for part in node.elts
    ):
        return node
    pending = list(reversed(node.elts))
    flattened: list[ast.expr] = []
    while pending:
        part = pending.pop()
        if isinstance(part, ast.Starred) and isinstance(part.value, ast.List | ast.Tuple):
            pending.extend(reversed(part.value.elts))
        else:
            flattened.append(part)
    return ast.Tuple(elts=flattened, ctx=ast.Load())


def _process_command_has_explicit_unsafe_shape(
    node: ast.expr,
    aliases: Mapping[str, set[str] | frozenset[str]],
    *,
    allow_current_python: bool,
) -> bool:
    """识别 argv 中已显式出现的远程 Git 或动态解释器载荷。"""

    node = _flatten_literal_argv(node)
    if not isinstance(node, ast.List | ast.Tuple) or not node.elts:
        return False
    executable_candidates = _command_component_candidates(
        node.elts[0],
        aliases,
        allow_current_python=allow_current_python,
    )
    if len(executable_candidates) != 1:
        return False
    executable = _normalized_process_executable(next(iter(executable_candidates)))
    if executable in {"git", "git.exe"}:
        subcommand = _static_git_subcommand(
            node.elts,
            aliases,
            allow_current_python=allow_current_python,
        )
        return subcommand is not None and subcommand not in _LOCAL_GIT_SUBCOMMANDS
    payload_flags = _STATIC_INTERPRETER_PAYLOAD_FLAGS.get(executable)
    if payload_flags is None:
        return False
    for index, element in enumerate(node.elts[1:], start=1):
        candidates = _command_component_candidates(
            element,
            aliases,
            allow_current_python=allow_current_python,
        )
        normalized = {candidate.casefold() for candidate in candidates}
        if not normalized.intersection(payload_flags):
            continue
        if index + 1 >= len(node.elts):
            return True
        payload = _command_component_candidates(
            node.elts[index + 1],
            aliases,
            allow_current_python=allow_current_python,
        )
        return not payload or _UNCLASSIFIED_COMMAND in payload
    return False


def _direct_wrapper_payload_v1(
    node: ast.expr,
    executable: str,
    aliases: Mapping[str, frozenset[str]],
    *,
    allow_current_python: bool,
) -> tuple[ast.expr, ...] | None:
    """提取直接 sudo/setpriv argv 的双横线后命令；动态选项或缺少载荷时失败关闭。

    受信 command factory 的结果以 command.argv 进入 sink，不走本函数；这里只约束源码中直接
    写出的 wrapper argv，避免仅凭第一项 sudo/setpriv 把第二层网络命令误判成本机工具。
    """

    if executable not in {"sudo", "setpriv"} or not isinstance(node, ast.List | ast.Tuple):
        return None
    for index, element in enumerate(node.elts[1:], start=1):
        candidates = _command_component_candidates(
            element,
            aliases,
            allow_current_python=allow_current_python,
        )
        if not candidates or _UNCLASSIFIED_COMMAND in candidates:
            return ()
        if candidates == frozenset({"--"}):
            payload = tuple(node.elts[index + 1 :])
            return payload if payload else ()
    return ()


def _process_command_is_classified(
    node: ast.expr,
    command_texts: frozenset[str],
    aliases: Mapping[str, frozenset[str]],
    *,
    allow_current_python: bool,
) -> bool:
    """证明进程使用仓库登记的本地执行族和可审查参数形态。"""

    node = _flatten_literal_argv(node)
    if not command_texts or _UNCLASSIFIED_COMMAND in command_texts:
        return False
    if any(_normalized_process_executable(command) not in _LOCAL_PROCESS_EXECUTABLES for command in command_texts):
        return False
    if _process_command_has_explicit_unsafe_shape(
        node,
        aliases,
        allow_current_python=allow_current_python,
    ):
        return False
    if isinstance(node, ast.List | ast.Tuple) and node.elts:
        executable_candidates = _command_component_candidates(
            node.elts[0],
            aliases,
            allow_current_python=allow_current_python,
        )
        if len(executable_candidates) == 1:
            executable = _normalized_process_executable(next(iter(executable_candidates)))
            wrapper_payload = _direct_wrapper_payload_v1(
                node,
                executable,
                aliases,
                allow_current_python=allow_current_python,
            )
            if wrapper_payload is not None:
                if not wrapper_payload:
                    return False
                nested = (
                    wrapper_payload[0].value
                    if len(wrapper_payload) == 1 and isinstance(wrapper_payload[0], ast.Starred)
                    else ast.Tuple(elts=list(wrapper_payload), ctx=ast.Load())
                )
                nested_candidates = _static_command_candidates(
                    nested,
                    aliases,
                    allow_current_python=allow_current_python,
                )
                return _process_command_is_classified(
                    nested,
                    nested_candidates,
                    aliases,
                    allow_current_python=allow_current_python,
                )
        if executable_candidates and all(
            _normalized_process_executable(candidate) in {"git", "git.exe"} for candidate in executable_candidates
        ):
            return (
                _static_git_subcommand(
                    node.elts,
                    aliases,
                    allow_current_python=allow_current_python,
                )
                in _LOCAL_GIT_SUBCOMMANDS
            )
    return True


def _process_call_command(node: ast.Call, process_paths: set[str]) -> tuple[ast.expr | None, bool]:
    """按进程 API 的实参语义取得命令；未知控制参数、程序替换或 shell 执行均不授权。

    返回的布尔值仅区分 shell 诊断。同步 API 的位置参数沿用当前 Python 的 Popen 签名，
    异步 exec 保留完整 argv；单个展开参数继续交由既有命令来源规则分类。
    """

    if process_paths.intersection(
        {
            "asyncio.create_subprocess_shell",
            "os.popen",
            "os.system",
            "subprocess.getoutput",
            "subprocess.getstatusoutput",
        }
    ):
        return None, True
    if len(process_paths) != 1 or any(keyword.arg is None for keyword in node.keywords):
        return None, False
    arguments = {keyword.arg: keyword.value for keyword in node.keywords}
    if len(arguments) != len(node.keywords):
        return None, False
    if "asyncio.create_subprocess_exec" in process_paths:
        if node.args and "program" in arguments:
            return None, False
        command = (
            node.args[0].value if len(node.args) == 1 and isinstance(node.args[0], ast.Starred)
            else ast.Tuple(elts=list(node.args), ctx=ast.Load()) if node.args
            else arguments.get("program")
        )
    else:
        if len(node.args) > len(_POPEN_POSITIONAL_PARAMETERS) or any(
            isinstance(argument, ast.Starred) for argument in node.args
        ):
            return None, False
        positional = dict(zip(_POPEN_POSITIONAL_PARAMETERS, node.args, strict=False))
        if positional.keys() & arguments.keys():
            return None, False
        arguments.update(positional)
        command = arguments.get("args")
    shell = arguments.get("shell")
    if shell is not None and not (isinstance(shell, ast.Constant) and shell.value is False):
        return None, True
    executable = arguments.get("executable")
    if executable is not None and not (isinstance(executable, ast.Constant) and executable.value is None):
        return None, False
    return (None if command is None else _flatten_literal_argv(command)), False


def _trusted_process_factories_for_module(
    tree: ast.Module,
    scope_index: _CommandScopeIndex,
    module_name: str,
) -> Mapping[str, str]:
    """登记命令 factory 与执行入口共用唯一、未装饰且未重绑定的声明身份检查。"""
    return {
        name: executable for name, executable in _TRUSTED_PROCESS_COMMAND_FACTORIES.get(module_name, {}).items()
        if _reviewed_execution_scope(tree, scope_index, name) is not None
    }


def _scope_binds_execution_name(
    scope: _CommandScopeNode,
    nodes: Sequence[ast.AST],
    name: str,
) -> bool:
    """检查参数、声明、赋值或删除是否遮蔽登记名称，包括跨作用域写入声明。

    nodes 可排除待核的唯一原声明，以检查是否存在其他绑定。
    """
    return name in _unclassified_scope_bindings(scope, nodes) or any(
        isinstance(node, ast.Name)
        and node.id == name
        and isinstance(node.ctx, ast.Store | ast.Del)
        or isinstance(node, ast.Global | ast.Nonlocal)
        and name in node.names
        for node in nodes
    )


def _reviewed_execution_scope(
    tree: ast.Module,
    scope_index: _CommandScopeIndex,
    qualified_name: str,
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    """按限定路径解析唯一、直接且未装饰或重绑的登记函数或类方法。

    任一级声明不唯一、未直接位于父作用域、带装饰器或发生重绑时返回 None。
    """
    module_nodes = _module_binding_nodes(tree, scope_index)
    scope: ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef = tree
    for name in qualified_name.split("."):
        members = module_nodes if scope is tree else scope_index.members[scope]
        declarations = [
            node for node in members
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and node.name == name
        ]
        if len(declarations) != 1:
            return None
        declaration = declarations[0]
        if (
            declaration not in scope.body
            or declaration.decorator_list
            or _scope_binds_execution_name(scope, tuple(node for node in members if node is not declaration), name)
        ):
            return None
        scope = declaration
    if not isinstance(scope, ast.FunctionDef | ast.AsyncFunctionDef):
        return None
    if "." not in qualified_name:
        return scope
    # 类属性写入也会替换已登记方法；原固定点展开其别名，不能仅检查原类名称。
    root_name = qualified_name.split(".")[0]
    bindings = _collect_symbol_bindings(
        tree, module_only=False, package_name="", initial_bindings={root_name: {root_name}},
    )
    if any(
        isinstance(node, ast.Attribute)
        and isinstance(node.ctx, ast.Store | ast.Del)
        and qualified_name in _resolve_expression_paths(node, bindings)
        for members in scope_index.members.values()
        for node in members
    ):
        return None
    return scope


def _reviewed_restic_argv(call: ast.Call) -> bool:
    """核验 Restic 固定路径、仓库参数和末尾操作序列，不授予任意可执行文件。"""
    argv = call.args[0]
    if not isinstance(argv, ast.Tuple) or not argv.elts:
        return False
    return (
        len(argv.elts) == 10
        and _constant_string(argv.elts[0]) == "/opt/lyraflock-kb/runtime-tools/restic"
        and tuple(_constant_string(argv.elts[i]) for i in (1, 3, 5, 6, 7))
            == ("--repo", "--password-file", "--cache-dir", "/tmp/restic-cache", "-o")
        and isinstance(argv.elts[-1], ast.Starred)
        and isinstance(argv.elts[-1].value, ast.Name) and argv.elts[-1].value.id == "arguments"
    )


def _reviewed_execution_calls(
    tree: ast.Module,
    module_name: str,
    nodes: Sequence[ast.AST],
    *,
    scope_index: _CommandScopeIndex | None = None,
) -> frozenset[ast.Call]:
    """仅返回模块登记职责内声明、调用数量和参数边界均成立的直接 sink。

    相邻、影子和 shell 调用仍按普通规则拒绝；可复用同树作用域索引，缺省按需构建。
    """
    configured = _SCOPED_EXECUTION_CAPABILITIES.get(module_name)
    if not configured:
        return frozenset()
    if scope_index is None:
        scope_index = _build_command_scope_index(tree, nodes)
    imported_bindings = _collect_symbol_bindings(
        tree, module_only=False, package_name=module_name.rpartition(".")[0], nodes=nodes,
    )
    module_members = _module_binding_nodes(tree, scope_index)
    permitted: set[ast.Call] = set()
    for qualified_name, capability in configured.items():
        scope = _reviewed_execution_scope(tree, scope_index, qualified_name)
        if scope is None:
            continue
        asynchronous = capability == "postgres-backup-client"
        if asynchronous != isinstance(scope, ast.AsyncFunctionDef):
            continue
        name = ("exec" if capability == "locked-wheel" else "importlib" if capability == "loaded-ocr-decoder"
                else "asyncio" if asynchronous else "subprocess")
        sink_method = ("import_module" if name == "importlib" else "create_subprocess_exec" if asynchronous else
                       "Popen" if capability in {
                           "restic-repository", "installation-rebuild-process", "installed-application-control",
                           "installed-visual-recognition",
                       } else "run")
        module_nodes = module_members
        if name in {"subprocess", "asyncio", "importlib"}:
            imports = [
                node
                for node in module_nodes
                if isinstance(node, ast.Import)
                and len(node.names) == 1
                and node.names[0].name == name
                and node.names[0].asname is None
            ]
            if len(imports) != 1 or imports[0] not in tree.body:
                continue
            module_nodes = tuple(node for node in module_nodes if node is not imports[0])
        if _scope_binds_execution_name(tree, module_nodes, name) or _scope_binds_execution_name(
            scope, scope_index.members[scope], name
        ):
            continue
        if name in {"subprocess", "asyncio", "importlib"} and any(
            isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store | ast.Del)
            and f"{name}.{sink_method}" in _resolve_expression_paths(node, imported_bindings)
            for node in nodes
        ):
            continue
        calls = [
            node
            for node in scope_index.members[scope]
            if isinstance(node, ast.Call)
            and (
                isinstance(node.func, ast.Name)
                and node.func.id == "exec"
                and name == "exec"
                or isinstance(node.func, ast.Attribute)
                and node.func.attr == sink_method
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == name
                and name in {"subprocess", "asyncio", "importlib"}
            )
        ]
        if len(calls) != (2 if capability == "github-credential" else 1):
            continue
        if any(not call.args or any(keyword.arg is None for keyword in call.keywords) for call in calls):
            continue
        if name == "subprocess" and any(
            len(call.args) != 1 or isinstance(call.args[0], ast.Starred) for call in calls
        ):
            continue
        if name == "subprocess" and any(
            _process_call_command(call, {f"subprocess.{sink_method}"})[0] is None for call in calls
        ):
            continue
        if name == "subprocess" and any(
            isinstance(call.args[0], ast.List | ast.Tuple)
            and call.args[0].elts
            and _constant_string(call.args[0].elts[0]) in _SHELL_EXECUTABLES
            for call in calls
        ):
            continue
        if asynchronous:
            call = calls[0]
            if (len(call.args) != 1 or not isinstance(call.args[0], ast.Starred)
                    or not isinstance(call.args[0].value, ast.Name) or call.args[0].value.id != "arguments"
                    or {item.arg for item in call.keywords} != {
                        "stdin", "stdout", "stderr", "env", "start_new_session",
                    }
                    or not any(item.arg == "start_new_session" and isinstance(item.value, ast.Constant)
                               and item.value.value is True for item in call.keywords)):
                continue
        if capability == "loaded-ocr-decoder":
            call = calls[0]
            if (len(call.args) != 1 or _constant_string(call.args[0]) != ".modeling_deepseekv2"
                    or len(call.keywords) != 1 or call.keywords[0].arg != "package"
                    or not isinstance(call.keywords[0].value, ast.Name) or call.keywords[0].value.id != "package"):
                continue
        if capability == "restic-repository" and not _reviewed_restic_argv(calls[0]):
            continue
        if capability == "workbench-python-access":
            argv = calls[0].args[0]
            if (not isinstance(argv, ast.Tuple) or len(argv.elts) != 4
                    or tuple(map(_constant_string, argv.elts[1:])) != ("-IBS", "-c", "import asyncio, ssl")
                    or ast.unparse(argv.elts[0]) != "str(Path(sys.executable).resolve(strict=True))"):
                continue
        if capability == "workbench-local-systemd-unit":
            argv = calls[0].args[0]
            if (not isinstance(argv, ast.List) or not argv.elts
                    or _constant_string(argv.elts[0]) != "/usr/bin/systemd-run"
                    or not any(_constant_string(item) == "/usr/bin/setpriv" for item in argv.elts)):
                continue
        if capability == "packaged-pg-controldata":
            argv = calls[0].args[0]
            if (not isinstance(argv, ast.List) or len(argv.elts) != 2
                    or not isinstance(tool := argv.elts[0], ast.BinOp) or not isinstance(tool.op, ast.Div)
                    or not isinstance(tool.left, ast.Name) or tool.left.id != "PACKAGE"
                    or _constant_string(tool.right) != "postgres/bin/pg_controldata"):
                continue
        if capability == "workbench-offline-build":
            argv = calls[0].args[0]
            if not isinstance(argv, ast.Name) or argv.id != "args":
                continue
        if capability == "gpu-memory-query":
            argv = calls[0].args[0]
            if not isinstance(argv, ast.Tuple) or len(argv.elts) != 5:
                continue
            tool, selector, device, query, output = argv.elts
            if (not isinstance(device, ast.Name) or device.id != "uuid"
                    or tuple(map(_constant_string, (tool, selector, query, output))) != (
                        "/usr/bin/nvidia-smi", "-i", "--query-gpu=uuid,memory.total,memory.free",
                        "--format=csv,noheader,nounits",
                    )):
                continue
        if capability == "locked-wheel":
            call = calls[0]
            if len(call.args) != 2 or call.keywords or not isinstance(call.args[0], ast.Call):
                continue
            compiled = call.args[0]
            if (
                not isinstance(compiled.func, ast.Name)
                or compiled.func.id != "compile"
                or len(compiled.args) != 3
                or compiled.keywords
                or _constant_string(compiled.args[2]) != "exec"
                or _scope_binds_execution_name(tree, module_nodes, "compile")
                or _scope_binds_execution_name(scope, scope_index.members[scope], "compile")
            ):
                continue
        if capability == "github-credential":
            commands = {
                tuple(_constant_string(item) for item in call.args[0].elts): call
                for call in calls
                if isinstance(call.args[0], ast.List | ast.Tuple)
            }
            if set(commands) != {("gh", "auth", "token", "--hostname", "github.com"), ("git", "credential", "fill")}:
                continue
            credential_input = next(
                (
                    keyword.value
                    for keyword in commands[("git", "credential", "fill")].keywords
                    if keyword.arg == "input"
                ),
                None,
            )
            if credential_input is None or _constant_string(credential_input) != "protocol=https\nhost=github.com\n\n":
                continue
        permitted.update(calls)
    return frozenset(permitted)


def _execution_entry_findings(
    source: _ParsedSource,
    bindings: Mapping[str, set[str]],
    symbol_index: _RepositorySymbolIndex,
) -> tuple[tuple[int, str], ...]:
    """依据规范源身份和重导出索引限制执行能力的导入、别名及转发，返回越权行号和原始符号。"""
    consumer_path = source.canonical_path.as_posix()
    restricted_entries = tuple(
        (entry, f"{entry}.")
        for entry, importers in _EXECUTION_ENTRY_IMPORTERS.items()
        if source.module_name != entry.rpartition(".")[0] and consumer_path not in importers
    )
    if not restricted_entries:
        return ()

    findings: set[tuple[int, str]] = set()
    # 同一文件内复用符号展开及入口匹配；按引用行号与能力符号去重报告，下一文件重新核对路径许可。
    matching_entries: dict[str, tuple[str, ...]] = {}
    for node in source.nodes:
        # 只收集 from 导入及 Load 引用消费的符号。
        if isinstance(node, ast.ImportFrom):
            paths: set[str] = set()
            for imported in _import_bindings(node, package_name=source.package_name).values():
                paths.update(imported)
        elif isinstance(node, _REFERENCE_NODE_TYPES) and isinstance(node.ctx, ast.Load):
            paths = set()
            paths.update(_resolve_expression_paths(node, bindings))
        else:
            continue
        if not paths:
            continue
        for path in paths:
            entries = matching_entries.get(path)
            if entries is None:
                expanded = symbol_index.resolve(path)
                entries = tuple(
                    entry for entry, entry_prefix in restricted_entries
                    if any(target == entry or target.startswith(entry_prefix) for target in expanded)
                )
                matching_entries[path] = entries
            for entry in entries:
                findings.add((node.lineno, entry))
    return tuple(sorted(findings))

def _network_process_findings(
    tree: ast.Module,
    bindings: Mapping[str, set[str]],
    symbol_index: _RepositorySymbolIndex,
    *,
    module_name: str,
    nodes: Sequence[ast.AST] | None = None,
    host_path_constants: Mapping[str, str] | None = None,
) -> tuple[tuple[int, str], ...]:
    """返回网络命令或未分类进程的行号和原因，结果稳定排序、去重。

    绑定与重导出索引属于当前源码快照，模块身份将授权限定在登记入口。
    host_path_constants 只接收同一快照已核验的宿主路径；缺省不授予路径身份。
    可复用完整节点快照；参数已确定拒绝时不构建命令作用域，已登记调用不进入别名推导。
    """

    inspected_nodes = _complete_ast_nodes(tree, nodes)
    findings: set[tuple[int, str]] = set()
    process_calls: list[tuple[ast.Call, str, ast.expr]] = []
    for node in inspected_nodes:
        if not isinstance(node, ast.Call):
            continue
        paths = _resolved_paths(node.func, bindings, symbol_index)
        process_paths = paths & _PROCESS_EXECUTION_SINKS
        if not process_paths:
            continue
        process_path = min(process_paths)
        command, uses_shell = _process_call_command(node, process_paths)
        if command is None:
            findings.add((node.lineno, process_path if uses_shell else f"{process_path}:unclassified"))
        else:
            process_calls.append((node, process_path, command))
    if not process_calls:
        return tuple(sorted(findings))

    scope_index = _build_command_scope_index(tree, inspected_nodes)
    reviewed_calls = _reviewed_execution_calls(tree, module_name, inspected_nodes, scope_index=scope_index)
    process_calls = [call for call in process_calls if call[0] not in reviewed_calls]
    if not process_calls:
        return tuple(sorted(findings))
    allow_current_python = _has_unshadowed_current_python_symbol(tree, inspected_nodes)
    module_nodes = _module_binding_nodes(tree, scope_index)
    resolver_module, _separator, resolver_name = _HOST_CONTROL_EXECUTABLE_RESOLVER.rpartition(".")
    trusted_host_resolver_names = set(_trusted_module_imports(
        tree, resolver_module, {resolver_name: resolver_name}, module_nodes,
    ))
    if module_name == resolver_module and _reviewed_execution_scope(tree, scope_index, resolver_name) is not None:
        trusted_host_resolver_names.add(resolver_name)
    trusted_process_factory_executables = _trusted_process_factories_for_module(
        tree,
        scope_index,
        module_name,
    )
    command_aliases_by_scope = _static_command_aliases_by_scope(
        scope_index,
        allow_current_python=allow_current_python,
        trusted_host_resolver_names=frozenset(trusted_host_resolver_names),
        trusted_host_path_imports=_trusted_module_imports(
            tree, "agent_contracts.deployment.runtime_layout",
            {} if host_path_constants is None else host_path_constants, module_nodes,
        ),
        trusted_process_factory_executables=trusted_process_factory_executables,
    )
    for node, process_path, command in process_calls:
        call_scope = scope_index.scope_by_node[node]
        if any(isinstance(part, ast.Call) and isinstance(part.func, ast.Name) and part.func.id == "str"
               for part in ast.walk(command)):
            ancestor: _CommandScopeNode | None = call_scope
            str_shadowed = False
            while ancestor is not None:
                str_shadowed = str_shadowed or _scope_binds_execution_name(
                    ancestor, scope_index.members[ancestor], "str"
                )
                ancestor = scope_index.parent_by_scope[ancestor]
            if str_shadowed:
                findings.add((node.lineno, f"{process_path}:unclassified"))
                continue
        command_aliases = command_aliases_by_scope[call_scope]
        command_texts = _static_command_candidates(
            command,
            command_aliases,
            allow_current_python=allow_current_python,
        )
        if not command_texts or _UNCLASSIFIED_COMMAND in command_texts:
            findings.add((node.lineno, f"{process_path}:unclassified"))
            continue
        if not _process_command_is_classified(
            command,
            command_texts,
            command_aliases,
            allow_current_python=allow_current_python,
        ):
            findings.add((node.lineno, process_path))
    return tuple(sorted(findings))


def _literal_all_exports(tree: ast.Module) -> frozenset[str] | None:
    """读取具体网络能力模块唯一、无重复且不含私有名的字符串字面量 __all__。

    动态或矛盾声明返回 None。
    """

    assignments: list[ast.Assign] = []
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        if any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets):
            assignments.append(node)
    if len(assignments) != 1:
        return None
    value = assignments[0].value
    if not isinstance(value, ast.List | ast.Tuple):
        return None
    exports: list[str] = []
    for element in value.elts:
        export = _constant_string(element)
        if export is None or not export or export.startswith("_"):
            return None
        exports.append(export)
    if len(exports) != len(set(exports)):
        return None
    return frozenset(exports)


def _module_defined_names(source: _ParsedSource) -> frozenset[str]:
    """提取模块顶层可供 __all__ 引用的函数、类、类型别名、赋值和导入绑定名称。"""

    names: set[str] = set()
    for node in source.tree.body:
        if isinstance(node, _IMPORT_NODE_TYPES):
            names.update(_import_bindings(node, package_name=source.package_name))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names.add(node.name)
        elif isinstance(node, ast.TypeAlias) and isinstance(node.name, ast.Name):
            names.add(node.name.id)
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            for target in _assignment_targets(node):
                if isinstance(target, ast.Name):
                    names.add(target.id)
    return frozenset(names)


def _concrete_network_capability_contract_failures(
    sources: Sequence[_ParsedSource],
    symbol_index: _RepositorySymbolIndex,
) -> list[str]:
    """核对同次源码快照中具体网络能力模块的消费者、公开面和原始能力重导出。

    返回缺失模块、非法公开面、越权消费或能力泄漏的稳定诊断列表。
    """

    failures: list[str] = []
    by_module = {source.module_name: source for source in sources}
    public_exports: dict[str, frozenset[str]] = {}
    for module_name in _CONCRETE_NETWORK_CAPABILITY_IMPORTERS:
        source = by_module.get(module_name)
        if source is None:
            failures.append(f"{module_name}: 缺少受控网络能力实现")
            continue
        exports = _literal_all_exports(source.tree)
        if exports is None:
            failures.append(f"{source.relative_path.as_posix()}: 网络能力模块必须声明唯一静态 __all__")
            continue
        public_exports[module_name] = exports
        missing_exports = exports - _module_defined_names(source)
        if missing_exports:
            failures.append(
                f"{source.relative_path.as_posix()}: 网络能力 __all__ 引用了未定义名称 "
                f"{','.join(sorted(missing_exports))}"
            )
        for export in sorted(exports):
            resolved = symbol_index.resolve(f"{module_name}.{export}")
            if any(_is_raw_network_capability(path) for path in resolved):
                failures.append(f"{source.relative_path.as_posix()}: 网络能力 __all__ 不得重导出原始网络能力 {export}")

    for source in sources:
        consumer = source.relative_path.as_posix()
        canonical_consumer = source.canonical_path.as_posix()
        for node in source.imports:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name not in _CONCRETE_NETWORK_CAPABILITY_IMPORTERS:
                        continue
                    failures.append(f"{consumer}:{node.lineno} 禁止导入具体网络能力模块对象 {alias.name}")
            else:
                # 绝对与相对导入使用同一模块身份，不能借包内写法绕开消费者规则。
                imported = _import_bindings(node, package_name=source.package_name)
                for paths in imported.values():
                    for imported_path in paths:
                        if imported_path in _CONCRETE_NETWORK_CAPABILITY_IMPORTERS:
                            failures.append(
                                f"{consumer}:{node.lineno} 禁止通过包属性导入具体网络能力模块对象 {imported_path}"
                            )
                            continue
                        capability_module, _separator, export = imported_path.rpartition(".")
                        if capability_module not in _CONCRETE_NETWORK_CAPABILITY_IMPORTERS:
                            continue
                        if imported_path not in _NON_NETWORK_SYMBOLS:
                            allowed_consumers = _CONCRETE_NETWORK_CAPABILITY_IMPORTERS[capability_module]
                            if canonical_consumer not in allowed_consumers:
                                failures.append(
                                    f"{consumer}:{node.lineno} 具体网络能力 {capability_module} "
                                    "只能由固定边界消费者使用"
                                )
                                continue
                            allowed_symbols = _CONCRETE_NETWORK_CONSUMER_SYMBOLS.get(
                                (capability_module, canonical_consumer)
                            )
                            if allowed_symbols is not None and export not in allowed_symbols:
                                failures.append(f"{consumer}:{node.lineno} 具体网络能力名称不属于该消费者职责 {export}")
                                continue
                        exports = public_exports.get(capability_module)
                        if exports is None or export not in exports:
                            failures.append(f"{consumer}:{node.lineno} 具体网络能力只能显式导入其静态 __all__ 名称")
    return sorted(set(failures))


def find_network_client_boundary_failures(
    repository_root: Path = ROOT,
    *,
    candidate_files: Iterable[Path] | None = None,
    source_roots: Sequence[str] | None = None,
) -> list[str]:
    """查找仓库代码中统一安全出站边界之外的导入和调用，返回稳定排序的文件、行号及原因。

    repository_root 指向待检查仓库；测试可注入 candidate_files 和 source_roots。
    source_roots 为 None 时读取布局声明；扫描结束后复核输入文件仍保持初始状态。
    读取失败或源码损坏原样传播 OSError、SyntaxError；候选身份或结构矛盾抛出 ValueError。

    空结果只表示静态 Python 能力闭包成立，不代表运行环境具备网络隔离。
    """

    resolved_batch = (
        git_candidate_batch(repository_root)
        if candidate_files is None
        else validated_candidate_batch(repository_root, candidate_files)
    )
    candidates = resolved_batch.paths
    roots = tuple(
        network_boundary_source_roots(
            repository_root=repository_root,
            candidate_files=candidates,
        )
        if source_roots is None
        else source_roots
    )
    internal_roots = frozenset(import_name for root in roots if (import_name := _source_root_import_name(root)))
    sources = _parse_sources(resolved_batch, roots)
    # 本次完整扫描的模块绑定固定，各规则共享同一重导出符号解析结果。
    symbol_index = _RepositorySymbolIndex(sources)
    host_path_constants = _host_executable_path_constants(sources)
    includes_concrete_capability = any(
        source.module_name in _CONCRETE_NETWORK_CAPABILITY_IMPORTERS for source in sources
    )
    failures = (
        _concrete_network_capability_contract_failures(sources, symbol_index) if includes_concrete_capability else []
    )
    for source in sources:
        path = source.relative_path.as_posix()
        approved_capability = source.canonical_path.as_posix() in APPROVED_NETWORK_CAPABILITY_PATHS
        bindings = _source_symbol_bindings(source, module_only=False)
        for line_number, entry in _execution_entry_findings(source, bindings, symbol_index):
            failures.append(f"{path}:{line_number} 登记执行能力 {entry} 只能由固定入口消费")
        for line_number in _star_import_lines(source.imports):
            failures.append(f"{path}:{line_number} 禁止星号导入，无法证明网络能力闭包")
        if not approved_capability:
            for line_number, module_name in _direct_network_imports(source.imports):
                failures.append(f"{path}:{line_number} 禁止直接导入网络模块 {module_name}")
            for line_number, symbol_path in _network_capability_findings(
                source.tree,
                bindings,
                symbol_index,
                source.nodes,
            ):
                failures.append(f"{path}:{line_number} 禁止持有或调用原始网络能力 {symbol_path}")
        for line_number, reason in _dynamic_execution_findings(
            source.tree,
            bindings,
            symbol_index,
            source.nodes,
            module_name=source.module_name,
        ):
            if reason == "dynamic-import":
                failures.append(f"{path}:{line_number} 禁止使用动态导入绕过网络依赖边界")
            else:
                failures.append(f"{path}:{line_number} 禁止使用 exec/eval 绕过网络依赖边界")
        for line_number in _dynamic_imported_attribute_findings(
            source.tree,
            bindings,
            symbol_index,
            source.nodes,
        ):
            failures.append(f"{path}:{line_number} 禁止从已导入对象动态选择未分类能力")
        for line_number, process_path in _network_process_findings(
            source.tree,
            bindings,
            symbol_index,
            module_name=source.module_name,
            nodes=source.nodes,
            host_path_constants=host_path_constants,
        ):
            if process_path.endswith(":unclassified"):
                failures.append(
                    f"{path}:{line_number} 进程命令无法静态分类，禁止通过 "
                    f"{process_path.removesuffix(':unclassified')} 执行"
                )
            else:
                failures.append(f"{path}:{line_number} 禁止通过 {process_path} 执行网络命令")
        for line_number, module_name in _unapproved_third_party_imports(source, internal_roots):
            failures.append(f"{path}:{line_number} 未分类第三方依赖不得进入生产范围 {module_name}")
    resolved_batch.require_unchanged()
    return sorted(set(failures))


def main() -> int:
    """建立候选批次并执行安全出站代码检查。

    没有静态旁路返回 0；发现违规、仓库或源码不可读取时返回 1。
    """

    try:
        failures = find_network_client_boundary_failures()
    except (OSError, SyntaxError, ValueError, subprocess.CalledProcessError) as exc:
        print_fail("安全出站依赖边界")
        print_detail(str(exc))
        return 1
    if failures:
        print_fail("安全出站依赖边界")
        for failure in failures:
            print_detail(failure)
        return 1
    print_pass("安全出站依赖边界")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
