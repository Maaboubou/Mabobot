"""yt-dlp entry point for Bilibili downloads with per-stream CDN fallback."""

from __future__ import annotations

import sys
from urllib.parse import urlsplit

import yt_dlp
from yt_dlp.extractor.bilibili import BiliBiliIE as UpstreamBiliBiliIE
from yt_dlp.networking.exceptions import RequestError
from yt_dlp.utils import ContentTooShortError, DownloadError


class BiliBiliIE(UpstreamBiliBiliIE):
    def extract_formats(self, play_info):
        formats = super().extract_formats(play_info)
        dash = play_info.get("dash") or {}
        tracks = [
            *(dash.get("video") or []),
            *(dash.get("audio") or []),
            *((dash.get("dolby") or {}).get("audio") or []),
            (dash.get("flac") or {}).get("audio"),
        ]
        progressive = play_info.get("durl") or []
        if len(progressive) == 1:
            tracks.extend(progressive)

        by_primary = {}
        for track in tracks:
            if not isinstance(track, dict):
                continue
            primary = track.get("baseUrl") or track.get("base_url") or track.get("url")
            backups = track.get("backupUrl") or track.get("backup_url")
            if not primary or not isinstance(backups, list):
                continue
            candidates = by_primary.setdefault(primary, {})
            for url in backups:
                if isinstance(url, str) and url != primary and url.startswith(("https://", "http://")):
                    candidates[url] = None

        for fmt in formats:
            candidates = by_primary.get(fmt.get("url"))
            if candidates:
                fmt["bilibili_backup_urls"] = list(candidates)
        return formats


class BilibiliYoutubeDL(yt_dlp.YoutubeDL):
    def add_info_extractor(self, ie):
        if isinstance(ie, type) and ie.ie_key() == BiliBiliIE.ie_key():
            ie = BiliBiliIE()
        super().add_info_extractor(ie)

    def dl(self, name, info, subtitle=False, test=False):
        backups = info.get("bilibili_backup_urls")
        if not backups or subtitle or info.get("requested_formats") or name == "-":
            return super().dl(name, info, subtitle, test)

        # yt-dlp calls dl separately for each HTTP DASH track, before merging.
        # Retry only this track and keep the original signed CDN URLs intact.
        for index, url in enumerate((info["url"], *backups)):
            if index:
                self.to_screen(f"[bilibili] Trying backup CDN {urlsplit(url).hostname}")
            try:
                return super().dl(name, {**info, "url": url}, subtitle, test)
            except (RequestError, ContentTooShortError, DownloadError):
                if index == len(backups):
                    raise


if __name__ == "__main__":
    # Keep the existing yt-dlp CLI and postprocessors in this downloader process.
    yt_dlp.YoutubeDL = BilibiliYoutubeDL
    yt_dlp.main([
        "--abort-on-error", "--socket-timeout", "8", "--retries", "1",
        "--no-continue", *sys.argv[1:],
    ])
