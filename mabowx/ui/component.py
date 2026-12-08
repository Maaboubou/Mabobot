"""微信弹窗组件的兼容导入入口。"""

import time as time

from mabowx.core import uia as uia, win32 as win32
from mabowx.core.clipboard import clipboard_transaction as clipboard_transaction
from mabowx.core.clipboard import get_text as get_text, set_text as set_text
from mabowx.core.locks import (
    check_emergency_stop as check_emergency_stop,
    deadline_after as deadline_after,
    poll_wait as poll_wait,
    ui_transaction as ui_transaction,
    uilock as uilock,
)
from mabowx.core.win32 import (
    enum_windows_by_pid as enum_windows_by_pid,
    force_foreground as force_foreground,
    get_cursor_position as get_cursor_position,
    get_foreground_window as get_foreground_window,
    get_process_name as get_process_name,
    get_root_window_at_point as get_root_window_at_point,
    get_window_dpi_scale as get_window_dpi_scale,
    get_window_info as get_window_info,
    get_window_owner as get_window_owner,
    is_window as is_window,
    is_window_visible as is_window_visible,
    post_close_message as post_close_message,
    post_left_click as post_left_click,
    window_pid as window_pid,
)
from mabowx.logger import wxlog as wxlog
from mabowx.param import WxParam as WxParam, WxResponse as WxResponse

from .base import BaseUISubWnd as BaseUISubWnd, BaseUIWnd as BaseUIWnd
from .components import (
    CMenuWnd as CMenuWnd,
    Menu as Menu,
    ProfileWnd as ProfileWnd,
    SelectContactWnd as SelectContactWnd,
    UpdateWindow as UpdateWindow,
    WeChatBrowser as WeChatBrowser,
    WeChatDialog as WeChatDialog,
    close_overlay as close_overlay,
    extract_profile_info as extract_profile_info,
    managed_menu as managed_menu,
    managed_overlay as managed_overlay,
    wait_popup_closed as wait_popup_closed,
)
from .components import __all__ as __all__
