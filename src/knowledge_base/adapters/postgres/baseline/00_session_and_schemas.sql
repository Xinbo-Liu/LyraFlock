-- 知识库当前唯一建库基线；空库按此安装，现有目录必须匹配当前完整身份。
-- 固定角色与数据库由 kb-postgres-init-once 创建；最终目录由读取器独立验证。
SET LOCAL lock_timeout = '10s';
SET LOCAL statement_timeout = '5min';
SET LOCAL check_function_bodies = false;
SET LOCAL search_path = '';
SET LOCAL default_table_access_method = 'heap';
SET LOCAL ROLE kb_control_owner;
GRANT CREATE ON DATABASE knowledge_base TO kb_catalog_owner;

SET LOCAL ROLE kb_catalog_owner;
--
-- Name: kb_catalog; Type: SCHEMA; Schema: -; Owner: kb_catalog_owner
--

CREATE SCHEMA kb_catalog;


ALTER SCHEMA kb_catalog OWNER TO kb_catalog_owner;
GRANT USAGE ON SCHEMA kb_catalog TO kb_control_owner;
GRANT USAGE ON SCHEMA kb_catalog TO kb_query_reader;
GRANT USAGE ON SCHEMA kb_catalog TO kb_control_service;


SET LOCAL ROLE kb_control_owner;
--
-- Name: kb_control; Type: SCHEMA; Schema: -; Owner: kb_control_owner
--

CREATE SCHEMA kb_control;


ALTER SCHEMA kb_control OWNER TO kb_control_owner;
GRANT USAGE ON SCHEMA kb_control TO kb_catalog_owner;
GRANT USAGE ON SCHEMA kb_control TO kb_control_service;
GRANT USAGE ON SCHEMA kb_control TO kb_import_build_service;
GRANT USAGE ON SCHEMA kb_control TO kb_query_reader;

SET LOCAL default_tablespace = '';

SET LOCAL default_table_access_method = heap;


SET LOCAL ROLE kb_catalog_owner;
--
