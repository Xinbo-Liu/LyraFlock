"""从工作台路由同步同源接口的 OpenAPI 文档。"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

from fastapi import FastAPI

from scripts.common.python_layout import (
    repository_layout_packages,
    repository_package_source_path,
    repository_python_import_paths,
)
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.repository_outputs import (
    read_repository_text_file,
    validate_repository_output_path,
    write_repository_text_file,
)


def main() -> int:
    """写入或逐字节检查业务工作台 OpenAPI 唯一生成物。

    返回:
        int: 写入完成或现有生成物逐字节一致时返回零。
    """

    parser = argparse.ArgumentParser(description="同步 LyraFlock Business Workbench OpenAPI")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()
    packages = repository_layout_packages(
        REPOSITORY_ROOT / "pyproject.toml",
        repository_root=REPOSITORY_ROOT,
    )
    business_workbench_root_relative_path = Path(repository_package_source_path("business_workbench", packages))
    openapi_relative_path = business_workbench_root_relative_path / "openapi.json"
    expected = _render_openapi(
        REPOSITORY_ROOT,
        import_paths=repository_python_import_paths(packages),
    )
    validate_repository_output_path(REPOSITORY_ROOT, openapi_relative_path)
    if args.check:
        actual = read_repository_text_file(REPOSITORY_ROOT, openapi_relative_path)
        if actual != expected:
            raise SystemExit(
                "业务工作台 OpenAPI 已漂移，请运行 "
                "npm --prefix frontend run generate:api-types"
            )
        print("业务工作台 OpenAPI 与后端 Schema 一致。")
        return 0
    write_repository_text_file(REPOSITORY_ROOT, openapi_relative_path, expected)
    print(f"已同步 {openapi_relative_path.as_posix()}")
    return 0


def _render_openapi(
    repository_root: Path,
    *,
    import_paths: tuple[str, ...],
) -> str:
    """在一次性临时根创建静态壳和未启动的账户端口，构造不启动 lifespan 的应用并导出 Schema。"""

    document = create_schema_application(repository_root, import_paths=import_paths).openapi()
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def create_schema_application(
    repository_root: Path = REPOSITORY_ROOT, *, import_paths: tuple[str, ...] = (),
) -> FastAPI:
    """以正式路由装配只作结构检查的实例，不连接持久服务。"""
    with _repository_import_paths(repository_root, import_paths=import_paths):
        from app.composition.paths import freeze_runtime_local_paths
        from app.composition.runtime import RuntimeApplicationContainer
        from app.composition.settings_plan import project_application_runtime_plan
        from app.infrastructure.postgres import PostgresDatabase
        from app.policies.material_readiness import load_default_material_readiness_registry
        from app.settings.config import Settings
        from business_workbench.accounts import AccountStore
        from business_workbench.context import BusinessWorkbenchRequestContextProvider
        from lyraflock_server.workbench_composition import build_schema_workbench_services
        from lyraflock_server.workbench_http import create_business_workbench_schema_application

        registry = load_default_material_readiness_registry()
        with tempfile.TemporaryDirectory(prefix="lyraflock-workbench-contract-") as temporary_text:
            temporary_root = Path(temporary_text).resolve()
            static_root = temporary_root / "dist"
            (static_root / "assets").mkdir(parents=True)
            (static_root / "index.html").write_text("<!doctype html>", encoding="utf-8")
            settings = freeze_runtime_local_paths(
                Settings.model_validate({
                    "conversation_postgres_secret_file": ".local_secrets/core.json",
                    "wb_identity_postgres_secret_file": ".local_secrets/accounts.json",
                    "wb_upload_postgres_secret_file": ".local_secrets/uploads.json",
                    "wb_ocr_postgres_secret_file": ".local_secrets/ocr.json",
                }),
                application_root=temporary_root,
            )
            plan = project_application_runtime_plan(settings, runtime_root=temporary_root)
            runtime = RuntimeApplicationContainer(
                plan=plan,
                material_registry=registry,
                startup_timeout_seconds=120.0,
                resource_close_timeout_seconds=30.0,
            )
            accounts = AccountStore(PostgresDatabase.from_secret(
                temporary_root / "identity-profile.json", domain="wb_identity",
                storage_generation=settings.storage_generation,
            ))

            return create_business_workbench_schema_application(
                services=build_schema_workbench_services(runtime, plan),
                contexts=BusinessWorkbenchRequestContextProvider(
                    accounts, plan.authorization_catalog
                ),
                account_store=accounts,
                static_root=static_root,
                base_url="https://workbench.example.internal",
            )


@contextlib.contextmanager
def _repository_import_paths(
    repository_root: Path,
    *,
    import_paths: tuple[str, ...],
) -> Iterator[None]:
    """仅在当前生成进程中挂载正式与开发源码根，退出时恢复原导入路径。"""

    original = sys.path.copy()
    sys.path[:0] = [str(repository_root / path) for path in import_paths]
    try:
        yield
    finally:
        sys.path[:] = original


if __name__ == "__main__":
    raise SystemExit(main())
