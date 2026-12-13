"""Keep intermediate media private, including when a model omits the delivery manifest."""

import json
import logging
from pathlib import Path
import re

from . import media
from .store import CreationError, VideoTooLong

logger = logging.getLogger(__name__)

MV_INCOMPLETE = "未能确认可交付的完整 MV，已保留现有素材，未发送散件。"
FILM_INCOMPLETE = "还没确认带声音的完整视频，未发送配乐或分镜。可以继续原任务完成剪辑。"
SONG_INCOMPLETE = "尚未取得可交付的 MP3 文件，请稍后继续查询原任务，不用重新生成。"
LYRIC_INCOMPLETE = "歌词视频尚未完成，已保留原曲，可继续制作。"
SONG_LINK = re.compile(
    r"(?:https?://)?(?:[a-z0-9-]+\.)*(?:flowmusic\.app|flow\.google\.com|flow-content\.google)/", re.I
)


class FileDelivery:
    def __init__(self):
        self.mode = None
        self.job = None
        self.audio = {}
        self.shots = set()
        self.shot_hashes = set()
        self.movie = None
        self.filtered_soundtrack = False
        self.lyric_attempted = False
        self.notice = ""
        self.waiting = False
        self.finalized = False

    def start(self, job):
        self.job = job
        self.mode = job["mode"]

    def selected(self, requested, session):
        if not self.mode:
            return requested
        if self.waiting:
            return []
        session.check()
        if self.mode == "audio" and (self.shots or requested):
            # Older jobs call instrumental scores "audio". A selected edit or
            # actual video work takes precedence over automatic MP3 recovery.
            refs = session.browser.delivery_refs.snapshot()
            if self.shots or any(Path(refs.get(ref, ref)).suffix.lower() == ".mp4" for ref in requested):
                self.mode = "soundtrack"
        if self.mode == "lyric_video":
            if not self.finalized and not self.lyric_attempted and not self.movie and not self.notice:
                if not self.audio and self.job:
                    result = session.execute("music", "export", {"job": self.job["id"], "index": 0})
                    self.notice = result.get("error", "")
                if self.audio and not self.notice:
                    tracks = list(self.audio.values())
                    track = next((ref for ref in requested or () if ref in tracks), tracks[0])
                    result = session.execute("media", "lyric_video", {"audio": track})
                    self.notice = result.get("error", "")
            chosen = [self.movie] if self.movie else []
            if not chosen:
                self.notice = self.notice or LYRIC_INCOMPLETE
        elif self.mode in {"mv", "soundtrack"}:
            if not self.movie and requested:
                self._select_external_edit(requested, session)
            chosen = [self.movie] if self.movie else []
            if not chosen:
                self.notice = self.notice or (MV_INCOMPLETE if self.mode == "mv" else FILM_INCOMPLETE)
            elif self.mode == "soundtrack" and any(ref != self.movie for ref in requested or ()):
                self.filtered_soundtrack = True
        else:
            if not self.finalized and not self.audio and self.job and not self.notice:
                # A resumed model may finish with plain text. Recover completed audio
                # through the same account-scoped export as an explicit tool call.
                for index in range(len(self.job["ids"])):
                    result = session.execute("music", "export", {"job": self.job["id"], "index": index})
                    if result.get("error"):
                        break
            chosen = list(self.audio.values())
            if requested:
                explicit = [ref for ref in requested if ref in chosen]
                if explicit:
                    chosen = explicit
        session.check()
        self.finalized = True
        if not chosen:
            self.notice = self.notice or SONG_INCOMPLETE
        else:
            self.notice = ""
        return list(dict.fromkeys(chosen))

    def _select_external_edit(self, requested, session):
        from app.services.codex_delivery import DeliveryError

        try:
            result = media.selected_movie(
                session.browser, requested, list(self.audio.values()), self.shots, session.check,
                shot_hashes=self.shot_hashes, policy=session.policy, soundtrack=self.mode == "soundtrack",
            )
        except VideoTooLong as exc:
            self.notice = str(exc)
            return
        except (CreationError, DeliveryError, OSError, ValueError, KeyError, TypeError):
            logger.warning("Could not validate selected video", exc_info=True)
            return
        if result is None:
            return
        session.check()
        movie, track, video = result
        self.movie = movie
        try:
            media.save_movie_project(
                session.browser, session.store, session.account, session.scope, track, video
            )
        except Exception:
            logger.warning("Could not index verified video for future edits", exc_info=True)

    def check_clips(self, attachments, session):
        # A standalone video can also be a local montage of several exported shots.
        if self.mode or not self.shots:
            return attachments
        for item in attachments:
            path = Path(item["path"])
            if path.suffix.lower() in {".mp4", ".mov", ".avi", ".mkv", ".webm"}:
                try:
                    session.policy.check_length(media.inspect(path, session.check)["duration"])
                except CreationError as exc:
                    self.notice = str(exc)
                    return []
        return attachments

    def reply(self, text, structured):
        if (not self.mode and not self.notice) or self.waiting:
            return text
        if self.notice:
            message = self.notice
        elif self.mode == "soundtrack" and (self.filtered_soundtrack or SONG_LINK.search(text)):
            message = "成片已合成，配乐已混入视频。"
        elif SONG_LINK.search(text):
            message = "MV 已合成。" if self.mode == "mv" else "歌曲已准备好。"
        else:
            return text
        if structured:
            return json.dumps({"status": "answered", "messages": [message]}, ensure_ascii=False)
        return message
