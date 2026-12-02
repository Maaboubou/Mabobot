"""Shared handling of Bilibili video page numbers."""

from urllib.parse import parse_qs, urlsplit


def bilibili_page_number(url: str) -> int | None:
    """Return the selected positive page number, if supplied."""
    try:
        page = parse_qs(urlsplit(url).query, keep_blank_values=True).get("p", [""])[-1]
        if page.isascii() and page.isdecimal():
            return int(page) or None
    except ValueError:
        pass
    return None


def bilibili_page_metadata(data: dict, page: int) -> dict:
    """Return the metadata for a one-based page from the video view API."""
    pages = data.get("pages")
    if isinstance(pages, list) and 1 <= page <= len(pages):
        entry = pages[page - 1]
        if isinstance(entry, dict):
            return entry
    return {}
