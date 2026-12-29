"""应用库和知识库共用的 PostgreSQL 18 非受管对象判定，只声明目录查询，不建立连接。"""

from typing import Final

# 两套库都保留空的 public。用依赖关系覆盖其中各类对象，避免按表、函数或类型逐项猜测。
# 大对象、复制和服务器配置等没有所属模式。pg_subscription 在集群内共享，只检查目标数据库。
# 所有行都只返回固定的类别，不读取订阅连接信息、外部地址、大对象内容或用户自定义名称。
UNMANAGED_DATABASE_OBJECTS_SQL: Final[str] = """
    SELECT 'missing_public' AS category WHERE pg_catalog.to_regnamespace('public') IS NULL
    UNION ALL SELECT 'public' WHERE EXISTS (
        SELECT FROM pg_catalog.pg_depend
        WHERE refclassid = 'pg_catalog.pg_namespace'::pg_catalog.regclass
          AND refobjid = pg_catalog.to_regnamespace('public')
    )
    UNION ALL SELECT 'large_object' WHERE EXISTS (SELECT FROM pg_catalog.pg_largeobject_metadata)
    UNION ALL SELECT 'publication' WHERE EXISTS (SELECT FROM pg_catalog.pg_publication)
    UNION ALL SELECT 'subscription' WHERE EXISTS (
        SELECT FROM pg_catalog.pg_subscription AS subscription
        JOIN pg_catalog.pg_database AS db ON db.oid = subscription.subdbid
        WHERE db.datname = pg_catalog.current_database()
    )
    UNION ALL SELECT 'event_trigger' WHERE EXISTS (SELECT FROM pg_catalog.pg_event_trigger)
    UNION ALL SELECT 'foreign_data_wrapper' WHERE EXISTS (SELECT FROM pg_catalog.pg_foreign_data_wrapper)
    UNION ALL SELECT 'extension' WHERE EXISTS (SELECT FROM pg_catalog.pg_extension WHERE extname <> 'plpgsql')
"""
