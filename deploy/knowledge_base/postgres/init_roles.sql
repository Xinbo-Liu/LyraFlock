-- kb-postgres-init-once 的离线角色/数据库初始化。仅以 initdb 的本地 peer 超级用户执行。
\set ON_ERROR_STOP on
\set VERBOSITY terse
\set QUIET on

\o /dev/null
SELECT pg_catalog.set_config('lyraflock_kb.secret_root', :'secret_root', false);
\o

BEGIN;
SET LOCAL password_encryption = 'scram-sha-256';

CREATE ROLE kb_control_owner
    NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE kb_catalog_owner
    NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;

DO $block$
DECLARE
    binding record;
    document_json json;
    document jsonb;
    document_bytes bytea;
    password_value text;
    secret_path text;
    allowed_keys constant text[] := ARRAY[
        'connect_timeout', 'dbname', 'host', 'password', 'port', 'sslmode', 'user'
    ];
    actual_keys text[];
    key_count integer;
    distinct_key_count integer;
BEGIN
    FOR binding IN
        SELECT * FROM (VALUES
            ('kb_backup_reader', 'postgres_backup_reader_credentials', true),
            ('kb_control_service', 'postgres_control_service_credentials', false),
            ('kb_import_build_service', 'postgres_import_build_service_credentials', false),
            ('kb_migrator', 'postgres_migrator_credentials', false),
            ('kb_query_reader', 'postgres_query_reader_credentials', false)
        ) AS role_binding(role_name, secret_name, replication)
    LOOP
        secret_path := pg_catalog.current_setting('lyraflock_kb.secret_root') || '/' || binding.secret_name;
        IF (pg_catalog.pg_stat_file(secret_path, true)).size IS NULL
           OR (pg_catalog.pg_stat_file(secret_path, true)).size > 65536 THEN
            RAISE EXCEPTION USING MESSAGE = 'postgres_connection_file_size_invalid';
        END IF;
        document_bytes := pg_catalog.pg_read_binary_file(secret_path, 0, 65536, false);
        -- convert_from 同时拒绝非法 UTF-8 与 PostgreSQL text 不可表示的 NUL 字节。
        document_json := pg_catalog.convert_from(document_bytes, 'UTF8')::json;
        IF pg_catalog.json_typeof(document_json) <> 'object' THEN
            RAISE EXCEPTION USING MESSAGE = 'postgres_connection_file_not_object';
        END IF;
        SELECT pg_catalog.count(*), pg_catalog.count(DISTINCT key),
               pg_catalog.array_agg(key ORDER BY pg_catalog.convert_to(key, 'UTF8'))
          INTO key_count, distinct_key_count, actual_keys
          FROM pg_catalog.json_object_keys(document_json) AS keys(key);
        IF key_count <> distinct_key_count OR actual_keys IS DISTINCT FROM allowed_keys THEN
            RAISE EXCEPTION USING MESSAGE = 'postgres_connection_file_keys_invalid';
        END IF;
        document := document_json::jsonb;
        IF pg_catalog.jsonb_typeof(document -> 'user') IS DISTINCT FROM 'string'
           OR pg_catalog.jsonb_typeof(document -> 'dbname') IS DISTINCT FROM 'string'
           OR pg_catalog.jsonb_typeof(document -> 'host') IS DISTINCT FROM 'string'
           OR pg_catalog.jsonb_typeof(document -> 'password') IS DISTINCT FROM 'string'
           OR pg_catalog.jsonb_typeof(document -> 'sslmode') IS DISTINCT FROM 'string'
           OR document ->> 'user' IS DISTINCT FROM binding.role_name
           OR document ->> 'dbname' IS DISTINCT FROM 'knowledge_base'
           OR document ->> 'host' IS DISTINCT FROM 'kb-postgres'
           OR pg_catalog.jsonb_typeof(document -> 'port') <> 'number'
           OR (document ->> 'port')::integer <> 5432
           OR pg_catalog.jsonb_typeof(document -> 'connect_timeout') <> 'number'
           OR (document ->> 'connect_timeout')::integer <> 5
           OR document ->> 'sslmode' IS DISTINCT FROM 'disable'
           OR EXISTS (
               SELECT 1
                 FROM pg_catalog.jsonb_each_text(document) AS field(key, value)
                WHERE field.value ~ '[[:cntrl:]]'
           ) THEN
            RAISE EXCEPTION USING MESSAGE = 'postgres_connection_file_identity_invalid';
        END IF;
        password_value := document ->> 'password';
        IF pg_catalog.octet_length(password_value) < 32
           OR pg_catalog.octet_length(password_value) > 1024
           OR password_value ~ '[[:cntrl:]]' THEN
            RAISE EXCEPTION USING MESSAGE = 'postgres_connection_file_password_invalid';
        END IF;
        EXECUTE pg_catalog.format(
            'CREATE ROLE %I LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE %s NOBYPASSRLS PASSWORD %L',
            binding.role_name,
            CASE WHEN binding.replication THEN 'REPLICATION' ELSE 'NOREPLICATION' END,
            password_value
        );
        document := NULL;
        document_bytes := NULL;
        password_value := NULL;
    END LOOP;
END;
$block$;

GRANT kb_control_owner, kb_catalog_owner TO kb_migrator
    WITH INHERIT FALSE, SET TRUE;
GRANT pg_checkpoint TO kb_control_service WITH ADMIN FALSE, INHERIT TRUE, SET FALSE;
COMMIT;

CREATE DATABASE knowledge_base
    WITH OWNER = kb_control_owner ENCODING = 'UTF8' TEMPLATE = template0;

\connect knowledge_base

REVOKE ALL ON DATABASE knowledge_base FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
SET ROLE kb_control_owner;
GRANT CONNECT ON DATABASE knowledge_base
    TO kb_migrator, kb_control_service, kb_import_build_service, kb_query_reader;
RESET ROLE;

-- PostgreSQL 关系删除完成只能由控制 owner 对准备阶段记录的旧文件路径做只读复核。
REVOKE EXECUTE ON FUNCTION pg_catalog.pg_stat_file(text, boolean) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pg_catalog.pg_stat_file(text, boolean) TO kb_control_owner;

-- 维护只获精确系统能力；实际表 MAINTAIN 由唯一 schema 迁移授予。
REVOKE EXECUTE ON FUNCTION pg_catalog.pg_ls_dir(text), pg_catalog.pg_ls_waldir(), pg_catalog.pg_switch_wal() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pg_catalog.pg_ls_dir(text), pg_catalog.pg_ls_waldir() TO kb_control_owner;
GRANT EXECUTE ON FUNCTION pg_catalog.pg_switch_wal() TO kb_control_service;

-- 旧 WAL 不可仅重命名后当作清理完成；知识库专用实例禁用回收并保持新段清零。
ALTER SYSTEM SET wal_recycle = 'off';
ALTER SYSTEM SET wal_init_zero = 'on';

-- initdb 超级用户仍承担集群所有权，但不再可登录，且临时口令 verifier 被销毁。
ALTER ROLE postgres NOLOGIN PASSWORD NULL;

DO $block$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_catalog.pg_authid AS role
         WHERE role.rolname = 'postgres'
           AND NOT role.rolcanlogin
           AND role.rolpassword IS NULL
    ) THEN
        RAISE EXCEPTION USING MESSAGE = 'postgres_bootstrap_identity_not_destroyed';
    END IF;
END;
$block$;
