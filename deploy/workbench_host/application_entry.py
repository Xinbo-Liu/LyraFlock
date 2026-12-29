"""以登记的应用身份和解释器调用固定维护入口。"""

from agent_contracts.deployment.runtime_layout import HOST_RUNUSER_EXECUTABLE_PATH
from app.composition.workbench.installation import WorkbenchInstallation
from deploy.knowledge_base import installation_path
from deploy.workbench_host.install_source_layout import read_workbench_install_source_layout


def application_python(installation: WorkbenchInstallation) -> str:
    """核对真实父目录，保留虚拟环境的解释器链接。"""
    return str(installation_path(str(installation.python_environment_root / "bin")) / "python")


def application_entry_arguments(installation: WorkbenchInstallation, module: str, *arguments: str) -> tuple[str, ...]:
    """安装路径和参数通过 argv 传递；调用者不能提供任意模块或 shell。"""
    if module not in {"admin_readiness", "bootstrap_admin", "model_configuration"}:
        raise ValueError("maintenance_application_entry_invalid")
    layout = read_workbench_install_source_layout(installation.repository_root)
    program = layout.import_prelude() + (
        f"from deploy.workbench_host.{module} import main; "
        "installation_file=Path(sys.argv.pop(1)); "
        "raise SystemExit(main(installation_file=installation_file))"
    )
    return (
        str(HOST_RUNUSER_EXECUTABLE_PATH), "-u", installation.application_instance_resources.service("backend")[1],
        "--", application_python(installation), "-IB", "-c", program, str(installation.installation_path), *arguments,
    )
