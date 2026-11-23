"""One-use ACP permission and elicitation replies bound to a native run."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import re
import threading
import time
from urllib.parse import urlsplit
import uuid

from app.services.execution_contracts import ExecutionError, canonical
from app.utils.source_message_policy import ActionBlocked


logger = logging.getLogger(__name__)
_PERMISSION_CANCELLED = {"outcome": {"outcome": "cancelled"}}
_FORM_CANCELLED = {"action": "cancel"}
_PENDING_PHASES = {"active", "background", "waiting_input", "quiescing"}
_WECHAT_SCRIPT_REVIEW_BYTES = 1400


def _text(value, limit):
    return value[:limit] if isinstance(value, str) else ""


def _permission(data):
    choices = []
    for option in data.get("options", [])[:20]:
        if not isinstance(option, dict) or option.get("kind") not in {"allow_once", "reject_once"}:
            continue
        key = _text(option.get("id"), 128)
        if key and key not in {item["id"] for item in choices}:
            choices.append({"id": key, "kind": option["kind"], "name": _text(option.get("name"), 120)})
    if not choices:
        raise ValueError("The ACP permission request has no applicable options")
    locations = [_text(path, 240) for path in data.get("locations", [])[:8] if isinstance(path, str)]
    result = {"title": _text(data.get("title"), 240), "tool_kind": _text(data.get("tool_kind"), 40),
              "locations": locations, "options": choices}
    if "artifact_path" in data:
        from app.services.antigravity_workspace import artifact_source
        path = data["artifact_path"]
        try:
            artifact_source(path)
        except ExecutionError as exc:
            raise ValueError("The ACP permission request has an invalid artifact path") from exc
        if len(path) > 1024 or any(ord(char) < 32 or ord(char) == 127 for char in path):
            raise ValueError("The ACP permission request has an invalid artifact path")
        result["artifact_path"] = path
    if "workflow_script" in data:
        script = data["workflow_script"]
        if not isinstance(script, str) or not script.strip() or len(script.encode("utf-8")) > 4096:
            raise ValueError("The workflow permission has no complete reviewable script")
        result["workflow_script"] = script
    return result


def _form_choices(rules, types, alternative):
    choices, labels = rules.get("enum"), rules.get("enumNames")
    options = rules.get(alternative)
    if options is not None:
        if (choices is not None or not isinstance(options, list) or not 1 <= len(options) <= 40
                or any(not isinstance(item, dict) or set(item) - {"const", "title", "_meta"}
                       or "const" not in item or "title" not in item for item in options)):
            raise ValueError("The ACP form requested unsupported choices")
        choices = [item["const"] for item in options]
        labels = [item["title"] for item in options]
    if choices is None:
        return {}
    if (not isinstance(choices, list) or not 1 <= len(choices) <= 40
            or any(type(value) not in types for value in choices)
            or len({canonical(value) for value in choices}) != len(choices)):
        raise ValueError("The ACP form has invalid choices")
    if labels is None:
        return {"enum": choices}
    if (not isinstance(labels, list) or len(labels) != len(choices)
            or any(not isinstance(label, str) for label in labels)):
        raise ValueError("The ACP form has invalid choice labels")
    return {"enum": choices, "enumNames": [_text(label, 160) for label in labels]}


def _form_field(rules):
    kind = rules.get("type")
    annotations = {"type", "title", "description", "default", "_meta"}
    if kind == "array":
        limits = {"minItems", "maxItems", "uniqueItems"}
        items = rules.get("items")
        if (set(rules) - (annotations | limits | {"items"}) or not isinstance(items, dict)
                or set(items) - {"type", "enum", "enumNames", "anyOf", "_meta"}
                or items.get("type", "string") != "string"):
            raise ValueError("The ACP form requested an unsupported array")
        choices = _form_choices(items, (str,), "anyOf")
        if not choices:
            raise ValueError("The ACP form array needs defined choices")
        extra = {"items": {"type": "string", **choices}}
    else:
        limits = {"minLength", "maxLength", "minimum", "maximum"}
        types = {"string": (str,), "number": (int, float), "integer": (int,), "boolean": (bool,)}
        if kind not in tuple(types) or set(rules) - (annotations | limits | {"format", "enum", "oneOf", "enumNames"}):
            raise ValueError("The ACP form requested an unsupported schema")
        extra = _form_choices(rules, types[kind], "oneOf")
    visible = {"type", "title", "description"} | limits
    return {**{key: value for key, value in rules.items() if key in visible and value is not None}, **extra}


def _form(data):
    source = data.get("schema")
    if not isinstance(source, dict) or source.get("type") != "object":
        raise ValueError("The ACP form does not declare an object")
    properties, required = source.get("properties"), source.get("required")
    if required is None:
        required = []
    if not isinstance(properties, dict) or len(properties) > 20 or not isinstance(required, list):
        raise ValueError("The ACP form field limit was exceeded")
    fields = {}
    for name, rules in properties.items():
        if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", name)
                or re.search(r"(password|token|secret|credential|api[-_]?key)", name, re.I)
                or not isinstance(rules, dict)):
            raise ValueError("The ACP form requested an unsupported field")
        fields[name] = _form_field(rules)
    if any(not isinstance(name, str) or name not in fields for name in required):
        raise ValueError("The ACP form has an unknown required field")
    schema = {"type": "object", "properties": fields, "required": required, "additionalProperties": False}
    from jsonschema import Draft202012Validator
    from jsonschema.exceptions import SchemaError
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        raise ValueError("The ACP form schema is invalid") from exc
    return {"message": _text(data.get("message"), 1000), "schema": schema}


def _url_request(data):
    url = data.get("url")
    if (not isinstance(url, str) or not 1 <= len(url) <= 2048 or not url.isascii()
            or re.search(r"[\x00-\x20\x7f\\]", url)):
        raise ValueError("Antigravity requested an invalid URL")
    target = urlsplit(url)
    host = target.hostname or ""
    labels = host.split(".")
    if (target.scheme != "https" or target.username is not None or target.password is not None
            or len(host) > 253 or len(labels) < 2 or labels[-1] in {"localhost", "local", "internal", "lan", "home"}
            or not (labels[-1].isalpha() or labels[-1].startswith("xn--"))
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)):
        raise ValueError("Antigravity requested an unsupported HTTPS destination")
    port = target.port
    if port is not None and port < 1:
        raise ValueError("Antigravity requested an invalid port")
    authority = host if port in {None, 443} else f"{host}:{port}"
    return {"host": authority, "url": url, "message": _text(data.get("message"), 1000)}


def wechat_notice(task_id, key, kind, data):
    if kind == "teamwork_progress":
        return (f"Antigravity 团队任务 {task_id[:12]} · 阶段进展\n{data['text']}\n"
                f"如需回答，可发送「任务 {task_id[:12]} 补充 你的回答」。")
    command = f"任务 {task_id[:12]} 回答 {key}"
    if kind == "permission":
        lines = ["Antigravity 请求权限", data["title"], data["tool_kind"], *data["locations"]]
        artifact = data.get("artifact_path")
        if artifact:
            lines.extend(("任务正常结束后发送工作区文件", artifact))
        script = data.get("workflow_script")
        if script:
            if len(script.encode("utf-8")) > _WECHAT_SCRIPT_REVIEW_BYTES:
                lines.append("请在本机工作台查看完整工作流脚本并审批。")
                lines.append(f"发送「{command} 取消」可关闭请求。")
                return "\n".join(line for line in lines if line)
            lines.extend(("请核对以下原生工作流脚本", script))
        lines.extend(f"{number}. {item['name'] or ('允许一次' if item['kind'] == 'allow_once' else '拒绝')}"
                     for number, item in enumerate(data["options"], 1))
        lines.append(f"发送「{command} 选项编号」，或将选项编号替换为「取消」。")
    elif kind == "url":
        lines = ["Antigravity 请求打开外部页面", data["host"], "请在本机工作台核对完整地址并决定是否打开。",
                 f"可发送「{command} 拒绝」或「{command} 取消」。"]
    else:
        lines = ["Antigravity 等待回答", data["message"]]
        for name, rules in data["schema"]["properties"].items():
            requirement = "必填" if name in data["schema"]["required"] else "选填"
            multi = rules["type"] == "array"
            selection = rules["items"] if multi else rules
            choices = selection.get("enum")
            if choices and "enumNames" in selection:
                choices = [f"{json.dumps(value, ensure_ascii=False)} = {label}"
                           for value, label in zip(choices, selection["enumNames"])]
            choices = json.dumps(choices, ensure_ascii=False) if choices else rules["type"]
            guide = "多选，使用 JSON 数组，" if multi else ""
            lines.append(f"{name}（{requirement}，{guide}{choices[:180]}）{_text(rules.get('description'), 100)}")
        lines.append(f"发送「{command} JSON对象」，也可用「拒绝」或「取消」回答。")
    return "\n".join(line for line in lines if line)


class InteractionBroker:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.condition = threading.Condition()
        self._notice_pool = ThreadPoolExecutor(2, thread_name_prefix="antigravity-notice")
        self._notice_slots = threading.BoundedSemaphore(16)
        self._live_urls = {}

    def close(self):
        self._notice_pool.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def initialize(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS engine_interactions (
                id TEXT PRIMARY KEY, run_id TEXT NOT NULL, attempt_id TEXT NOT NULL,
                lease_id TEXT NOT NULL, native_request_id TEXT NOT NULL, kind TEXT NOT NULL,
                request_json TEXT NOT NULL, response_json TEXT, state TEXT NOT NULL,
                created_at REAL NOT NULL, expires_at REAL NOT NULL, answered_by TEXT,
                UNIQUE(lease_id,native_request_id)
            );
            CREATE INDEX IF NOT EXISTS engine_interactions_run ON engine_interactions(run_id,state);
            CREATE INDEX IF NOT EXISTS engine_interactions_lease ON engine_interactions(lease_id,state,kind);
        """)

    @staticmethod
    def _lease(db, run_id, attempt_id, lease_id):
        row = db.execute("""SELECT phase,released_at,native_session_id FROM engine_run_leases
            WHERE lease_id=? AND run_id=? AND attempt_id=?""", (lease_id, run_id, attempt_id)).fetchone()
        if (not row or row["released_at"] is not None or not row["native_session_id"]
                or row["phase"] not in _PENDING_PHASES):
            raise ExecutionError("interaction_closed", "Antigravity 已关闭该交互通道")
        return row

    def _still_authorized(self, context, candidate):
        self.service.require_active(context)
        current = self.service.config.read()[1]["profiles"].get(candidate.profile_id, {})
        if (current.get("auth_ref") != candidate.auth_ref or current.get("revoked")
                or current.get("engine") != "antigravity" or str(current.get("generation")) != candidate.generation):
            raise ExecutionError("authorization_revoked", "Antigravity Profile 授权已撤回")

    def report_teamwork_progress(self, request, handle, params):
        sequence = params.get("sequence")
        text = params.get("text")
        lease = handle.native_lease_id
        context = request.context
        if (params.get("lease_id") != lease or params.get("session_id") != handle.session_id
                or not isinstance(text, str) or not 0 < len(text) <= 1600 or not text.strip()
                or type(sequence) is not int or not 0 < sequence < 2 ** 53):
            return False
        self._still_authorized(context, request.candidate)
        with self.store.connect() as db:
            db.execute("BEGIN")
            bound = self._lease(db, context.run_id, request.attempt_id, lease)
            stop = self.store.native_runs.latest_root_boundary(db, lease)
        evidence = json.loads(stop["summary_json"]) if stop and stop["kind"] == "stop" and stop["sequence"] == sequence else {}
        if (bound["phase"] != "background" or bound["native_session_id"] != handle.session_id
                or not isinstance(evidence, dict) or evidence.get("fully_idle") is not False
                or evidence.get("reason") != "NO_TOOL_CALL" or evidence.get("error") is not False
                or not handle.record_teamwork_progress(sequence, text)):
            return False
        notice = getattr(handle, "interaction_notice", None)
        if notice is not None:
            try:
                if not notice("", "teamwork_progress", {"text": text}):
                    logger.warning("Antigravity Teamwork progress delivery is unconfirmed")
            except Exception:
                logger.warning("Antigravity Teamwork progress was recorded but its WeChat notice was not confirmed")
        return True

    def ask(self, request, handle, params):
        kind = params["kind"]
        fallback = _PERMISSION_CANCELLED if kind == "permission" else _FORM_CANCELLED
        context, candidate = request.context, request.candidate
        handlers = {"permission": _permission, "form": _form, "url": _url_request}
        if kind not in handlers or params.get("lease_id") != handle.native_lease_id:
            return fallback
        native_id = params.get("request_id")
        if handle.cancel_requested.is_set() or not isinstance(native_id, str) or not re.fullmatch(r"[0-9]{1,12}", native_id):
            return fallback
        try:
            data = handlers[kind](params["data"])
            notify_data = {"host": data["host"]} if kind == "url" else data
            encoded = canonical(notify_data)
        except (TypeError, ValueError, KeyError, UnicodeError):
            return fallback
        if len(encoded.encode()) > 12 * 1024:
            return fallback
        try:
            self._still_authorized(context, candidate)
        except ExecutionError:
            return fallback
        expires = min(context.deadline, time.time() + 100)
        if expires <= time.time():
            return fallback
        key = uuid.uuid4().hex
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.store.require_active(context.run_id, db=db)
            self._lease(db, context.run_id, request.attempt_id, handle.native_lease_id)
            created = db.execute("""INSERT OR IGNORE INTO engine_interactions
                (id,run_id,attempt_id,lease_id,native_request_id,kind,request_json,state,created_at,expires_at)
                VALUES(?,?,?,?,?,?,?,'pending',?,?)""", (key, context.run_id, request.attempt_id, handle.native_lease_id,
                native_id, kind, encoded, time.time(), expires)).rowcount
        if not created:
            return fallback
        if kind == "url":
            with self.condition:
                self._live_urls[key] = data
        try:
            self._enqueue_notice(request, handle, key, kind, notify_data)
            return self._wait_for_answer(request, handle, key, expires, fallback)
        finally:
            if kind == "url":
                with self.condition:
                    self._live_urls.pop(key, None)

    def _wait_for_answer(self, request, handle, key, expires, fallback):
        context, candidate = request.context, request.candidate
        while not handle.cancel_requested.is_set() and time.time() < expires:
            try:
                self._still_authorized(context, candidate)
                with self.store.connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    self.store.require_active(context.run_id, db=db)
                    self._lease(db, context.run_id, request.attempt_id, handle.native_lease_id)
                    row = db.execute("SELECT state,response_json FROM engine_interactions WHERE id=?", (key,)).fetchone()
                    if row["state"] == "answered" and not handle.cancel_requested.is_set():
                        response = json.loads(row["response_json"])
                        db.execute("UPDATE engine_interactions SET state='consumed',response_json=NULL WHERE id=?", (key,))
                        return response
                    if row["state"] != "pending":
                        break
            except ExecutionError:
                break
            with self.condition:
                self.condition.wait(timeout=0.2)
        with self.store.connect() as db:
            db.execute("""UPDATE engine_interactions SET state=?,response_json=NULL WHERE id=?
                AND state IN ('pending','answered')""", ("expired" if time.time() >= expires else "cancelled", key))
        return fallback

    def _enqueue_notice(self, request, handle, key, kind, data):
        notice = getattr(handle, "interaction_notice", None)
        if notice is None:
            return
        if not self._notice_slots.acquire(blocking=False):
            logger.warning("Antigravity interaction notice queue is full")
            return

        def still_pending():
            context = request.context
            if handle.cancel_requested.is_set():
                return False
            try:
                self._still_authorized(context, request.candidate)
                with self.store.connect() as db:
                    self.store.require_active(context.run_id, db=db)
                    self._lease(db, context.run_id, request.attempt_id, handle.native_lease_id)
                    return db.execute("""SELECT 1 FROM engine_interactions WHERE id=? AND state='pending'
                        AND expires_at>?""", (key, time.time())).fetchone() is not None
            except ExecutionError:
                return False

        def send():
            try:
                if still_pending() and not notice(key, kind, data, still_pending=still_pending):
                    logger.warning("Antigravity interaction notice delivery is unconfirmed")
            except ActionBlocked:
                pass
            except Exception:
                logger.warning("Antigravity interaction was recorded but its WeChat notice was not confirmed")

        try:
            pending = self._notice_pool.submit(send)
        except RuntimeError:
            self._notice_slots.release()
        else:
            pending.add_done_callback(lambda _: self._notice_slots.release())

    def _context(self, run_id):
        context, route = self.store.contracts(run_id)
        candidate = route.candidates[0]
        if candidate.engine != "antigravity":
            raise ExecutionError("interaction_closed", "该任务没有 Antigravity 交互")
        self._still_authorized(context, candidate)
        return context

    def pending(self, run_id):
        self._context(run_id)
        with self.store.connect() as db:
            rows = db.execute("""SELECT id,kind,request_json,expires_at FROM engine_interactions
                WHERE run_id=? AND state='pending' AND expires_at>? ORDER BY created_at""", (run_id, time.time())).fetchall()
        with self.condition:
            return [{"id": row["id"], "kind": row["kind"], "expires_at": row["expires_at"],
                     "data": dict(self._live_urls[row["id"]]) if row["kind"] == "url" else json.loads(row["request_json"])}
                    for row in rows if row["kind"] != "url" or row["id"] in self._live_urls]

    def respond(self, run_id, key, answer, *, channel, event=None, assistant_task_id=""):
        context = self._context(run_id)
        if channel == "wechat":
            from app.services.antigravity_input import authorizes_control
            text = str(event.data.get("message") or "").strip() if event is not None else ""
            parts = text.split(maxsplit=4)
            if (len(parts) != 5 or parts[0] != "任务" or parts[2] != "回答" or parts[3:] != [key, answer]
                    or not 8 <= len(parts[1]) <= 32 or not assistant_task_id.startswith(parts[1])
                    or not authorizes_control(event, context, expected_text=text)):
                raise ExecutionError("owner_required", "只有当前任务的本人可以回答")
        elif channel != "local_console":
            raise ExecutionError("owner_required", "无法验证 Antigravity 交互来源")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.store.require_active(run_id, db=db)
            row = db.execute("SELECT * FROM engine_interactions WHERE id=? AND run_id=?", (key, run_id)).fetchone()
            if not row or row["state"] != "pending" or row["expires_at"] <= time.time():
                raise ExecutionError("interaction_closed", "此请求已回答、取消或过期")
            self._lease(db, run_id, row["attempt_id"], row["lease_id"])
            if row["kind"] == "url":
                with self.condition:
                    if key not in self._live_urls:
                        raise ExecutionError("interaction_closed", "此网址请求已关闭")
            value = self._response(row["kind"], json.loads(row["request_json"]), answer, channel)
            db.execute("UPDATE engine_interactions SET state='answered',response_json=?,answered_by=? WHERE id=?",
                       (canonical(value), channel, key))
        with self.condition:
            self.condition.notify_all()
        return {"accepted": True}

    @staticmethod
    def _response(kind, request, answer, channel):
        if answer == "取消":
            return _PERMISSION_CANCELLED if kind == "permission" else _FORM_CANCELLED
        if kind == "permission":
            options = request["options"]
            if channel == "wechat" and isinstance(answer, str) and re.fullmatch(r"[1-9][0-9]?", answer):
                number = int(answer)
                answer = options[number - 1]["id"] if number <= len(options) else ""
            if not isinstance(answer, str) or answer not in {item["id"] for item in options}:
                raise ExecutionError("interaction_response", "请选择本次审批列出的选项")
            script = request.get("workflow_script")
            if (channel == "wechat" and script and len(script.encode("utf-8")) > _WECHAT_SCRIPT_REVIEW_BYTES
                    and any(item["id"] == answer and item["kind"] == "allow_once" for item in options)):
                raise ExecutionError("interaction_response", "请在本机工作台核对完整工作流脚本后审批")
            return {"outcome": {"outcome": "selected", "optionId": answer}}
        if answer == "拒绝":
            return {"action": "decline"}
        if kind == "url":
            if channel != "local_console" or answer != "打开":
                raise ExecutionError("interaction_response", "请在本机工作台核对网址并确认打开")
            return {"action": "accept"}
        if channel == "wechat" and isinstance(answer, str):
            try:
                answer = json.loads(answer)
            except ValueError as exc:
                raise ExecutionError("interaction_response", "请按提示发送 JSON 答案或拒绝") from exc
        from jsonschema import Draft202012Validator
        try:
            valid = isinstance(answer, dict) and len(canonical(answer).encode()) <= 4096
        except (ValueError, TypeError, UnicodeError):
            valid = False
        if not valid:
            raise ExecutionError("interaction_response", "Antigravity 回答格式无效")
        if not Draft202012Validator(request["schema"]).is_valid(answer):
            raise ExecutionError("interaction_response", "答案不符合 Antigravity 表单的字段和选项")
        return {"action": "accept", "content": answer}

    def cancel_run(self, run_id):
        with self.store.connect() as db:
            db.execute("""UPDATE engine_interactions SET state='cancelled',response_json=NULL
                WHERE run_id=? AND state IN ('pending','answered')""", (run_id,))
        with self.condition:
            self.condition.notify_all()
