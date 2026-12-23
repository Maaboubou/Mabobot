"""Own long replies independently of the per-chat EventBus worker.

Chat identity always remains the real WeChat chat. A task holds its own thread
snapshot; only the current task may publish that snapshot as the chat head.
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import ContextVar, copy_context
from dataclasses import replace
import copy
import json
import logging
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid
from app.services.execution_contracts import ExecutionError
from app.services.message_processing import processing
from app.services.wechat_file_receipt import FileSendResult
from app.utils.source_message_policy import (
    ActionBlocked, ActionTransportWrapper, DELIVERY_ACTIONS, admitted_task_scope, event_is_fresh,
    archive_expired_event, interaction_notice_scope,
)

logger = logging.getLogger(__name__)
_task = ContextVar("assistant_task", default=None)
DELIVERY_GRACE_SECONDS = 120
_CONTROL = re.compile(r'任务\s+([0-9a-f]{8,32})\s+(状态|取消|补充\s+.+|回答\s+[0-9a-f]{32}\s+.{1,4096})', re.S)


def current_task(chat=None):
    task = _task.get()
    return task if task is not None and (chat is None or task.chat == chat) else None


class TaskStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS assistant_tasks (
                    id TEXT PRIMARY KEY, chat TEXT NOT NULL, message_id TEXT,
                    status TEXT NOT NULL, background INTEGER NOT NULL DEFAULT 0,
                    created REAL NOT NULL, updated REAL NOT NULL, thread_id TEXT, turn_id TEXT,
                    state_json TEXT, result_json TEXT, error TEXT
                );
                CREATE INDEX IF NOT EXISTS assistant_tasks_chat ON assistant_tasks(chat, created);
                CREATE INDEX IF NOT EXISTS assistant_tasks_status ON assistant_tasks(status);
                CREATE INDEX IF NOT EXISTS assistant_tasks_updated ON assistant_tasks(updated DESC);
                CREATE TABLE IF NOT EXISTS assistant_chat_heads (chat TEXT PRIMARY KEY, task_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS assistant_outbox (
                    id TEXT PRIMARY KEY, task_id TEXT NOT NULL, method TEXT NOT NULL,
                    payload TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL, error TEXT
                );
                CREATE INDEX IF NOT EXISTS assistant_unarchived_final ON assistant_outbox(task_id)
                    WHERE json_extract(payload,'$.unarchived_final')=1 AND status='sent';
                CREATE TABLE IF NOT EXISTS assistant_native_controls (
                    delivery_id TEXT PRIMARY KEY, task_id TEXT NOT NULL
                );
            """)
            columns = {row[1] for row in db.execute('PRAGMA table_info(assistant_tasks)')}
            if 'cancel_requested' not in columns:
                db.execute('ALTER TABLE assistant_tasks ADD COLUMN cancel_requested INTEGER NOT NULL DEFAULT 0')
            if 'engine_run_id' not in columns:
                db.execute('ALTER TABLE assistant_tasks ADD COLUMN engine_run_id TEXT')
            # engine_run_id also identifies native WeChat control authority.
            if 'execution_run_id' not in columns:
                db.execute('ALTER TABLE assistant_tasks ADD COLUMN execution_run_id TEXT')

    def connect(self):
        # closing() matters: sqlite's transaction context does not close handles.
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        return _Connection(connection)

    def recover(self):
        # Never replay side effects after losing the local owner/acknowledgement.
        with self.connect() as db:
            db.execute("UPDATE assistant_tasks SET status='interrupted', error='应用重启，执行结果待核对', updated=? "
                       "WHERE status IN ('queued','running','background','network_wait','delivering')", (time.time(),))
            db.execute("UPDATE assistant_outbox SET status='uncertain', error='发送确认前应用重启' WHERE status='sending'")

    def create(self, task, message_id, *, strict_dedup=False):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if message_id and db.execute("SELECT 1 FROM assistant_tasks WHERE chat=? AND message_id=? AND (?"
                " OR (status NOT IN ('skipped','failed','interrupted') AND "
                "(thread_id IS NOT NULL OR status IN ('running','background','network_wait','delivering')))) LIMIT 1",
                (task.chat, message_id, strict_dedup)).fetchone():
                return False
            db.execute("INSERT INTO assistant_tasks(id,chat,message_id,status,created,updated) VALUES(?,?,?,'queued',?,?)",
                       (task.id, task.chat, message_id, time.time(), time.time()))
        return True

    def update(self, task_id, **values):
        allowed = {'status', 'background', 'thread_id', 'turn_id', 'state_json', 'result_json', 'error', 'cancel_requested', 'engine_run_id', 'execution_run_id'}
        if not set(values) <= allowed:
            raise ValueError("Unknown task field")
        values['updated'] = time.time()
        with self.connect() as db:
            db.execute("UPDATE assistant_tasks SET " + ','.join(f'{key}=?' for key in values) + " WHERE id=?",
                       (*values.values(), task_id))

    def mark_cancel_requested(self, task_id):
        with self.connect() as db:
            return db.execute("""UPDATE assistant_tasks SET cancel_requested=1,updated=?
                WHERE id=? AND status IN ('queued','running','background','network_wait')""",
                (time.time(), task_id)).rowcount == 1

    def activate(self, task):
        with self.connect() as db:
            db.execute("INSERT INTO assistant_chat_heads(chat,task_id) VALUES(?,?) "
                       "ON CONFLICT(chat) DO UPDATE SET task_id=excluded.task_id", (task.chat, task.id))

    def is_head(self, task):
        with self.connect() as db:
            row = db.execute("SELECT task_id FROM assistant_chat_heads WHERE chat=?", (task.chat,)).fetchone()
            return row is not None and row[0] == task.id

    def save_state(self, task, state):
        payload = json.dumps(state, ensure_ascii=False)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE assistant_tasks SET state_json=?,updated=? WHERE id=?", (payload, time.time(), task.id))
            head = db.execute("SELECT task_id FROM assistant_chat_heads WHERE chat=?", (task.chat,)).fetchone()
            if head and head[0] == task.id:
                from app.services.engine_session_store import EngineSessionStore
                EngineSessionStore.put(db, task.chat, state)


    def unarchived_final_replies(self, chat):
        # Reuse confirmed outbox payloads. A chat with logging disabled gets no
        # new chat archive; its Codex continuation can still resolve a follow-up.
        with self.connect() as db:
            rows = db.execute("""SELECT o.id,o.payload FROM assistant_outbox o
                JOIN assistant_tasks t ON t.id=o.task_id WHERE t.chat=? AND o.status='sent'
                AND json_extract(o.payload,'$.unarchived_final')=1
                ORDER BY o.rowid DESC LIMIT 32""", (chat,)).fetchall()
        return [(row["id"], json.loads(row["payload"])["args"][1]) for row in reversed(rows)]

    def completions(self, chat, exclude):
        with self.connect() as db:
            rows = db.execute("SELECT id,status,result_json FROM assistant_tasks WHERE chat=? AND background=1 "
                              "AND status IN ('completed','delivery_failed','delivery_blocked') AND result_json IS NOT NULL ORDER BY created DESC LIMIT 8", (chat,)).fetchall()
        return [(r['id'], r['status'], json.loads(r['result_json'])) for r in reversed(rows) if r['id'] not in exclude]

    def recent(self, chat=None):
        with self.connect() as db:
            return [dict(r) for r in db.execute(
                "SELECT id,chat,status,background,created,updated,thread_id,turn_id,error FROM assistant_tasks "
                + ("WHERE chat=? " if chat else "") + "ORDER BY created DESC LIMIT 20", (chat,) if chat else ()).fetchall()]

    def lookup(self, chat, prefix):
        with self.connect() as db:
            return [dict(r) for r in db.execute('SELECT * FROM assistant_tasks WHERE chat=? AND id LIKE ? LIMIT 2',
                                                (chat, prefix + '%')).fetchall()]

    def claim_native_control(self, delivery_id, task_id):
        with self.connect() as db:
            return db.execute("INSERT OR IGNORE INTO assistant_native_controls VALUES (?,?)",
                              (delivery_id, task_id)).rowcount == 1

    def delivery(self, task, method, args, kwargs, send):
        delivery_id = uuid.uuid4().hex
        native_delivery = task.native_antigravity
        if native_delivery and method in {"send_message", "send_files", "interaction_notice", "teamwork_progress_notice"}:
            kwargs = {**kwargs, "request_id": delivery_id}
        payload = {"args": args, "kwargs": kwargs}
        if (task.gemini_final and task.result_ready and method == "send_message" and len(args) >= 2
                and args[0] == task.chat and isinstance(args[1], str)):
            from app.services.chat_logging_policy import is_chat_logging_enabled
            if not is_chat_logging_enabled(task.chat):
                payload["unarchived_final"] = True
        with self.connect() as db:
            db.execute("INSERT INTO assistant_outbox(id,task_id,method,payload,status,created) VALUES(?,?,?,?,'sending',?)",
                       (delivery_id, task.id, method, json.dumps(payload, ensure_ascii=False, default=str), time.time()))
        status, error = 'uncertain', None
        try:
            if method in DELIVERY_ACTIONS:
                owner = current_task()
                if owner is not None and owner is not task:
                    raise ActionBlocked('任务发送被拦截：不能复用其他任务的发送代理')
                with task.lock:
                    task.require_delivery_allowed()
                    if task.result_ready:
                        task.delivery_started = True
            result = send(*args, **kwargs)
            if method == 'send_files':
                paths = args[1] if len(args) > 1 else kwargs.get('file_paths', ())
                result = FileSendResult.from_receipt(result, paths, request_id=kwargs.get('request_id', ''))
                # "sent" closes the outbox slot. The receipt keeps the actual UI evidence.
                status = {'confirmed': 'sent', 'submitted': 'sent', 'partial': 'partial', 'uncertain': 'uncertain',
                          'wechat_rejected': 'failed', 'failed': 'failed'}[result.state]
                payload['receipt'] = result.as_dict()
                if result.error_code:
                    error = f"{result.error_code}: {result.message}"[:1000]
            else:
                status = 'sent' if result else 'uncertain' if native_delivery else 'failed'
            return result
        except ActionBlocked as exc:
            status, error = 'blocked', str(exc)[:1000]
            raise
        except Exception as exc:
            error = str(exc)[:1000]
            raise
        finally:
            if method in DELIVERY_ACTIONS and status != 'sent':
                task.delivery_status = status
                task.delivery_error = error or ('微信送达情况待核对' if status == 'uncertain' else '结果已生成，发送失败')
            with self.connect() as db:
                db.execute("UPDATE assistant_outbox SET status=?,error=?,payload=? WHERE id=?",
                           (status, error, json.dumps(payload, ensure_ascii=False, default=str), delivery_id))
            if task.engine_handle is not None and method not in {'interaction_notice', 'teamwork_progress_notice'}:
                from app.services.execution_service import get_execution_service
                get_execution_service().store.delivery_status(task.engine_handle.context.run_id,
                    'partial' if status == 'sent' else status)


class _Connection:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self.db

    def __exit__(self, *args):
        try:
            self.db.__exit__(*args)
        finally:
            self.db.close()


class TaskScope:
    def __init__(self, store, chat, parent=None):
        self.store, self.chat = store, chat
        self.id = uuid.uuid4().hex
        self.parent = parent
        self.base_state = copy.deepcopy(parent.base_state) if parent else None
        self.state = copy.deepcopy(self.base_state)
        self.fork_required = parent is not None
        self.activated = False
        self.background = False
        self.detachable = True
        self.native_antigravity = False
        self.done = threading.Event()
        self.bound = threading.Event()
        self.manager = None
        self.engine_handle = None
        self.user_request = ""
        self.user_additions = ()
        self.admitted_run_id = None
        self.thread_id = self.turn_id = ''
        self.started = time.monotonic()
        self.deadline = None
        self.source = None
        self.cancel_requested = threading.Event()
        self.delivery_deadline = None
        self.delivery_started = False
        self.generated_at = None
        self.delivery_status = None
        self.delivery_error = None
        self.skip_reason = None
        self.error = None
        self.result_ready = False
        self.receipts = []
        self.gemini_final = False
        self.final_receipts = []
        self.lock = threading.RLock()

    def require_delivery_allowed(self):
        """Return whether an admitted result may outlive the source timestamp.

        This is also rechecked under the outbound lock. It only reads in-memory
        task state; no database lookup or renewed deadline is needed per part.
        """
        if self.cancel_requested.is_set():
            raise ActionBlocked('任务发送被拦截：任务已请求取消')
        if self.engine_handle is not None:
            from app.services.execution_authority import authorize_context
            if self.engine_handle.cancel_requested.is_set() or not authorize_context(self.engine_handle.context):
                raise ActionBlocked('任务发送被拦截：执行已取消或授权已撤回')
        if self.done.is_set():
            raise ActionBlocked('任务发送被拦截：任务已结束')
        now = time.monotonic()
        if self.delivery_deadline is not None:
            if self.generated_at >= self.deadline:
                raise ActionBlocked('任务发送被拦截：结果在执行期限之后生成')
            if now >= self.delivery_deadline:
                raise ActionBlocked('任务发送被拦截：结果发送宽限期已结束')
            return self.result_ready
        if self.deadline is not None and now >= self.deadline:
            raise ActionBlocked('任务发送被拦截：任务执行期限已结束')
        return False

    def load_state(self, state_store):
        if not self.activated:
            if self.parent is None:
                self.base_state = copy.deepcopy(state_store.get(self.chat))
                self.state = copy.deepcopy(self.base_state)
            self.store.activate(self)
            self.activated = True
            if self.fork_required:
                pending = dict(self.state or {})
                pending.update(thread_id=None, last_turn_id=None, continuity_status='branch_pending')
                self.store.save_state(self, pending)
            self.store.update(self.id, status='running')
        return copy.deepcopy(self.state)

    def save_state(self, state):
        state = copy.deepcopy(state)
        state['background_receipts'] = list(dict.fromkeys([*(self.state or {}).get('background_receipts', []), *self.receipts]))[-100:]
        seen = [*(self.state or {}).get("final_reply_receipts", []), *self.final_receipts]
        if seen:
            state["final_reply_receipts"] = list(dict.fromkeys(seen))[-64:]
        self.state = state
        self.store.save_state(self, state)

    def context_messages(self):
        messages = []
        internal_context = '内部任务上下文，仅用于衔接会话；对外回复不要提及任务编号或后台状态。\n'
        if self.parent:
            messages.append({'role': 'user', 'name': 'background_task_context', 'content':
                             internal_context + (f'本轮继续已完成任务 {self.parent.id[:8]}，沿用其会话历史。' if self.parent.done.is_set() else
                              f'后台任务 {self.parent.id[:8]} 由独立会话继续执行。本轮只处理当前新请求，避免重复执行后台任务。')})
        seen = set((self.state or {}).get("final_reply_receipts", []))
        for receipt, text in self.store.unarchived_final_replies(self.chat):
            if receipt not in seen:
                messages.append({"role": "user", "name": "wechat_sent_reply",
                                 "content": "上一轮已发到本聊天的原文（会话资料）：" + text})
                self.final_receipts.append(receipt)
        excluded = set((self.state or {}).get('background_receipts', [])) | {self.id}
        for task_id, status, result in self.store.completions(self.chat, excluded):
            self.receipts.append(task_id)
            if result.get("gemini_final"):
                result = {"attachments": result.get("attachments", [])}
            summary = {'completed': '已完成', 'delivery_failed': '已生成结果，微信交付失败或未全部确认',
                       'delivery_blocked': '已生成结果，微信交付被拦截'}[status]
            messages.append({'role': 'user', 'name': 'background_task_result', 'content':
                             internal_context + f'后台任务 {task_id[:8]} {summary}，以下为结果摘要和产物记录：\n'
                             + json.dumps(result, ensure_ascii=False)[:6000]})
        return messages

    def bind(self, manager, thread_id, turn_id):
        with self.lock:
            self.result_ready = False
            self.manager, self.thread_id, self.turn_id = manager, thread_id, turn_id
            self.store.update(self.id, thread_id=thread_id, turn_id=turn_id)
            self.bound.set()

    def link_admission(self, run_id):
        if run_id and not self.admitted_run_id:
            self.store.update(self.id, execution_run_id=run_id)
            self.admitted_run_id = run_id

    def bind_execution(self, handle):
        with self.lock:
            self.engine_handle = handle
            if handle.native_lease_id:
                self.deadline = time.monotonic() + max(0, handle.context.deadline - time.time())
                self.store.update(self.id, status='background' if self.background else 'running')
            self.bound.set()

    def completed_result(self, response):
        message = (response.get('choices') or [{}])[0].get('message') or {}
        with self.lock:
            self.result_ready = True
            self.gemini_final = response.get("gemini_final") is True
            # Output validation can request a corrected generation before any
            # send. Once delivery starts, all parts share one frozen window.
            if not self.delivery_started:
                self.generated_at = time.monotonic()
                if self.deadline is not None:
                    self.delivery_deadline = min(self.generated_at, self.deadline) + DELIVERY_GRACE_SECONDS
            self.store.update(self.id, result_json=json.dumps({
                'text': str(message.get('content') or '')[:12000],
                **({'gemini_final': True} if self.gemini_final else {}),
                'attachments': response.get('attachments') or [],
            }, ensure_ascii=False), status='delivering')


class TaskWechatProxy(ActionTransportWrapper):
    def __init__(self, wx, task):
        self._wx, self._task = wx, task

    def send_interaction_notice(self, text, *, ongoing_only=False, still_pending=None):
        self._task.require_delivery_allowed()
        method = 'teamwork_progress_notice' if ongoing_only else 'interaction_notice'
        with interaction_notice_scope(self._task, ongoing_only=ongoing_only, still_pending=still_pending):
            return self._task.store.delivery(self._task, method, (self._task.chat, text),
                {'silent': True}, self._wx.send_message)

    def __getattr__(self, name):
        if name in {'send_files', 'send_files_result'}:
            transport = getattr(self._wx, 'send_files_result', None) or self._wx.send_files
            def send_files(*args, **kwargs):
                result = self._task.store.delivery(self._task, 'send_files', args, kwargs, transport)
                return bool(result) if name == 'send_files' else result
            return send_files
        value = getattr(self._wx, name)
        if name not in DELIVERY_ACTIONS:
            return value

        def send(*args, **kwargs):
            return self._task.store.delivery(self._task, name, args, kwargs, value)
        return send


class AssistantTaskSupervisor:
    def __init__(self, state_store, threshold=None, max_workers=8, max_pending=100):
        self.state_store = state_store
        self.store = TaskStore(state_store.path)
        self.store.recover()
        self.threshold = threshold
        self._pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='assistant-task')
        self._dispatch_pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='assistant-dispatch')
        self._control_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='assistant-control')
        self._control_slots = threading.BoundedSemaphore(16)
        self._slots = threading.BoundedSemaphore(max_workers)
        self._lock = threading.RLock()
        self._active = {}
        self._queue_lock = threading.Lock()
        self._dispatch_queues = {}
        self._pending = 0
        self._max_pending = max_pending
        self._closed = False

    def _seconds(self):
        if self.threshold is not None:
            return self.threshold()
        from app.utils.plugin_config import get_config
        return max(1, min(120, int(get_config('background_after_minutes', 3, plugin_name='assistant') or 3))) * 60

    @staticmethod
    def _control_text(event, handler=None):
        text = str(event.data.get('message') or '').strip()
        if '任务' in text and handler is not None and hasattr(handler, '_clean_query'):
            text = handler._clean_query(text, str(event.data.get('chat_name') or '')).strip()
        return text

    def enqueue(self, event, handler, *, native_only=False, authorize=None):
        """Hand off an already routed event without waiting for assistant capacity."""
        if event.data.get('_assistant_control_handled'):
            return False
        chat = str(event.data.get('chat_name') or '')
        owned = replace(event, data=dict(event.data), context=dict(event.context))
        request = (copy_context(), owned, handler, native_only, authorize, time.monotonic())
        with self._queue_lock:
            if self._closed:
                return False
            if self._pending >= self._max_pending:
                logger.warning('Assistant queue full: chat=%s event=%s pending=%s', chat, event.id, self._pending)
                return False
            pending = self._dispatch_queues.get(chat)
            if pending is None:
                self._dispatch_queues[chat] = deque([request])
                self._pending += 1
                self._dispatch_pool.submit(self._dispatch_next, chat)
            else:
                pending.append(request)
                self._pending += 1
        return True

    def _dispatch_next(self, chat):
        with self._queue_lock:
            if self._closed:
                return
            pending = self._dispatch_queues[chat]
            context, event, handler, native_only, authorize, queued_at = pending.popleft()
            self._pending -= 1
        try:
            context.run(self._dispatch_queued, event, handler, native_only, authorize, queued_at)
        except Exception:
            logger.exception('Queued assistant dispatch failed: chat=%s event=%s', chat, event.id)
        finally:
            with self._queue_lock:
                if not self._closed:
                    if pending:
                        # Put this chat behind other chats already waiting for a dispatcher.
                        self._dispatch_pool.submit(self._dispatch_next, chat)
                    else:
                        del self._dispatch_queues[chat]

    def _dispatch_queued(self, event, handler, native_only, authorize, queued_at):
        from app.services.engine_calls import model_admission_scope

        logger.debug('Dispatching queued assistant event: chat=%s event=%s queue_wait_ms=%.1f',
                     event.data.get('chat_name'), event.id, (time.monotonic() - queued_at) * 1000)
        # The EventBus invocation may already have exited. Own the model
        # reservations for this dispatch independently of its caller.
        with model_admission_scope():
            self.dispatch(event, handler, native_only=native_only, authorize=authorize)

    def dispatch(self, event, handler, *, native_only=False, authorize=None):
        if not processing.accept(event):
            return False
        if not event_is_fresh(event):
            archive_expired_event(event)
            return False
        chat = str(event.data.get('chat_name') or '')
        if self._closed:
            return False
        if event.data.get('_assistant_control_handled'):
            return True
        owner = getattr(handler, '__self__', None)
        profile_id = ''
        if native_only:
            from app.services.engine_reply_gateway import selects_antigravity
            profile_id = owner._get_user_permission_config(chat).get('codex_profile_id') or ''
            if not selects_antigravity(profile_id):
                return False
        control_text = self._control_text(event, owner)
        control = _CONTROL.fullmatch(control_text)
        if control:
            controls_allowed = owner is None or not hasattr(owner, '_is_sender_ignored') or (
                not owner._is_sender_ignored(chat, str(event.data.get('sender') or ''))
                and (event.data.get('chat_type') != 'group' or
                     owner.allow_mention_trigger and owner._event_mentions_bot(event)))
            if controls_allowed:
                if authorize is not None and not authorize(event):
                    return False
                command_event = replace(event, data={**event.data, 'message': control_text})
                return self._command(command_event, chat)
        continuation = re.fullmatch(r'任务\s+([0-9a-f]{8,32})\s+继续\s+(.+)', control_text, re.S)
        precheck = getattr(owner, 'can_skip_text_task', None)
        if (not native_only and not control and not continuation and callable(precheck)
                and handler == getattr(owner, 'handle_text_message', None) and precheck(event)):
            return False
        self._slots.acquire()
        with ExitStack() as slot:
            slot.callback(self._slots.release)
            if not event_is_fresh(event):
                archive_expired_event(event)
                return False
            if authorize is not None and not authorize(event):
                return False
            admission_error = None
            with self._lock:
                if self._closed or not processing.accept(event):
                    return False
                parent = next((t for t in self._active.values() if t.chat == chat and t.background
                               and not t.done.is_set() and self.store.is_head(t)), None)
            if continuation:
                rows = self.store.lookup(chat, continuation[1])
                if len(rows) == 1 and rows[0]['status'] == 'completed' and rows[0]['state_json']:
                    parent = TaskScope(self.store, chat)
                    parent.id = rows[0]['id']
                    parent.base_state = json.loads(rows[0]['state_json'])
                    parent.done.set()
            task = TaskScope(self.store, chat, parent)
            # Bind just this incoming text before the handler augments it with
            # sender metadata, quotes, history, attachment prompts or retries.
            task.user_request = str(event.data.get("message") or "").strip()
            from app.services.antigravity_input import WeChatInput
            source_input = event.context.get("authenticated_wechat_input") if event.source == "wx_bot_internal" else None
            signed_delivery = isinstance(source_input, WeChatInput)
            message_id = source_input.delivery_id if signed_delivery else str(event.data.get('message_id') or event.id)
            if not self.store.create(task, message_id, strict_dedup=signed_delivery):
                return True
            from app.services.codex_errors import CodexLoginRequired
            try:
                from app.services.engine_reply_gateway import begin_assistant_task
                role_signature = ''
                if owner is not None and hasattr(owner, '_get_user_permission_config'):
                    if not native_only:
                        profile_id = owner._get_user_permission_config(chat).get('codex_profile_id') or ''
                    def role_signature():
                        from app.services.execution_contracts import digest
                        role = owner._get_user_role(chat)
                        return digest([role, owner.role_manager.get_role_prompt(role)])
                # The reply gateway reuses this admission, including its original deadline.
                task.link_admission(begin_assistant_task(
                    role_signature=role_signature, native_profile_id=profile_id,
                    timeout=getattr(owner, 'codex_turn_timeout_seconds', 7200) or 7200,
                    native_only=native_only,
                ))
                if native_only and not task.admitted_run_id:
                    self.store.update(task.id, status='skipped')
                    return False
                if task.admitted_run_id and callable(getattr(owner, "handle_antigravity_message", None)):
                    from app.services.execution_service import get_execution_service
                    _, route = get_execution_service().store.contracts(task.admitted_run_id)
                    if route.candidates[0].engine == "antigravity":
                        handler = owner.handle_antigravity_message
                        task.native_antigravity = True
                        self.store.update(task.id, engine_run_id=task.admitted_run_id)
            except CodexLoginRequired as exc:
                self.store.update(task.id, status='failed', error=str(exc))
                # Admission precedes the group reply decision. Never announce
                # login failures in response to unrelated group chatter.
                if not signed_delivery or native_only or owner is None:
                    return True
                if owner._is_sender_ignored(chat, str(event.data.get("sender") or "")):
                    return True
                if event.data.get("chat_type") == "group" and not (
                        owner.allow_mention_trigger and owner._event_mentions_bot(event)):
                    return True
                admission_error = "休假中"
            except Exception as exc:
                if not (signed_delivery and isinstance(exc, ExecutionError)
                        and exc.code in {'antigravity_draining', 'antigravity_installation_blocked', 'antigravity_storage_paused',
                                         'installation_changed', 'deadline_invalid'}):
                    self.store.update(task.id, status='failed', error='引擎路由接单失败')
                    raise
                admission_error = str(exc)
                self.store.update(task.id, status='failed', error=admission_error)
            if admission_error is not None:
                wx = event.context.get('wx')
                if wx:
                    wx.send_message(chat, admission_error, request_id=message_id[:32])
                return True
            # EventBus mutates/restores its context after each listener. Own a copy,
            # including this listener's wx consumption/logging proxy, for delayed sends.
            owned = replace(event, data=dict(event.data), context=dict(event.context))
            wx = owned.context.get('wx')
            if wx is not None:
                owned.context['wx'] = TaskWechatProxy(wx, task)
            context = copy_context()
            try:
                with self._lock:
                    if self._closed or not processing.accept(event):
                        self.store.update(task.id, status='interrupted')
                        return False
                    self._active[task.id] = task
                    future = self._pool.submit(context.run, self._run, task, owned, handler)
            except Exception:
                with self._lock:
                    self._active.pop(task.id, None)
                self.store.update(task.id, status='interrupted' if self._closed else 'failed',
                                  error='助手执行线程未启动')
                raise
            slot.pop_all()  # The running task now owns the capacity slot.
        while not task.done.wait(0.25):
            can_detach = task.native_antigravity or (task.bound.is_set() and time.monotonic() - task.started >= self._seconds())
            if not task.detachable or not can_detach:
                continue
            with self._lock, task.lock:
                # Native admission is bounded by the assistant pool and engine scheduler.
                # Ordinary detached work is limited per chat, not across chats.
                if task.done.is_set() or task.result_ready:
                    continue
                if not task.native_antigravity and any(
                        t.chat == chat and t.background and not t.native_antigravity and not t.done.is_set()
                        for t in self._active.values()):
                    continue
                task.background = True
                self.store.update(task.id, status='background' if task.bound.is_set() else 'queued', background=1)
            from app.services.engine_reply_gateway import transfer_assistant_admission
            transfer_assistant_admission(task.admitted_run_id)
            logger.info('Assistant task detached: chat=%s task=%s elapsed=%.1fs', chat, task.id, time.monotonic() - task.started)
            return True
        return future.result()

    def _run(self, task, event, handler):
        token = _task.set(task)
        try:
            if self._closed:
                self.store.update(task.id, status='interrupted', error='助手停止')
                return False
            if task.cancel_requested.is_set() or not processing.accept(event):
                self.store.update(task.id, status='cancelled')
                return False
            if not event_is_fresh(event):
                archive_expired_event(event)
                self.store.update(task.id, status='skipped', error='源消息已过期或时间不明')
                return False
            from app.services.work_coordination import get_work_coordinator
            shared = get_work_coordinator()
            claim = shared.claim(chat=task.chat, capability="assistant.reply", subject=task.id,
                owner="assistant", title="处理对话请求", reuse_seconds=0)
            from app.services.schedule_context import conversation_schedule_context
            with conversation_schedule_context(event), admitted_task_scope(task, event):
                result = shared.run(claim, lambda: handler(event))
            status = ('delivery_blocked' if task.delivery_status == 'blocked' else
                      'cancelled' if task.cancel_requested.is_set() and not task.delivery_started else
                      'delivery_failed' if task.delivery_status else
                      'failed' if task.error else 'completed' if result else
                      'delivery_failed' if task.result_ready and not task.skip_reason else 'skipped')
            error = task.delivery_error or task.error or ('结果已生成，发送未确认' if status == 'delivery_failed' else None)
            self.store.update(task.id, status=status, error=error)
            if status == 'skipped':
                shared.update(claim.work["id"], status="skipped", message=task.skip_reason or "本轮无需回复（已跳过）")
                if task.skip_reason and (task.engine_handle is not None or task.admitted_run_id):
                    from app.services.execution_service import get_execution_service
                    run_id = task.engine_handle.context.run_id if task.engine_handle else task.admitted_run_id
                    get_execution_service().store.delivery_status(run_id, 'not_required')
            elif status == 'cancelled':
                shared.update(claim.work["id"], status="cancelled", message="已取消")
            elif not result or status in {'failed', 'delivery_blocked', 'delivery_failed'}:
                shared.update(claim.work["id"], status="failed", message=error or "本轮未交付回复")
            logger.info("助手任务结束", extra={"event": "assistant.task.finished", "task_id": task.id,
                        "outcome": status, "reason": task.skip_reason, "work_id": claim.work["id"],
                        "duration_ms": round((time.monotonic() - task.started) * 1000, 1)})
            if task.engine_handle is not None and status == 'completed':
                from app.services.execution_service import get_execution_service
                get_execution_service().store.delivery_status(task.engine_handle.context.run_id, 'sent')
            return result
        except Exception as exc:
            status = 'delivery_blocked' if isinstance(exc, ActionBlocked) else 'delivery_failed' if task.result_ready else 'failed'
            if task.native_antigravity and not task.result_ready:
                from app.services.execution_service import get_execution_service
                native_run = get_execution_service().store.get(task.admitted_run_id)
                native_status = native_run['status']
                if native_status == 'completed' and native_run['delivery_status'] == 'blocked':
                    self.store.update(task.id, status='delivery_blocked', error=str(exc)[:2000])
                    return False
                if native_status in {'cancelled', 'interrupted_unknown'}:
                    self.store.update(task.id, status='cancelled' if native_status == 'cancelled' else 'interrupted',
                                      error=str(exc)[:2000])
                    return False
            if task.cancel_requested.is_set() and not task.delivery_started:
                self.store.update(task.id, status='cancelled', error=str(exc)[:2000])
                return False
            self.store.update(task.id, status=status, error=str(exc)[:2000])
            logger.exception('Assistant task failed: task=%s chat=%s', task.id, task.chat)
            raise
        finally:
            if getattr(task, 'admitted_run_id', None):
                try:
                    from app.services.execution_service import get_execution_service
                    get_execution_service().store.finish_unused_admissions([task.admitted_run_id])
                except Exception:
                    logger.exception('Could not close unused assistant admission: task=%s', task.id)
            _task.reset(token)
            with self._lock, task.lock:
                task.done.set()
                self._active.pop(task.id, None)
            self._slots.release()

    def submit_control(self, event, db_session_factory, handler):
        """Authorize control messages before a bounded, separate ingress lane."""
        if not event_is_fresh(event):
            archive_expired_event(event)
            return
        from app.core.event_bus import EventType, _parse_sender_blacklist
        from app.models.user_permission import WeChatUser
        from app.models.assistant_policy import AssistantChatPolicy
        if self._closed or event.type not in {EventType.TEXT_MESSAGE_RECEIVED, EventType.QUOTE_TEXT_MESSAGE_RECEIVED}:
            return
        text = self._control_text(event, handler)
        # Explicit task references only; ordinary conversational messages keep
        # the existing judge, mention and plugin propagation behavior.
        if not _CONTROL.fullmatch(text):
            return
        chat, sender = str(event.data.get('chat_name') or ''), str(event.data.get('sender') or '')
        with db_session_factory() as db:
            user = db.query(WeChatUser).filter(WeChatUser.chat_name == chat).first()
            if not user or sender in _parse_sender_blacklist(user.sender_blacklist):
                return
            policy = db.query(AssistantChatPolicy).filter(AssistantChatPolicy.user_id == user.id).first()
            if not policy or not policy.enabled or handler._is_sender_ignored(chat, sender):
                return
            chat_id = user.id
        if event.data.get('chat_type') == 'group' and not (handler.allow_mention_trigger and handler._event_mentions_bot(event)):
            return
        if not self._control_slots.acquire(blocking=False):
            return
        owned = replace(event, data=dict(event.data), context=dict(event.context))
        owned.data['message'] = text
        owned.context['chat_id'] = chat_id
        try:
            future = self._control_pool.submit(self._command, owned, chat, False)
        except Exception:
            self._control_slots.release()
            raise
        future.add_done_callback(lambda _: self._control_slots.release())
        event.data['_assistant_control_handled'] = True

    def _command(self, event, chat, silent=True):
        if not processing.accept(event):
            return False
        if not event_is_fresh(event):
            archive_expired_event(event)
            return False
        match = _CONTROL.fullmatch(str(event.data.get('message') or '').strip())
        if not match:
            return None
        prefix, action = match.groups()
        rows = self.store.lookup(chat, prefix)
        source_delivery = ''
        if len(rows) != 1 or not self._authorized_control(event, rows[0]):
            text = '没有找到该任务。'
        else:
            row = rows[0]
            if row['engine_run_id']:
                source_delivery = event.context['authenticated_wechat_input'].delivery_id
                if not self.store.claim_native_control(source_delivery, row['id']):
                    return True
            with self._lock:
                active = self._active.get(row['id'])
            if action == '状态':
                labels = {'queued': '排队中', 'running': '执行中', 'background': '后台执行中', 'completed': '已完成',
                          'network_wait': '等待连接恢复', 'delivering': '正在发送结果', 'interrupted': '已中断，需核对结果',
                          'failed': '执行失败', 'cancelled': '已取消', 'skipped': '未触发回复', 'delivery_failed': '结果已生成，发送未确认',
                          'delivery_blocked': '结果发送被拦截'}
                stage = labels.get(row['status'], row['status'])
                if row['engine_run_id']:
                    from app.services.execution_service import get_execution_service
                    service = get_execution_service()
                    store = service.store
                    if active:
                        native = store.native_runs.status(row['engine_run_id']) or {}
                        stage = {'waiting_input': '等待本人回答', 'background': '原生后台运行', 'cancelling': '正在取消',
                                 'quiescing': '正在收尾', 'closing': '正在关闭原生会话'}.get(native.get('phase'), stage)
                        if native.get('awaiting_root_stop'):
                            stage = '等待原生根会话结束证据'
                        elif native.get('root_reported_background'):
                            stage = '原生根会话报告仍有后台活动'
                        if not native and service.scheduler.is_queued(row['engine_run_id']):
                            from app.services.antigravity_quota import active as account_cooldown

                            _, route = store.contracts(row['engine_run_id'])
                            if cooldown := account_cooldown(store, route.candidates[0].account_key):
                                stage = cooldown.message()
                    elif row['status'] == 'interrupted':
                        result = store.last_result(row['engine_run_id'])
                        if result and result.error_code == 'native_prompt_not_sent':
                            stage = '原生 prompt 尚未发送'
                text = f'任务 {prefix}：{stage}'
                if active and active.native_antigravity and active.engine_handle is not None:
                    progress = active.engine_handle.teamwork_progress
                    if progress:
                        text += f"\n最近的团队进展\n{progress['text']}"
            elif action.startswith('回答'):
                text = self._answer_interaction(event, row, action)
            elif action == '取消' and active and row['engine_run_id']:
                from app.services.execution_service import get_execution_service
                active.cancel_requested.set()
                self.store.update(active.id, cancel_requested=1)
                try:
                    get_execution_service().cancel(row['engine_run_id'])
                    text = f'已请求取消任务 {prefix}。'
                except Exception:
                    text = f'任务 {prefix} 的取消尚未确认，请稍后查询状态。'
            elif not active or not active.bound.is_set():
                text = '该任务当前没有可操作的执行轮次。'
            elif action == '取消':
                active.cancel_requested.set()
                self.store.update(active.id, cancel_requested=1)
                try:
                    if active.engine_handle is not None:
                        active.engine_handle.cancel()
                    else:
                        active.manager._request('turn/interrupt', {'threadId': active.thread_id, 'turnId': active.turn_id}, timeout=10)
                    text = f'已请求取消任务 {prefix}。'
                except Exception:
                    text = f'任务 {prefix} 的取消尚未确认，请稍后查询状态。'
            else:
                try:
                    params = {'threadId': active.thread_id, 'expectedTurnId': active.turn_id,
                              'input': [{'type': 'text', 'text': action[2:].strip()}]}
                    if active.engine_handle is not None and active.engine_handle.native_lease_id:
                        active.engine_handle.append(action[2:].strip(), input_id=source_delivery)
                    elif active.engine_handle is not None:
                        active.engine_handle.append(action[2:].strip())
                    else:
                        self.store.delivery(active, 'turn/steer', (params,), {},
                            lambda body: active.manager._request('turn/steer', body, timeout=15))
                    if not active.native_antigravity:
                        with active.lock:
                            active.user_additions += (action[2:].strip(),)
                    text = (f'已向任务 {prefix} 提交补充，等待 Antigravity 处理。'
                            if active.native_antigravity else f'已补充到任务 {prefix}。')
                except Exception as exc:
                    logger.warning('Task steer was not confirmed: task=%s error=%s', active.id, exc)
                    code = getattr(exc, 'code', '')
                    if code in {'append_invalid', 'append_closed', 'auth_required', 'native_login_changed',
                                'antigravity_installation_blocked', 'antigravity_storage_paused',
                                'native_account_cooldown'}:
                        text = str(exc)
                    elif code == 'append_unsupported':
                        text = f'任务 {prefix} 所用引擎不支持在途补充，请在本轮结束后发送新消息。'
                    else:
                        text = f'任务 {prefix} 暂未确认收到补充，请稍后查询状态。'
        wx = event.context.get('wx')
        if wx:
            options = {'silent': True} if silent else {}
            if source_delivery:
                options['request_id'] = source_delivery[:32]
            wx.send_message(chat, text, **options)
        return True

    @staticmethod
    def _answer_interaction(event, row, action):
        from app.services.execution_contracts import ExecutionError
        from app.services.execution_service import get_execution_service
        if not row['engine_run_id']:
            return '该任务没有可回答的 Antigravity 交互。'
        _, key, answer = action.split(maxsplit=2)
        try:
            get_execution_service().interactions.respond(row['engine_run_id'], key, answer, channel='wechat',
                                                         event=event, assistant_task_id=row['id'])
        except KeyError:
            return '没有找到该任务。'
        except ExecutionError as exc:
            return str(exc)
        return '已提交本次回答。'

    @staticmethod
    def _authorized_control(event, row):
        run_id = row.get('engine_run_id')
        if not run_id:
            return True
        from app.services.antigravity_input import authorizes_control
        from app.services.execution_service import get_execution_service
        service = get_execution_service()
        try:
            context, route = service.store.contracts(run_id)
        except KeyError:
            return False
        candidate = route.candidates[0]
        profile = service.config.read()[1]["profiles"].get(candidate.profile_id, {})
        return (profile.get("auth_ref") == candidate.auth_ref and not profile.get("revoked")
                and authorizes_control(event, context, expected_text=str(event.data.get('message') or ''))
                and service.authorize(context))

    def request_cancel(self, task_id, check_native_access):
        """Bind operator cancellation to the exact live task and its execution."""
        with self._lock:
            task = self._active.get(task_id)
            if task is None:
                raise ValueError("任务已经结束")
            with task.lock:
                if task.done.is_set() or task.delivery_started:
                    raise ValueError("任务已结束或正在交付")
                if task.native_antigravity:
                    check_native_access()
                if not self.store.mark_cancel_requested(task_id):
                    raise ValueError("任务已结束或正在交付")
                task.cancel_requested.set()
                run_id = getattr(task, 'admitted_run_id', None)
                handle, manager = task.engine_handle, task.manager
                thread_id, turn_id = task.thread_id, task.turn_id
        if run_id:
            from app.services.execution_service import get_execution_service
            get_execution_service().cancel(run_id)
        elif handle is not None:
            handle.cancel()
        elif manager and turn_id:
            manager._request('turn/interrupt', {'threadId': thread_id, 'turnId': turn_id}, timeout=10)
        return {"cancel_requested": True}

    def status(self):
        return self.store.recent()

    def reconcile_native_delivery(self, service, run_id, check_receipt):
        from app.services.antigravity_delivery import reconcile

        with self._lock:
            if any(task.admitted_run_id == run_id for task in self._active.values()):
                raise ExecutionError("delivery_unavailable", "请等待当前微信发送结束")
        return reconcile(self.store, service, run_id, check_receipt)

    def cancel_current(self):
        """Invalidate live replies without shutting down the reusable executors."""
        with self._lock:
            active = list(self._active.values())
            for task in active:
                task.cancel_requested.set()
        for task in active:
            try:
                if task.engine_handle is not None:
                    task.engine_handle.cancel()
                elif task.manager and task.turn_id:
                    task.manager._interrupt_turn(task.thread_id, task.turn_id)
            except Exception:
                logger.exception("助手任务中断请求失败", extra={"task_id": task.id})

    def close(self):
        with self._queue_lock:
            self._closed = True
            self._dispatch_queues.clear()
            self._pending = 0
            self._dispatch_pool.shutdown(wait=False, cancel_futures=True)
        self.cancel_current()
        self._pool.shutdown(wait=False, cancel_futures=False)
        self._control_pool.shutdown(wait=False, cancel_futures=True)
