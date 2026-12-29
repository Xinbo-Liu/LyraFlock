"""任务持久测试统一使用 asyncio；真实 PostgreSQL fixture 与测试共享事件循环。"""

from tests.postgres_store_fixtures import conversation_database as conversation_database
from tests.postgres_store_fixtures import factory as factory
from tests.postgres_store_fixtures import postgres_test_deployment_kind as postgres_test_deployment_kind
