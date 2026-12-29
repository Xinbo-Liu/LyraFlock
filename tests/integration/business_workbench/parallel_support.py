"""跨用户、协作与恢复测试只复用本地工作台初始化和身份边界，不替换任务或存储。"""

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx2 import Response

from app.infrastructure.postgres import PostgresDatabase
from tests.integration.business_workbench.workbench_api_support import (
    _application,
    _initialize_accounts,
    _plan,
    _static_root,
)

ROOT = "/business-workbench-api/v1"
ORIGIN = "https://workbench.example.internal"


class BrowserSession:
    """通过真实登录建立限于当前测试生命周期的账号会话。"""

    def __init__(self, http: TestClient, password: str) -> None:
        """每次进入时重新登录，以便重启后复用持久化账户和原会话。"""
        self.http = http
        session = http.post(f"{ROOT}/account/login", headers={"Origin": ORIGIN},
                            json={"username": "admin", "password": password}).json()
        self.headers = {"Origin": ORIGIN, session["csrf_header"]: session["csrf_token"]}

    def submit(self, path: str, payload: dict[str, Any]) -> Response:
        """所有写请求经过工作台防伪和身份验证。"""
        return self.http.post(ROOT + path, headers=self.headers, json=payload)

    def get(self, path: str) -> dict[str, Any]:
        """只接受成功响应的公开数据。"""
        response = self.http.get(ROOT + path)
        assert response.status_code == 200, response.text[:320]
        data: dict[str, Any] = response.json()["data"]
        return data

    def post(self, path: str, **payload: Any) -> dict[str, Any]:
        """返回已持久受理的响应，不轮询内部任务对象。"""
        response = self.submit(path, payload)
        assert response.status_code == 200, response.text[:500]
        data: dict[str, Any] = response.json()["data"]
        return data

    def create(self) -> str:
        """分配与当前账户绑定的空白会话。"""
        return str(self.post("/conversations")["conversation_id"])

    def stream(self, ref: str, number: int = 1) -> dict[str, Any]:
        """使用已有的断点流等待本轮到达暂停或结束状态。"""
        response = self.http.get(f"{ROOT}/tasks/{ref}/rounds/{number}/stream")
        assert response.status_code == 200, response.text[:320]
        return self.get(f"/tasks/{ref}")


class WorkbenchRuntime:
    """多次启停实际工作台进程资源，保留同一测试库。"""

    def __init__(self, root: Path, databases: dict[str, PostgresDatabase]) -> None:
        """构建临时运行根和独立账户库，创建一次凭据。"""
        self.plan = _plan(Path(__file__).resolve().parents[3], root / "state", databases)
        self.password = secrets.token_urlsafe(30)
        self.accounts = _initialize_accounts(
            databases["wb_identity"], "admin", self.password,
            organization_context_ref="workbench_test_organization", department_ref="fixture-dept",
        )
        self.static_root = _static_root(root)

    def create_application(self) -> FastAPI:
        """重新组合全新的容器及其任务调度器。"""
        return _application(self.plan, self.accounts, self.static_root)

    @contextmanager
    def start(self) -> Iterator[BrowserSession]:
        """TestClient 生命周期管理显式关闭后台任务及连接池。"""
        with TestClient(self.create_application(), base_url=ORIGIN) as http:
            yield BrowserSession(http, self.password)
