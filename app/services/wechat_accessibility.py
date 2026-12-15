"""微信无障碍恢复。仅 Bot 持有状态，Web 只写设置和短期请求。"""
import ctypes
import json
import logging
import os
import platform
import subprocess
import threading
import time
import uuid
from datetime import date
from pathlib import Path

import psutil

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data" / "wechat_accessibility"
DEFAULTS = dict(enabled=True, refresh=True, reader_flag=False, nvda=True,
                notify=True, delay=30, timeout=120, cooldown=30, daily=3)
LIMITS = dict(delay=(15, 600), timeout=(45, 120), cooldown=(10, 1440), daily=(1, 10))


def validate(values):
    if not isinstance(values, dict) or set(values) != set(DEFAULTS):
        raise ValueError("设置项不完整，请刷新后重试")
    for key, value in values.items():
        if type(value) is not type(DEFAULTS[key]):
            raise ValueError("设置类型错误")
        if key in LIMITS:
            lo, hi = LIMITS[key]
            if not lo <= value <= hi:
                raise ValueError(f"{key} 须在 {lo} 至 {hi} 之间")
    return values


def read(name, default):
    try:
        return json.loads((DATA / name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def save(name, value):
    DATA.mkdir(parents=True, exist_ok=True)
    file = DATA / name
    tmp = file.with_suffix("." + uuid.uuid4().hex)
    try:
        tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        tmp.replace(file)
    finally:
        tmp.unlink(missing_ok=True)


def settings():
    return validate(read("settings.json", DEFAULTS.copy()))


def reader_flag():
    if os.name == "nt":
        value = ctypes.c_int()
        if ctypes.windll.user32.SystemParametersInfoW(0x46, 0, ctypes.byref(value), 0):
            return bool(value.value)
    return None


def nvda_running():
    return any((p.info["name"] or "").lower() == "nvda.exe"
               for p in psutil.process_iter(["name"]))


def nvda_path():
    for path in (Path.home() / "NVDA" / "nvda.exe",
                 Path(os.getenv("ProgramFiles", r"C:\Program Files")) / "NVDA" / "nvda.exe",
                 Path(os.getenv("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "NVDA" / "nvda.exe",
                 *sorted((ROOT / "tmp").glob("nvda-portable-*/nvda.exe"), reverse=True)):
        if path.is_file():
            return path
    return None


def signed_copy(path):
    # Only an installed NV Access release. The console never accepts a path or command.
    check = ("$s=Get-AuthenticodeSignature -LiteralPath $env:MABO_READER;"
             "if($s.Status -ne 'Valid' -or $s.SignerCertificate.Subject "
             "-notmatch '^CN=NV Access (Limited|Inc)(,|$)'){exit 1}")
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", check],
                          env={**os.environ, "MABO_READER": str(path)}, timeout=12,
                          creationflags=subprocess.CREATE_NO_WINDOW).returncode == 0


def broken(status):
    return (status.get("state") == "poll_error" and not status.get("inactive_reason")
            and (status.get("last_poll_age_sec") or 0) < 10
            and not status.get("callback_queue_size") and not status.get("unread_catchup_active")
            and not status.get("anchor_missing") and not status.get("unresolved_parse_failures")
            and (status.get("poll_uia_error") == "Message list control unavailable"
                 or status.get("last_poll_error") == "Window control unavailable"))


def readable(status):
    return (status.get("state") == "healthy" and (status.get("baseline") or {}).get("count", 0) > 0
            and (status.get("last_poll_age_sec") or 0) < 10 and bool(status.get("last_poll_at")))


class AccessGuard:
    def __init__(self):
        self.lock = threading.RLock()
        self.browser = threading.Lock()
        self.owner = None
        self.view = {}
        self.since = {}
        self.targets = set()
        self.phase = "idle"
        self.last_command = None
        self.last_event = {}
        self.stable = None
        self.client = None
        self.cfg = DEFAULTS.copy()
        self.history = []

    def record(self, message, alert=False):
        log.log(logging.WARNING if alert else logging.INFO, "微信无障碍 %s", message)
        with self.lock:
            self.history = [{"at": time.time(), "text": message}, *self.history[:29]]
            try:
                save("history.json", self.history)
            except OSError:
                log.exception("无法保存恢复记录")
        if alert and self.cfg["notify"]:
            threading.Thread(target=self._notify, args=(message,), daemon=True).start()

    def _notify(self, message):
        try:
            from app.services.email_service import get_email_service
            mail = get_email_service()
            if mail.event_enabled("wechat_offline") and mail.send_email(
                f"{platform.node()} · {message}\n请在系统信息中查看微信无障碍记录。",
                "微信无障碍检查异常", event="wechat_offline"
            ):
                self.record("已发送异常邮件")
            else:
                self.record("邮件未发送，请检查微信掉线邮件配置")
        except Exception:
            log.exception("无障碍告警邮件失败")
            self.record("邮件发送异常")

    def snapshot(self):
        with self.lock:
            return dict(self.view, history=list(self.history), command=self.last_command)

    def report(self, event):
        if not self.cfg["enabled"]:
            return
        now = time.monotonic()
        if now - self.last_event.get(event, -10000) < 300:
            return
        self.last_event[event] = now
        self.record(event)

    def menu_miss(self):
        # Called outside the desktop transaction. Never close an external reader.
        active = nvda_running()
        self.report("菜单连续三次未弹出，检测到 NVDA，请检查空格键拦截" if active
                    else "菜单连续三次未弹出，请检查内置浏览器和按钮焦点")
        return active and self.cfg["enabled"]

    def stop_reader(self):
        with self.lock:
            proc = self.owner
            if proc is None:
                return
            if proc.poll() is None:
                # The process handle belongs to this launch only. No global NVDA quit.
                proc.terminate()
                proc.wait(timeout=4)
            self.job.Close()
            self.owner = None
            self.browser.release()
            self.record("已退出本次临时 NVDA")

    def start_reader(self):
        path = nvda_path()
        if not path or not signed_copy(path):
            return "未找到签名有效的 NVDA"
        if not self.browser.acquire(blocking=False):
            return "有链接任务运行，本次跳过临时读屏"
        try:
            if nvda_running():
                return "已有 NVDA 运行，请人工检查"
            # A Windows job prevents an orphan if the launcher terminates Bot.
            import win32job
            job = win32job.CreateJobObject(None, None)
            cls = win32job.JobObjectExtendedLimitInformation
            info = win32job.QueryInformationJobObject(job, cls)
            info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(job, cls, info)
            with self.lock:
                proc = subprocess.Popen([str(path), "--minimal", "--disable-addons"],
                                        cwd=str(path.parent), creationflags=subprocess.CREATE_NO_WINDOW)
                try:
                    win32job.AssignProcessToJobObject(job, int(proc._handle))
                except Exception:
                    if proc.poll() is None:
                        proc.terminate()
                    raise
                self.owner = proc
                self.job = job
                timer = threading.Timer(self.cfg["timeout"], self.expire, args=(proc,))
                timer.daemon = True
                timer.start()
            return None
        finally:
            if self.owner is None:
                self.browser.release()

    def expire(self, proc):
        with self.lock:
            if self.owner is proc:
                self.stop_reader()

    def finish(self, message, failed=False):
        self.stop_reader()
        self.record(message, failed)
        self.phase = "idle"
        self.targets.clear()
        self.since.clear()
        self.stable = None

    def begin(self, names, manager, now):
        runs = read("runs.json", [])
        today = [stamp for stamp in runs if date.fromtimestamp(stamp) == date.today()]
        if (len(today) >= self.cfg["daily"] or
                (runs and time.time() - runs[-1] < self.cfg["cooldown"] * 60)):
            self.report("冷却中或已达当日上限，不重复执行修复")
            return
        if not self.cfg["refresh"] and not self.cfg["reader_flag"] and not self.cfg["nvda"]:
            self.report("仅检测模式，消息控件异常")
            return
        save("runs.json", today + [time.time()])
        self.targets = set(names)
        self.phase, self.until = "refresh", now + 15
        if self.cfg["refresh"]:
            manager.request_access_refresh(names)
            self.record(f"已要求 {len(names)} 个监听线程重新查找控件，保留消息位置")
        else:
            self.record("开始复核控件异常")

    def tick(self, client, manual=False):
        now = time.monotonic()
        self.cfg = settings()
        if client is not self.client or not self.cfg["enabled"]:
            if self.targets:
                self.finish("连接或监控状态变化，结束本次修复")
            self.since.clear()
            self.client = client
        manager = client.listener_manager if client else None
        rows = manager.delivery_status() if manager else {}
        failed = {k for k, v in rows.items() if broken(v)}
        good = {k for k, v in rows.items() if readable(v)}
        self.since = {k: self.since.get(k, now) for k in failed}
        due = {k for k in failed if manual or now - self.since[k] >= self.cfg["delay"]}
        if not self.cfg["enabled"]:
            label = "监控已关闭"
        elif not client:
            label = "等待微信连接或恢复消息处理"
        elif not rows:
            label = "暂无监听窗口"
        elif len(good) == len(rows):
            label = "消息列表可读取"
        elif failed:
            label = f"{len(failed)} 个窗口读取控件异常"
        else:
            label = "部分窗口待确认，请查看监听状态"
        if self.cfg["enabled"] and client:
            if self.targets:
                self.advance(now, rows, good, failed)
            elif due:
                self.begin(due, manager, now)
            elif manual:
                self.record("未检测到可修复的消息列表异常，未改动系统")
        self.view = dict(label=label, total=len(rows), healthy=len(good), phase=self.phase,
                         reader=reader_flag(), nvda=nvda_running(), installed=bool(nvda_path()),
                         owned=self.owner is not None, at=time.time())

    def advance(self, now, rows, good, failed):
        if not self.targets.issubset(rows):
            self.finish("监听窗口已变更，终止本次修复")
            return
        if self.targets.issubset(good):
            self.stable = self.stable or now
            if self.phase == "reader":
                self.stop_reader()
                self.phase, self.until = "verify", now + 50
                self.stable = None
            elif now - self.stable >= 30:
                self.finish(f"已恢复 {len(self.targets)} 个窗口，持续复核 30 秒通过")
            return
        self.stable = None
        if self.phase == "reader":
            if not self.cfg["nvda"] or self.owner is None or self.owner.poll() is not None:
                self.finish("NVDA 已结束，消息读取仍未恢复", True)
            return
        if now < self.until:
            return
        if self.phase == "verify" or len(self.targets & failed) < 2:
            self.finish("窗口复核未通过，请检查微信界面及登录状态", True)
            return
        if self.phase == "refresh" and self.cfg["reader_flag"] and reader_flag() is False:
            ok = ctypes.windll.user32.SystemParametersInfoW(0x47, 1, None, 2)
            self.phase, self.until = "flag", now + 15
            self.record("已请求开启当前会话读屏标记" if ok else "读屏标记设置失败")
            return
        if not self.cfg["nvda"]:
            self.finish("多个窗口读取失败，未启用临时 NVDA", True)
            return
        reason = self.start_reader()
        if reason:
            self.finish(reason, True)
            return
        self.phase = "reader"
        self.record("多个窗口仍异常，临时启动 NVDA")

    def run(self, current, stop):
        try:
            try:
                self.history = read("history.json", [])
            except (OSError, ValueError):
                log.exception("Could not read accessibility history")
            while not stop.is_set():
                try:
                    request = read("request.json", {})
                    fresh = (request.get("id") != self.last_command and
                             0 <= time.time() - request.get("at", 0) < 15)
                    self.tick(current(), fresh and request.get("action") == "repair")
                    if fresh:
                        self.last_command = request["id"]
                except Exception:
                    log.exception("无障碍监控检查异常")
                    if self.targets:
                        self.finish("修复中断，请检查日志", True)
                stop.wait(5)
        finally:
            self.stop_reader()


guard = AccessGuard()
