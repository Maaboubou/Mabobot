#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
系统设置服务 - 读写数据库中的配置
"""

from sqlalchemy.orm import Session
from app.models.setting import Setting
from app.services.config_service import clear_settings_cache, read_setting


class SettingsService:
    def __init__(self, db_session: Session):
        self.db = db_session

    def get(self, key: str, default: str = None) -> str:
        """获取单个设置项，带缓存"""
        return read_setting(key, default, db=self.db, raw=True)

    def set(self, key: str, value: str, description: str = None, category: str = "default"):
        """创建或更新设置项"""
        setting = self.db.query(Setting).filter(Setting.key == key).first()
        if setting:
            setting.value = value
            if description:
                setting.description = description
            if category:
                setting.category = category
        else:
            setting = Setting(key=key, value=value, description=description, category=category)
            self.db.add(setting)

        self.db.commit()
        clear_settings_cache()
        self.db.refresh(setting)

        return setting

    def delete(self, key: str) -> bool:
        """删除指定键的设置项"""
        setting = self.db.query(Setting).filter(Setting.key == key).first()
        if setting:
            self.db.delete(setting)
            self.db.commit()
            clear_settings_cache()
            return True
        return False

    def get_all(self) -> list[Setting]:
        """获取所有设置项"""
        return self.db.query(Setting).all()

def get_settings_service(db: Session):
    """依赖注入函数"""
    return SettingsService(db)
