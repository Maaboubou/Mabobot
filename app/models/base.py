"""
数据库基础模型
"""

import logging
import os

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker


logger = logging.getLogger(__name__)

# 数据库配置
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///data/database.db")


def configure_sqlite(connection, _record):
    connection.execute("PRAGMA busy_timeout=30000")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA foreign_keys=ON")


engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {})
if engine.dialect.name == "sqlite":
    event.listen(engine, "connect", configure_sqlite)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def drop_legacy_knowledge_base_columns(bind=None):
    """Permanently remove the retired per-chat knowledge-base configuration."""
    active_engine = bind or engine
    inspector = inspect(active_engine)
    if not inspector.has_table("user_permissions"):
        return []

    existing = {column["name"] for column in inspector.get_columns("user_permissions")}
    obsolete = [name for name in ("kb_enabled", "kb_id") if name in existing]
    if not obsolete:
        return []

    quote = active_engine.dialect.identifier_preparer.quote
    table_name = quote("user_permissions")
    with active_engine.begin() as connection:
        for column_name in obsolete:
            connection.execute(
                text(f"ALTER TABLE {table_name} DROP COLUMN {quote(column_name)}")
            )
            logger.info("已删除弃用的知识库字段: user_permissions.%s", column_name)
    return obsolete


def ensure_wechat_user_access_columns(bind=None):
    """Apply the small forward migration required by existing SQLite installs."""
    active_engine = bind or engine
    inspector = inspect(active_engine)
    if not inspector.has_table("wechat_users"):
        return []

    existing = {column["name"] for column in inspector.get_columns("wechat_users")}
    added = []
    quote = active_engine.dialect.identifier_preparer.quote
    if "codex_scope_key" not in existing:
        with active_engine.begin() as connection:
            connection.execute(text("ALTER TABLE wechat_users ADD COLUMN codex_scope_key VARCHAR"))
        added.append("codex_scope_key")
    if "codex_access_mode" not in existing:
        with active_engine.begin() as connection:
            connection.execute(
                text(
                    f"ALTER TABLE {quote('wechat_users')} "
                    f"ADD COLUMN {quote('codex_access_mode')} "
                    "VARCHAR NOT NULL DEFAULT 'isolated'"
                )
            )
        logger.info("已添加 Codex 聊天访问策略字段: wechat_users.codex_access_mode")
        added.append("codex_access_mode")
    if "policy_version" not in existing:
        with active_engine.begin() as connection:
            connection.execute(
                text(
                    f"ALTER TABLE {quote('wechat_users')} "
                    f"ADD COLUMN {quote('policy_version')} "
                    "INTEGER NOT NULL DEFAULT 1"
                )
            )
        logger.info("已添加聊天策略版本字段: wechat_users.policy_version")
        added.append("policy_version")
    if "attachment_content_review_enabled" in existing:
        with active_engine.begin() as connection:
            connection.execute(text("ALTER TABLE wechat_users DROP COLUMN attachment_content_review_enabled"))
    return added


def ensure_assistant_policy_columns(bind=None):
    """Extend existing chat policy tables without changing their settings."""
    active_engine = bind or engine
    inspector = inspect(active_engine)
    if not inspector.has_table("assistant_chat_policies"):
        return []
    existing = {
        column["name"] for column in inspector.get_columns("assistant_chat_policies")
    }
    columns = {"codex_profile_id": "VARCHAR", "wait_for_following_image": "BOOLEAN NOT NULL DEFAULT FALSE"}
    added = []
    with active_engine.begin() as connection:
        for name, ddl in columns.items():
            if name not in existing:
                connection.execute(text(f"ALTER TABLE assistant_chat_policies ADD COLUMN {name} {ddl}"))
                added.append(name)
    return added


def migrate_legacy_current_codex_bindings(bind=None):
    """Map the retired ``__current__`` choice to inherited managed Profile use."""
    active_engine = bind or engine
    inspector = inspect(active_engine)
    if not inspector.has_table("assistant_chat_policies"):
        return 0
    existing = {
        column["name"] for column in inspector.get_columns("assistant_chat_policies")
    }
    if "codex_profile_id" not in existing:
        return 0
    quote = active_engine.dialect.identifier_preparer.quote
    with active_engine.begin() as connection:
        result = connection.execute(
            text(
                f"UPDATE {quote('assistant_chat_policies')} "
                f"SET {quote('codex_profile_id')} = NULL "
                f"WHERE {quote('codex_profile_id')} = :legacy_value"
            ),
            {"legacy_value": "__current__"},
        )
    migrated = int(result.rowcount or 0)
    if migrated:
        logger.info("已迁移 %s 条旧版当前 Codex 绑定为默认 Profile", migrated)
    return migrated


def get_db():
    """获取数据库会话"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def drop_legacy_memory_columns(bind=None):
    """Remove configuration columns for the deleted generated-memory engine."""
    active_engine = bind or engine
    inspector = inspect(active_engine)
    quote = active_engine.dialect.identifier_preparer.quote
    removed = []
    with active_engine.begin() as connection:
        for table in ("user_permissions", "assistant_chat_policies"):
            if inspector.has_table(table) and "memory_profile" in {
                column["name"] for column in inspector.get_columns(table)
            }:
                connection.execute(text(f"ALTER TABLE {quote(table)} DROP COLUMN memory_profile"))
                removed.append(table)
    return removed


def create_tables():
    """创建所有表"""
    # 导入所有模型以确保它们被注册
    from . import setting
    from . import gemini_reply_key
    from . import user_permission  # 先导入WeChatUser
    from . import chatbot_role    # 后导入引用WeChatUser的模型
    from . import chatbot_judge   # Judge 配置与用户绑定
    from . import assistant_policy
    from . import chat_plugin_config
    from . import plugin_config_template

    from . import codex_permission
    existing_install = inspect(engine).has_table("wechat_users")
    Base.metadata.create_all(bind=engine)
    # create_all skips indexes on tables that already exist.
    if existing_install:
        user_permission.permission_lookup.create(engine, checkfirst=True)
        chatbot_role.user_role_lookup.create(engine, checkfirst=True)
    drop_legacy_memory_columns()
    drop_legacy_knowledge_base_columns(engine)
    ensure_wechat_user_access_columns(engine)
    ensure_assistant_policy_columns(engine)
    migrate_legacy_current_codex_bindings(engine)
    assistant_policy.migrate_legacy_assistant_permissions(engine)
    from app.services.codex_permission_service import migrate_permissions
    migrate_permissions(engine, existing_install=existing_install)
