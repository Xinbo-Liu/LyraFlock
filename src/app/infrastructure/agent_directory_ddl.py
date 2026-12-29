"""工作台智能体目录、版本、授权与初始角色的首装结构，运行时不执行 DDL。"""

from app.application.agents.defaults import INITIAL_AGENTS

DIRECTORY_DDL = (
    """CREATE TABLE app_core.workspace_agents (
        agent_id TEXT COLLATE "C" PRIMARY KEY,
        scope TEXT NOT NULL CHECK (scope IN ('platform','organization','personal')),
        organization_ref TEXT COLLATE "C", creator_ref TEXT COLLATE "C" NOT NULL, owner_partition TEXT COLLATE "C",
        revision BIGINT NOT NULL CHECK (revision > 0), draft_version BIGINT NOT NULL CHECK (draft_version > 0),
        published_version BIGINT, enabled BOOLEAN NOT NULL, created_at BIGINT NOT NULL,
        CHECK ((scope = 'platform') = (organization_ref IS NULL)),
        CHECK ((scope = 'personal') = (owner_partition IS NOT NULL)),
        CHECK (published_version IS NULL OR published_version BETWEEN 1 AND draft_version),
        CHECK (NOT enabled OR published_version IS NOT NULL)
    )""",
    """CREATE TABLE app_core.workspace_agent_versions (
        agent_id TEXT COLLATE "C" NOT NULL REFERENCES app_core.workspace_agents,
        version BIGINT NOT NULL CHECK (version > 0), author_ref TEXT COLLATE "C" NOT NULL,
        configuration_json TEXT NOT NULL CHECK (octet_length(configuration_json) <= 131072),
        created_at BIGINT NOT NULL, PRIMARY KEY (agent_id, version)
    )""",
    """CREATE TABLE app_core.workspace_agent_audit (
        agent_id TEXT COLLATE "C" NOT NULL, revision BIGINT NOT NULL, version BIGINT NOT NULL,
        actor_ref TEXT COLLATE "C" NOT NULL, action TEXT NOT NULL, created_at BIGINT NOT NULL,
        PRIMARY KEY (agent_id, revision),
        FOREIGN KEY (agent_id, version) REFERENCES app_core.workspace_agent_versions
    )""",
    """CREATE TABLE app_core.workspace_agent_preferences (
        agent_id TEXT COLLATE "C" NOT NULL REFERENCES app_core.workspace_agents,
        owner_partition TEXT COLLATE "C" NOT NULL, favorite BOOLEAN NOT NULL DEFAULT FALSE, last_used_at BIGINT,
        PRIMARY KEY (owner_partition, agent_id)
    )""",
    """CREATE TABLE app_core.workspace_agent_selections (
        authorization_space_ref TEXT COLLATE "C" NOT NULL, conversation_id TEXT COLLATE "C" NOT NULL,
        revision BIGINT NOT NULL CHECK (revision > 0), agent_id TEXT COLLATE "C", version BIGINT,
        preview BOOLEAN NOT NULL DEFAULT FALSE,
        PRIMARY KEY (authorization_space_ref, conversation_id),
        FOREIGN KEY (authorization_space_ref, conversation_id)
            REFERENCES app_core.conversations ON DELETE CASCADE,
        FOREIGN KEY (agent_id, version) REFERENCES app_core.workspace_agent_versions MATCH FULL,
        CHECK (NOT preview OR agent_id IS NOT NULL)
    )""",
    "CREATE INDEX workspace_active_tasks ON app_core.agent_tasks (principal_id, owner_namespace) "
    "WHERE owner_source='workbench' AND state IN ('queued','running','waiting_input')",
    "CREATE INDEX workspace_agent_org ON app_core.workspace_agents (scope, organization_ref, owner_partition)",
)


def _initial_agents() -> tuple[str, ...]:
    """安装时从发行版内的静态清单生成初始版本；所有运行期写入都使用绑定参数。"""
    statements: list[str] = []
    timestamp = "(extract(epoch FROM transaction_timestamp()) * 1000000)::bigint"
    for key, configuration in INITIAL_AGENTS.items():
        raw = configuration.model_dump_json().replace("'", "''")
        statements.extend((
            "INSERT INTO app_core.workspace_agents VALUES "
            f"('{key}', 'platform', NULL, 'installation', NULL, 1, 1, 1, TRUE, {timestamp})",
            "INSERT INTO app_core.workspace_agent_versions VALUES "
            f"('{key}', 1, 'installation', '{raw}', {timestamp})",
            "INSERT INTO app_core.workspace_agent_audit VALUES "
            f"('{key}', 1, 1, 'installation', 'publish', {timestamp})",
        ))
    return tuple(statements)


AGENT_DDL = DIRECTORY_DDL + _initial_agents()
