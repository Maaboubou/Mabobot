#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
配置服务 - 新架构实现
从数据库中读取设置
"""

import logging
import time
import os
from contextlib import nullcontext
from threading import RLock
from sqlalchemy.orm import Session
from app.models.base import SessionLocal
from app.models.setting import Setting

logger = logging.getLogger(__name__)

_settings_cache = {}
_cache_lock = RLock()
_cache_expiry = 300
_missing = object()


def clear_settings_cache():
    with _cache_lock:
        _settings_cache.clear()


def read_setting(key, default=None, *, db=None, raw=False):
    # Keep raw console values and decoded runtime values in one entry. Never
    # retain an ORM Session or use the first caller's default for another caller.
    bind = db.get_bind() if db is not None else getattr(SessionLocal, "kw", {}).get("bind", SessionLocal)
    with _cache_lock:
        now = time.monotonic()
        expires, values = _settings_cache.get((bind, key), (0, _missing))
        if now >= expires:
            with (nullcontext(db) if db is not None else SessionLocal()) as session:
                setting = session.query(Setting).filter(Setting.key == key).first()
                values = (setting.value, setting.get_value()) if setting else _missing
            _settings_cache[bind, key] = now + _cache_expiry, values
        return default if values is _missing else values[0 if raw else 1]


def get_setting(key: str, default=None, db: Session = None):
    try:
        return read_setting(key, default, db=db)
    except Exception as exc:
        logger.error("Error getting setting %r from database: %s", key, exc)
        return default


def update_setting(key: str, value, db: Session = None):
    """
    更新或创建一个设置项。
    """
    # 如果没有传入db session，则创建一个新的
    db_needs_close = False
    if db is None:
        db = SessionLocal()
        db_needs_close = True

    try:
        setting = db.query(Setting).filter(Setting.key == key).first()
        if setting:
            setting.set_value(value)
        else:
            setting = Setting(key=key)
            setting.set_value(value)
            db.add(setting)

        db.commit()

        clear_settings_cache()

        return True
    except Exception as e:
        logger.error(f"Error updating setting '{key}': {e}")
        db.rollback()
        return False
    finally:
        if db_needs_close:
            db.close()

def reload_from_env():
    """
    从.env文件重新加载配置到数据库
    用于热重载配置，会读取 .env 中的所有非空键值对
    """
    logger.info("🔄 正在从.env文件重新加载配置...")

    # 加载.env文件
    env_path = os.path.join(os.getcwd(), ".env")

    if not os.path.exists(env_path):
        logger.warning(f"⚠️ 找不到 .env 文件: {env_path}")
        return 0

    # 直接使用 dotenv_values 读取字典形式，避免硬编码列表
    from dotenv import dotenv_values
    env_dict = dotenv_values(env_path)

    updated_count = 0
    if not env_dict:
        logger.warning("⚠️ .env 文件为空或解析失败")
        return 0

    for key, value in env_dict.items():
        if value is not None and value.strip() != "":
            if update_setting(key, value):
                logger.info(f"✅ 重新加载 {key}")
                updated_count += 1
            else:
                logger.error(f"❌ 重新加载 {key} 失败")

    # 清除缓存
    clear_settings_cache()

    logger.info(f"✅ 重新加载完成，更新了 {updated_count} 个配置项")
    return updated_count
