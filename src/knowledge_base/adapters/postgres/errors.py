"""在具体 PG 适配器边界转换已知失败；不吞取消、程序错误或领域裁决。"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Final

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.postgres.contract import (
    PostgresConnectionError,
    PostgresCredentialError,
    PostgresStatementExecutionError,
    PostgresStatementRejectedError,
)
from knowledge_base.ports.errors import (
    KnowledgeCommandError,
    KnowledgeCommandFailureV1,
    KnowledgeReadError,
    KnowledgeReadFailureV1,
)

_CONTENT_ACCESS_FAILURE_CODES: Final[frozenset[str]] = frozenset({
    "evaluation_object_access_unavailable", "evaluation_object_unavailable", "evaluation_axis_unavailable",
})


@contextmanager
def postgres_read_errors_v1() -> Iterator[None]:
    """覆盖读取连接、语句和事务退出；受控正文拒绝保留当前授权语义。

    管理读取被拒绝时只报告不可见，不能向调用方暴露对象是否存在。

    产出:
        本次读取的异常转换边界。
    """
    try:
        yield
    except (PostgresConnectionError, PostgresCredentialError) as error:
        raise KnowledgeReadError(KnowledgeReadFailureV1.UNAVAILABLE) from error
    except PostgresStatementRejectedError as error:
        if error.failure_code in _CONTENT_ACCESS_FAILURE_CODES:
            raise KnowledgeContractError(error.failure_code) from error
        if error.failure_code == "management_access_denied":
            raise KnowledgeReadError(KnowledgeReadFailureV1.NOT_FOUND) from error
        raise KnowledgeReadError(KnowledgeReadFailureV1.INTEGRITY_FAILED) from error
    except PostgresStatementExecutionError as error:
        raise KnowledgeReadError(KnowledgeReadFailureV1.INTEGRITY_FAILED) from error


@contextmanager
def postgres_command_errors_v1() -> Iterator[None]:
    """覆盖提交连接、语句和事务退出；只有明确拒绝允许修订后再次提交。

    产出:
        本次提交的异常转换边界。
    """
    try:
        yield
    except PostgresStatementRejectedError as error:
        if error.failure_code in _CONTENT_ACCESS_FAILURE_CODES:
            raise KnowledgeContractError(error.failure_code) from error
        raise KnowledgeCommandError(KnowledgeCommandFailureV1.REJECTED, failure_code=error.failure_code) from error
    except (PostgresConnectionError, PostgresCredentialError) as error:
        raise KnowledgeCommandError(KnowledgeCommandFailureV1.UNAVAILABLE) from error
    except PostgresStatementExecutionError as error:
        raise KnowledgeCommandError(KnowledgeCommandFailureV1.EXECUTION_FAILED) from error
