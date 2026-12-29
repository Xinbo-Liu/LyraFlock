"""独立 wb_ocr 职责域首装结构；元数据、原图与结果载荷分别持有。"""

from app.infrastructure.postgres.schema import ddl_fingerprint

STORAGE_VERSION = 2
POSTGRES_DDL: tuple[str, ...] = (
    """CREATE TABLE quota (
        account_ref TEXT COLLATE "C" PRIMARY KEY,
        used_bytes BIGINT NOT NULL CHECK(used_bytes>=0)
    )""",
    "INSERT INTO quota VALUES ('',0)",
    """CREATE TABLE consumer (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner_ref TEXT COLLATE "C",
        expires_at BIGINT NOT NULL DEFAULT 0
    )""",
    "INSERT INTO consumer(singleton) VALUES (1)",
    """CREATE TABLE batch (
        batch_ref TEXT COLLATE "C" PRIMARY KEY, request_ref TEXT COLLATE "C" NOT NULL,
        account_ref TEXT COLLATE "C" NOT NULL, partition_ref TEXT COLLATE "C" NOT NULL,
        request_digest TEXT COLLATE "C" NOT NULL, actor_json TEXT NOT NULL,
        created_at BIGINT NOT NULL, submitted_at BIGINT,
        cancelled BOOLEAN NOT NULL DEFAULT FALSE, deleted_at BIGINT, governance_digest TEXT,
        binding_json TEXT NOT NULL, selection_json TEXT NOT NULL,
        UNIQUE(account_ref,partition_ref,request_ref)
    )""",
    "CREATE INDEX batch_owner ON batch(account_ref,partition_ref,batch_ref)",
    "CREATE INDEX batch_recycle ON batch(deleted_at) WHERE deleted_at IS NOT NULL",
    """CREATE TABLE image (
        image_ref TEXT COLLATE "C" PRIMARY KEY,
        batch_ref TEXT COLLATE "C" NOT NULL REFERENCES batch(batch_ref) ON DELETE CASCADE,
        position INTEGER NOT NULL CHECK(position>=0 AND position<20), filename TEXT NOT NULL,
        media_type TEXT NOT NULL CHECK(media_type IN ('image/png','image/jpeg')),
        size_bytes BIGINT NOT NULL CHECK(size_bytes>0 AND size_bytes<=10485760),
        width INTEGER, height INTEGER,
        state TEXT NOT NULL CHECK(state IN ('pending','ready','failed')), failure_code TEXT,
        source_bytes BIGINT NOT NULL CHECK(source_bytes>=0),
        result_reserve BIGINT NOT NULL CHECK(result_reserve>=0),
        content_digest TEXT COLLATE "C", latest_attempt_ref TEXT COLLATE "C",
        UNIQUE(batch_ref,position)
    )""",
    """CREATE TABLE image_content (
        image_ref TEXT COLLATE "C" PRIMARY KEY REFERENCES image(image_ref) ON DELETE CASCADE,
        content BYTEA NOT NULL CHECK(octet_length(content)>0 AND octet_length(content)<=10485760)
    )""",
    """CREATE TABLE attempt (
        attempt_ref TEXT COLLATE "C" PRIMARY KEY,
        image_ref TEXT COLLATE "C" NOT NULL REFERENCES image(image_ref) ON DELETE CASCADE,
        state TEXT NOT NULL CHECK(state IN ('queued','running','succeeded','degraded','failed','cancelled')),
        binding_json TEXT NOT NULL,
        created_at BIGINT NOT NULL, started_at BIGINT, finished_at BIGINT,
        failure_code TEXT, result_bytes BIGINT NOT NULL CHECK(result_bytes>=0),
        reserved_bytes BIGINT NOT NULL CHECK(reserved_bytes>=0), selection_json TEXT NOT NULL
    )""",
    "CREATE INDEX attempt_image ON attempt(image_ref,attempt_ref)",
    "CREATE INDEX attempt_queue ON attempt(attempt_ref) WHERE state='queued'",
    "CREATE UNIQUE INDEX attempt_active_image ON attempt(image_ref) WHERE state IN ('queued','running')",
    """CREATE TABLE result (
        attempt_ref TEXT COLLATE "C" PRIMARY KEY REFERENCES attempt(attempt_ref) ON DELETE CASCADE,
        content BYTEA NOT NULL CHECK(octet_length(content)>0 AND octet_length(content)<=4194304)
    )""",
)
SCHEMA_FINGERPRINT = ddl_fingerprint(POSTGRES_DDL)
