"""Host-only account, chat grants and durable creation receipts."""

from contextlib import contextmanager
import math
from datetime import date
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CreationError(ValueError):
    """Safe for display to the user. Never include server bodies or credentials."""


class VideoTooLong(CreationError):
    pass


MusicModel = Literal["Lyria 4", "Lyria 3.5"]


class CreationPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    max_video_minutes: int = Field(default=5, ge=1, le=15)
    video_model: Literal["auto", "omni-flash-1.2", "veo-lite"] = "auto"
    mandarin: MusicModel = "Lyria 4"
    cantonese: MusicModel = "Lyria 4"
    other: MusicModel = "Lyria 4"
    instrumental: MusicModel = "Lyria 4"

    def check_length(self, seconds):
        # MP3 encoder delay and the last video frame can add a fraction of a second.
        if seconds > self.max_video_minutes * 60 + 0.1:
            raise VideoTooLong(
                f"单支视频上限为 {self.max_video_minutes} 分钟，已暂停。"
                "请缩短成片，或在「能力中心 → 音乐与视频」调整上限。"
            )

    def instructions(self):
        video = {
            "auto": "主要镜头优先 Omni 1.2 Flash，简单镜头可选 Veo 3.1 Lite。",
            "omni-flash-1.2": "固定使用 Omni 1.2 Flash，每镜 3 至 15 秒。",
            "veo-lite": "固定使用 Veo 3.1 Lite，每镜 4、6 或 8 秒，多图参考仅 8 秒。",
        }[self.video_model]
        return (
            f"单支新视频（含 MV 和本地剪辑）最长 {self.max_video_minutes} 分钟。"
            "按最终片长规划。若明确要求超长，先说明限制，询问是否缩短，勿提交作曲或镜头，勿自行截断或拆分。"
            f"{video}音乐默认按演唱语言选择，普通话用 {self.mandarin}，"
            f"粤语用 {self.cantonese}，其他语言用 {self.other}，纯音乐用 {self.instrumental}。"
        )


def private_root():
    project = sha256(os.path.normcase(str(Path(__file__).resolve().parents[3])).encode()).hexdigest()[:16]
    return Path(os.getenv("LOCALAPPDATA") or Path.home() / ".local/share") / "Mabobot" / project / "creation"


class Store:
    def __init__(self, root=None):
        self.root = root or private_root()
        self.path = self.root / "creation.sqlite3"

    @contextmanager
    def db(self, *, write=False):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=25)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if db.execute("pragma user_version").fetchone()[0] < 8:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("pragma user_version").fetchone()[0] < 8:
                        self._upgrade(db)
                    db.commit()
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @staticmethod
    def _upgrade(db):
        # Preserve the user's chat choices and limits. Never transfer login authority.
        db.execute("PRAGMA secure_delete=ON")
        if "auth" in {r[1] for r in db.execute("PRAGMA table_info(settings)")}:
            db.execute("UPDATE settings SET account='',auth=NULL,enabled=0,revision=revision+1")
            db.execute("ALTER TABLE settings DROP COLUMN auth")
            db.execute("ALTER TABLE settings ADD COLUMN music_key TEXT DEFAULT ''")
            db.execute("ALTER TABLE settings ADD COLUMN video_key TEXT DEFAULT ''")
        if "daily" in {r[1] for r in db.execute("PRAGMA table_info(settings)")}:
            db.execute("ALTER TABLE settings DROP COLUMN daily")
            db.execute("ALTER TABLE settings ADD COLUMN percent INTEGER DEFAULT 80")
            db.execute("UPDATE settings SET visuals=0")
        db.execute("DROP TABLE IF EXISTS pending_login")
        db.execute("DROP TABLE IF EXISTS download_requests")
        schema = """
            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER DEFAULT 0,
                account TEXT DEFAULT '', music_key TEXT DEFAULT '', video_key TEXT DEFAULT '', enabled INTEGER DEFAULT 0,
                grants TEXT DEFAULT '[]', percent INTEGER DEFAULT 80, visuals INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS flow_balances (
                identity TEXT PRIMARY KEY, peak REAL NOT NULL, observed REAL NOT NULL, available REAL NOT NULL);
            INSERT OR IGNORE INTO settings(id) VALUES(1);
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, account TEXT, scope TEXT, message TEXT, kind TEXT,
                created REAL, day TEXT, description TEXT, state TEXT, ids TEXT DEFAULT '[]',
                UNIQUE(account,scope,message,kind));
            CREATE INDEX IF NOT EXISTS by_chat ON jobs(account,scope,created);
            CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY, account TEXT, scope TEXT, created REAL,
                name TEXT, plan TEXT, files TEXT);
            CREATE INDEX IF NOT EXISTS projects_by_chat ON projects(account,scope,created);
            CREATE TABLE IF NOT EXISTS song_delivery (
                job TEXT PRIMARY KEY, mode TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS flow_files (
                job TEXT, version INTEGER, metadata TEXT NOT NULL, PRIMARY KEY(job,version));
        """
        for sql in schema.split(";"):
            if sql.strip():
                db.execute(sql)
        if "policy" not in {r[1] for r in db.execute("PRAGMA table_info(settings)")}:
            db.execute("ALTER TABLE settings ADD COLUMN policy TEXT NOT NULL DEFAULT '{}'")
        # Migrate the retired model once. Keep explicit 3.5 selections on other installations.
        row = db.execute("SELECT policy FROM settings WHERE id=1").fetchone()
        original = json.loads(row[0])
        policy = original.copy()
        for field in ("mandarin", "cantonese", "other", "instrumental"):
            if policy.get(field) == "Lyria 3 Pro":
                policy[field] = "Lyria 4"
        if policy != original:
            db.execute("UPDATE settings SET policy=?,revision=revision+1 WHERE id=1",
                       (CreationPolicy.model_validate(policy).model_dump_json(),))
        db.execute("PRAGMA user_version=8")

    def settings(self):
        if not self.path.exists():
            return dict(revision=0, account="", enabled=False, grants=[], percent=80, visuals=0)
        with self.db() as db:
            row = dict(
                db.execute("SELECT revision,account,enabled,grants,percent,visuals FROM settings").fetchone()
            )
        row["grants"] = json.loads(row["grants"])
        return row

    def policy(self):
        if not self.path.exists():
            return CreationPolicy()
        with self.db() as db:
            return CreationPolicy.model_validate_json(db.execute("SELECT policy FROM settings").fetchone()[0])

    def cached_balances(self, account):
        if not account:
            return {}
        with self.db() as db:
            rows = db.execute(
                """SELECT CASE WHEN b.identity=s.music_key THEN 'music' ELSE 'video' END AS kind,
                          b.peak, b.observed, b.available FROM settings s JOIN flow_balances b
                   ON b.identity IN (s.music_key,s.video_key) WHERE s.account=? AND b.identity<>''""",
                (account,),
            )
            return {
                r["kind"]: {"baseline": r["peak"], "balance": r["observed"], "available": r["available"]}
                for r in rows
            }

    def configure(self, revision, enabled, grants, percent, visuals, policy=None):
        with self.db(write=True) as db:
            if (
                enabled
                and visuals
                and not db.execute("SELECT video_key FROM settings WHERE video_key<>''").fetchone()
            ):
                raise CreationError("请先登录并绑定 Google Flow，再启用动态镜头")
            if not db.execute(
                """UPDATE settings SET enabled=?,grants=?,percent=?,visuals=?,policy=COALESCE(?,policy),revision=revision+1
                    WHERE revision=? AND (account<>'' OR ?=0)""",
                (enabled, json.dumps(grants), percent, visuals,
                 policy.model_dump_json() if policy is not None else None, revision, enabled),
            ).rowcount:
                raise CreationError("请先绑定 Google 账号或刷新页面后重试")

    def connect(self, revision, music_key="", video_key="", credits=None, video_credits=None):
        with self.db(write=True) as db:
            row = db.execute("SELECT * FROM settings WHERE revision=?", (revision,)).fetchone()
            if not row:
                raise CreationError("账户设置已经改变，请刷新")
            account = row["account"]
            if (
                not music_key
                or music_key != row["music_key"]
                or (row["video_key"] and video_key != row["video_key"])
            ):
                account = uuid.uuid4().hex if music_key else ""
                db.execute("UPDATE settings SET enabled=0, visuals=0")
            db.execute(
                """UPDATE settings SET account=?,music_key=?,video_key=?,revision=revision+1""",
                (account, music_key, video_key),
            )
            for key, balance in ((music_key, credits), (video_key, video_credits)):
                if key and balance is not None:
                    self._observe(db, key, balance, row["percent"])

    @staticmethod
    def _observe(db, identity, balance, percent):
        # Keep a stable floor across restarts, rebindings and delayed balance updates.
        if not identity or type(balance) not in (int, float) or not 0 <= balance < float("inf"):
            raise CreationError("无法确认 Google 余额，已暂停生成。")
        db.execute(
            """INSERT INTO flow_balances VALUES(?,?,?,?)
                   ON CONFLICT(identity) DO UPDATE SET peak=max(peak,excluded.peak),
                   available=CASE WHEN observed=excluded.observed THEN available ELSE excluded.observed END,
                   observed=excluded.observed""",
            (identity, balance, balance, balance),
        )
        peak, available = db.execute(
            "SELECT peak,available FROM flow_balances WHERE identity=?", (identity,)
        ).fetchone()
        floor = math.ceil(peak * (100 - percent) / 100)
        return {"baseline": peak, "reserve": floor, "usable": max(0, available - floor)}

    def budgets(self, account, status):
        with self.db(write=True) as db:
            row = db.execute("SELECT * FROM settings WHERE account=? AND account<>''", (account,)).fetchone()
            if not row:
                return {}
            return {
                kind: self._observe(db, row[key], status[field], row["percent"])
                for kind, key, field in (
                    ("music", "music_key", "credits"),
                    ("video", "video_key", "video_credits"),
                )
                if row[key] and row[key] == status.get(key) and status.get(field) is not None
            }

    def binding(self, account):
        with self.db() as db:
            row = db.execute(
                "SELECT music_key,video_key FROM settings WHERE account=? AND account<>''", (account,)
            ).fetchone()
            if not row:
                raise CreationError("Google 账号已断开，请重新绑定")
            return tuple(row)

    def previous(self, account, scope, message, kind):
        with self.db() as db:
            row = db.execute(
                "SELECT id FROM jobs WHERE account=? AND scope=? AND message=? AND kind=?",
                (account, scope, message, kind),
            ).fetchone()
            return row[0] if row else None

    def claim(self, account, scope, message, kind, description, *, balance, cost, mode="audio"):
        """Reserve before any remote write. Never replay a possibly accepted POST."""
        with self.db(write=True) as db:
            config = db.execute("SELECT * FROM settings WHERE account=? AND enabled=1", (account,)).fetchone()
            if not config or scope not in json.loads(config["grants"]):
                raise CreationError("当前聊天的创作权限已关闭")
            previous = db.execute(
                "SELECT id FROM jobs WHERE account=? AND scope=? AND message=? AND kind=?",
                (account, scope, message, kind),
            ).fetchone()
            if previous:
                return previous[0], False
            day = date.today().isoformat()
            if kind == "video" and not config["visuals"]:
                raise CreationError("当前未启用 Google Flow 镜头。")
            identity = config["music_key" if kind == "music" else "video_key"]
            budget = self._observe(db, identity, balance, config["percent"])
            if type(cost) not in (int, float) or not 0 <= cost <= budget["usable"]:
                raise CreationError(
                    f"已暂停生成。按 {config['percent']}% 用量上限，需保留 {budget['reserve']} 点，"
                    f"当前可用 {budget['usable']:g} 点，无法承担这次生成。"
                )
            db.execute("UPDATE flow_balances SET available=available-? WHERE identity=?", (cost, identity))
            job = str(uuid.uuid4())
            db.execute(
                """INSERT INTO jobs(id,account,scope,message,kind,created,day,description,state)
                          VALUES(?,?,?,?,?,?,?,?,'unknown')""",
                (job, account, scope, message, kind, time.time(), day, description),
            )
            if kind == "music":
                db.execute("INSERT INTO song_delivery VALUES(?,?)", (job, mode))
            return job, True

    def accepted(self, job, ids, metadata=None):
        with self.db(write=True) as db:
            if db.execute(
                "UPDATE jobs SET state='complete',ids=? WHERE id=? AND state='unknown'",
                (json.dumps(ids), job),
            ).rowcount:
                for index, info in enumerate(metadata or []):
                    db.execute("INSERT INTO flow_files VALUES(?,?,?)", (job, index, json.dumps(info)))

    def metadata(self, account, scope, job, index):
        with self.db() as db:
            row = db.execute(
                """SELECT metadata FROM flow_files f JOIN jobs j ON j.id=f.job
                WHERE j.account=? AND j.scope=? AND j.id=? AND f.version=?""",
                (account, scope, job, index),
            ).fetchone()
            if not row:
                raise CreationError("此聊天无法访问该文件")
            return json.loads(row[0])

    def jobs(self, account, scope, job=None):
        with self.db() as db:
            rows = db.execute(
                """SELECT id,kind,created,description,state,ids,
                COALESCE((SELECT mode FROM song_delivery WHERE job=jobs.id),'audio') AS mode FROM jobs
                WHERE account=? AND scope=? AND (? IS NULL OR id=?) ORDER BY created DESC LIMIT 20""",
                (account, scope, job, job),
            ).fetchall()
        return [{**dict(row), "ids": json.loads(row["ids"])} for row in rows]

    def save_project(self, account, scope, name, plan, files):
        project = uuid.uuid4().hex
        with self.db(write=True) as db:
            db.execute(
                "INSERT INTO projects VALUES(?,?,?,?,?,?,?)",
                (project, account, scope, time.time(), name, json.dumps(plan), json.dumps(files)),
            )
        return project

    def projects(self, account, scope, project=None):
        with self.db() as db:
            rows = db.execute(
                """SELECT id,created,name,plan,files FROM projects
                    WHERE account=? AND scope=? AND (? IS NULL OR id=?) ORDER BY created DESC LIMIT 10""",
                (account, scope, project, project),
            ).fetchall()
        if project:
            if not rows:
                raise CreationError("此聊天找不到对应项目")
            return json.loads(rows[0]["plan"]), json.loads(rows[0]["files"])
        return [dict(id=r["id"], name=r["name"], created=r["created"]) for r in rows]
