-- 批量读取项目对象的准确身份、原生注释和 COMMENT 地址；不读取业务行或秘密。
WITH relations AS (
    SELECT c.*, n.nspname, pg_catalog.pg_get_userbyid(c.relowner) AS owner,
           pg_catalog.format('%I.%I', n.nspname, c.relname) AS identity
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname IN ('kb_catalog', 'kb_control')
), objects AS (
    SELECT 'database' AS kind, d.datname::text AS identity,
           pg_catalog.pg_get_userbyid(d.datdba) AS owner,
           'DATABASE ' || pg_catalog.quote_ident(d.datname) AS address,
           '数据库'::text AS definition,
           pg_catalog.shobj_description(d.oid, 'pg_database') AS comment,
           NULL::text AS parent, NULL::text AS derived_kind, NULL::text AS derived_identity
    FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database()
    UNION ALL
    SELECT 'schema', n.nspname, pg_catalog.pg_get_userbyid(n.nspowner),
           'SCHEMA ' || pg_catalog.quote_ident(n.nspname), '命名空间',
           pg_catalog.obj_description(n.oid, 'pg_namespace'), NULL, NULL, NULL
    FROM pg_catalog.pg_namespace n WHERE n.nspname IN ('kb_catalog', 'kb_control')
    UNION ALL
    SELECT CASE c.relkind WHEN 'v' THEN 'view' WHEN 'i' THEN 'index' ELSE 'table' END,
           c.identity, c.owner,
           CASE c.relkind WHEN 'v' THEN 'VIEW ' WHEN 'i' THEN 'INDEX ' ELSE 'TABLE ' END || c.identity,
           CASE c.relkind WHEN 'v' THEN pg_catalog.pg_get_viewdef(c.oid, true)
                          WHEN 'i' THEN pg_catalog.pg_get_indexdef(c.oid) ELSE '持久业务表' END,
           pg_catalog.obj_description(c.oid, 'pg_class'),
           t.identity,
           CASE WHEN k.oid IS NOT NULL THEN 'constraint' END,
           CASE WHEN k.oid IS NOT NULL THEN t.identity || '.' || k.conname END
    FROM relations c
    LEFT JOIN pg_catalog.pg_index i ON i.indexrelid = c.oid
    LEFT JOIN relations t ON t.oid = i.indrelid
    LEFT JOIN pg_catalog.pg_constraint k ON k.conindid = c.oid AND k.contype IN ('p', 'u', 'x')
    WHERE c.relkind IN ('r', 'v', 'i')
    UNION ALL
    SELECT 'column', c.identity || '.' || a.attname, c.owner,
           'COLUMN ' || c.identity || '.' || pg_catalog.quote_ident(a.attname),
           pg_catalog.format_type(a.atttypid, a.atttypmod)
             || CASE WHEN a.attnotnull THEN ' NOT NULL' ELSE ' NULL' END
             || COALESCE(' DEFAULT ' || pg_catalog.pg_get_expr(d.adbin, d.adrelid), ''),
           pg_catalog.col_description(c.oid, a.attnum), c.identity, NULL, NULL
    FROM relations c
    JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
    LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = c.oid AND d.adnum = a.attnum
    WHERE c.relkind IN ('r', 'v')
    UNION ALL
    SELECT 'function',
           pg_catalog.format('%I.%I(%s)', n.nspname, p.proname, pg_catalog.oidvectortypes(p.proargtypes)),
           pg_catalog.pg_get_userbyid(p.proowner),
           'FUNCTION ' || pg_catalog.format('%I.%I(%s)', n.nspname, p.proname,
                                             pg_catalog.pg_get_function_identity_arguments(p.oid)),
           pg_catalog.pg_get_functiondef(p.oid),
           pg_catalog.obj_description(p.oid, 'pg_proc'), n.nspname, NULL, NULL
    FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname IN ('kb_catalog', 'kb_control')
    UNION ALL
    SELECT 'constraint', c.identity || '.' || k.conname, c.owner,
           'CONSTRAINT ' || pg_catalog.quote_ident(k.conname) || ' ON ' || c.identity,
           pg_catalog.pg_get_constraintdef(k.oid, true),
           pg_catalog.obj_description(k.oid, 'pg_constraint'), c.identity,
           CASE WHEN k.contype = 'n' THEN 'column' END,
           CASE WHEN k.contype = 'n' THEN c.identity || '.' || a.attname END
    FROM pg_catalog.pg_constraint k JOIN relations c ON c.oid = k.conrelid
    LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.conkey[1]
    UNION ALL
    SELECT 'trigger', c.identity || '.' || t.tgname, c.owner,
           'TRIGGER ' || pg_catalog.quote_ident(t.tgname) || ' ON ' || c.identity,
           pg_catalog.pg_get_triggerdef(t.oid, true),
           pg_catalog.obj_description(t.oid, 'pg_trigger'), c.identity, NULL, NULL
    FROM pg_catalog.pg_trigger t JOIN relations c ON c.oid = t.tgrelid WHERE NOT t.tgisinternal
    UNION ALL
    SELECT 'policy', c.identity || '.' || p.polname, c.owner,
           'POLICY ' || pg_catalog.quote_ident(p.polname) || ' ON ' || c.identity,
           pg_catalog.format('command=%s; permissive=%s; roles=%s; USING (%s); WITH CHECK (%s)',
               p.polcmd, p.polpermissive,
               ARRAY(SELECT CASE WHEN role_oid=0 THEN 'PUBLIC'
                          ELSE pg_catalog.pg_get_userbyid(role_oid)::text END
                     FROM unnest(p.polroles) AS role_oid ORDER BY role_oid), pg_catalog.pg_get_expr(p.polqual, p.polrelid),
               pg_catalog.pg_get_expr(p.polwithcheck, p.polrelid)),
           pg_catalog.obj_description(p.oid, 'pg_policy'), c.identity, NULL, NULL
    FROM pg_catalog.pg_policy p JOIN relations c ON c.oid = p.polrelid
)
SELECT kind, identity, owner, address, definition, comment, parent, derived_kind, derived_identity
FROM objects ORDER BY kind, identity;
