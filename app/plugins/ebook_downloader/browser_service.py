from __future__ import annotations

import logging
import re
import time
import uuid
import zipfile
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote, urljoin

from app.services.shared_chrome import get_shared_chrome_operation_lock

from .models import BookCandidate, compact_text, normalize_doi, normalize_isbn


logger = logging.getLogger(__name__)
BASE_URL = "https://zh.zlib.li/"


class EbookBrowserError(RuntimeError):
    pass


class EbookBrowserService:
    def __init__(self, *, temp_root: Path, page_timeout: int = 20, download_timeout: int = 120, max_file_mb: int = 100):
        self.temp_root = Path(temp_root)
        self.page_timeout = max(5, int(page_timeout))
        self.download_timeout = max(10, int(download_timeout))
        self.max_file_bytes = max(1, int(max_file_mb)) * 1024 * 1024
        self.operation_lock = get_shared_chrome_operation_lock()

    @staticmethod
    def _float(value: Any) -> float:
        try:
            return float(str(value or "0").strip())
        except (TypeError, ValueError):
            return 0.0

    @classmethod
    def _candidate(cls, card: dict) -> BookCandidate:
        author_text = card["author"]
        authors = tuple(part.strip() for part in re.split(r"[;；\r\n]+", author_text) if part.strip())
        return BookCandidate(
            source_id=str(card.get("id") or card.get("href") or "").strip(),
            title=card["title"],
            authors=authors,
            language=str(card.get("language") or "").strip(),
            extension=str(card.get("extension") or "").strip(),
            year=str(card.get("year") or "").strip(),
            publisher=str(card.get("publisher") or "").strip(),
            isbn=str(card.get("isbn") or "").strip(),
            doi=str(card.get("doi") or "").strip(),
            href=str(card.get("href") or "").strip(),
            download_href=str(card.get("download") or "").strip(),
            filesize=str(card.get("filesize") or "").strip(),
            quality=cls._float(card.get("quality")),
            rating=cls._float(card.get("rating")),
        )

    def _attach_driver(self):
        from app.services.shared_chrome_runtime import get_shared_chrome_runtime

        runtime = get_shared_chrome_runtime(
            logger=logger,
            page_load_timeout=self.page_timeout,
        )
        try:
            return runtime.connect_driver()
        except RuntimeError as exc:
            raise EbookBrowserError(
                "共享 Chrome 启动或连接失败，已尝试自动恢复，请检查摘要插件的浏览器配置和浏览器日志"
            ) from exc

    @staticmethod
    def _stop_driver_service(driver: Any) -> None:
        from app.services.shared_chrome_runtime import stop_shared_driver_service

        try:
            stop_shared_driver_service(driver)
        except Exception:
            logger.debug("停止临时 ChromeDriver 服务失败", exc_info=True)

    def _open_worker_tab(self, driver: Any) -> tuple[str | None, str]:
        original = driver.current_window_handle if driver.window_handles else None
        before = set(driver.window_handles)
        driver.execute_script("window.open('about:blank', '_blank');")
        deadline = time.monotonic() + 5
        worker = ""
        while time.monotonic() < deadline:
            additions = [handle for handle in driver.window_handles if handle not in before]
            if additions:
                worker = additions[-1]
                break
            time.sleep(0.1)
        if not worker:
            raise EbookBrowserError("无法创建电子书工作标签页")
        driver.switch_to.window(worker)
        return original, worker

    @staticmethod
    def _close_worker_tab(driver: Any, original: str | None, worker: str) -> None:
        try:
            if worker in driver.window_handles:
                driver.switch_to.window(worker)
                driver.close()
        except Exception:
            logger.debug("关闭电子书工作标签页失败", exc_info=True)
        try:
            handles = driver.window_handles
            if original and original in handles:
                driver.switch_to.window(original)
            elif handles:
                driver.switch_to.window(handles[0])
        except Exception:
            logger.debug("恢复共享 Chrome 原标签页失败", exc_info=True)

    def search(
        self,
        queries: Iterable[str],
        *,
        max_per_query: int = 50,
        expected_isbn: str = "",
        expected_doi: str = "",
    ) -> list[BookCandidate]:
        results: list[BookCandidate] = []
        seen: set[str] = set()
        with self.operation_lock:
            driver = self._attach_driver()
            original: str | None = None
            worker = ""
            try:
                driver.set_page_load_timeout(self.page_timeout)
                original, worker = self._open_worker_tab(driver)
                for query in tuple(dict.fromkeys(str(item).strip() for item in queries if str(item).strip()))[:4]:
                    driver.get(urljoin(BASE_URL, f"s/{quote(query, safe='')}"))
                    deadline = time.monotonic() + self.page_timeout
                    started = time.monotonic()
                    cards = []
                    while time.monotonic() < deadline:
                        snapshot = driver.execute_script("""
                            const cards = Array.from(document.querySelectorAll('z-bookcard'))
                                .slice(0, arguments[0]).map(card => {
                                    const slot = name => {
                                        const node = card.querySelector('[slot="' + name + '"]');
                                        return (node?.innerText || node?.textContent || '').trim();
                                    };
                                    const fields = Object.fromEntries(Array.from(card.attributes, a => [a.name, a.value]));
                                    return {...fields, title: slot('title'), author: slot('author')};
                                });
                            return {cards, ready: document.readyState === 'complete'};
                        """, max(1, int(max_per_query)))
                        cards = snapshot["cards"]
                        if cards or (snapshot["ready"] and time.monotonic() - started >= 1.5):
                            break
                        time.sleep(0.25)
                    for card in cards:
                        candidate = self._candidate(card)
                        key = candidate.source_id or candidate.href or f"{candidate.title}|{candidate.authors}|{candidate.extension}"
                        if candidate.title and key not in seen:
                            seen.add(key)
                            results.append(candidate)
                if expected_isbn or expected_doi:
                    results = self._verify_expected_identifiers(
                        driver,
                        results,
                        expected_isbn=expected_isbn,
                        expected_doi=expected_doi,
                    )
            finally:
                if worker:
                    self._close_worker_tab(driver, original, worker)
                self._stop_driver_service(driver)
        return results

    def _verify_expected_identifiers(
        self,
        driver: Any,
        candidates: list[BookCandidate],
        *,
        expected_isbn: str,
        expected_doi: str,
    ) -> list[BookCandidate]:
        """Confirm an identifier from detail-page text before granting exact-match confidence."""
        from selenium.webdriver.common.by import By

        isbn = normalize_isbn(expected_isbn)
        doi = normalize_doi(expected_doi)
        expected_isbn_text = compact_text(isbn)
        expected_doi_text = compact_text(doi)
        verified: list[BookCandidate] = []
        for index, candidate in enumerate(candidates):
            if index >= 12 or not candidate.href:
                verified.extend(candidates[index:])
                break
            try:
                driver.get(urljoin(BASE_URL, candidate.href))
                body_text = str(driver.find_element(By.TAG_NAME, "body").text or "")
                compact_body = compact_text(body_text)
                verified.append(
                    replace(
                        candidate,
                        isbn=isbn if expected_isbn_text and expected_isbn_text in compact_body else candidate.isbn,
                        doi=doi if expected_doi_text and expected_doi_text in compact_body else candidate.doi,
                    )
                )
                if (expected_isbn_text and expected_isbn_text in compact_body) or (
                    expected_doi_text and expected_doi_text in compact_body
                ):
                    verified.extend(candidates[index + 1 :])
                    break
            except Exception:
                logger.debug("详情页标识符复核失败: %s", candidate.href, exc_info=True)
                verified.append(candidate)
        return verified

    def download(self, candidate: BookCandidate) -> Path:
        from selenium.webdriver.common.by import By

        destination = self.temp_root / "downloads" / uuid.uuid4().hex
        destination.mkdir(parents=True, exist_ok=True)
        with ExitStack() as browser:
            browser.enter_context(self.operation_lock)
            driver = self._attach_driver()
            browser.callback(self._stop_driver_service, driver)
            driver.set_page_load_timeout(self.page_timeout)
            original, worker = self._open_worker_tab(driver)
            browser.callback(self._close_worker_tab, driver, original, worker)
            browser.callback(self._reset_download_behavior, driver)
            driver.execute_cdp_cmd(
                "Browser.setDownloadBehavior",
                {"behavior": "allow", "downloadPath": str(destination.resolve()), "eventsEnabled": True},
            )
            detail_url = urljoin(BASE_URL, candidate.href)
            driver.get(detail_url)
            links = driver.find_elements(By.CSS_SELECTOR, "a[href*='/dl/']")
            download_url = ""
            for link in links:
                href = str(link.get_attribute("href") or "")
                if href:
                    download_url = href
                    break
            if not download_url:
                download_url = urljoin(BASE_URL, candidate.download_href)
            if not download_url:
                raise EbookBrowserError("详情页没有可用下载链接")
            driver.execute_script("window.location.assign(arguments[0]);", download_url)
            path = self._wait_for_download(destination, browser.close)
        return self._validate_file(path, candidate.normalized_format)

    @staticmethod
    def _reset_download_behavior(driver):
        try:
            driver.execute_cdp_cmd("Browser.setDownloadBehavior", {"behavior": "default"})
        except Exception:
            logger.warning("恢复共享浏览器下载目录失败", exc_info=True)

    def _wait_for_download(self, destination: Path, release_browser) -> Path:
        deadline = time.monotonic() + self.download_timeout
        last_sizes: dict[Path, int] = {}
        stable_counts: dict[Path, int] = {}
        while time.monotonic() < deadline:
            partial = list(destination.glob("*.crdownload"))
            files = [path for path in destination.iterdir() if path.is_file() and path.suffix != ".crdownload"]
            # Once Chrome has selected this private destination, it no longer
            # needs the global download setting or the temporary tab.
            if release_browser and (partial or files):
                release_browser()
                release_browser = None
            for path in files:
                size = path.stat().st_size
                if size > self.max_file_bytes:
                    raise EbookBrowserError("下载文件超过大小上限")
                stable_counts[path] = stable_counts.get(path, 0) + 1 if last_sizes.get(path) == size else 0
                last_sizes[path] = size
                if size > 0 and stable_counts[path] >= 2 and not partial:
                    return path
            time.sleep(0.5)
        raise EbookBrowserError("电子书下载超时")

    @staticmethod
    def _validate_file(path: Path, expected_format: str) -> Path:
        if not path.exists() or path.stat().st_size <= 0:
            raise EbookBrowserError("下载文件为空")
        with path.open("rb") as stream:
            head = stream.read(256)
        suffix = path.suffix.casefold().lstrip(".")
        actual = ""
        if head.startswith(b"%PDF-"):
            actual = "pdf"
        elif head.startswith(b"PK"):
            try:
                with zipfile.ZipFile(path) as archive:
                    names = set(archive.namelist())
                    if "META-INF/container.xml" in names or "mimetype" in names:
                        actual = "epub"
            except zipfile.BadZipFile:
                pass
        elif b"BOOKMOBI" in head:
            actual = "azw3" if suffix == "azw3" or (suffix != "mobi" and expected_format == "azw3") else "mobi"
        if not actual:
            raise EbookBrowserError("下载内容不是受支持的电子书文件")
        return path if suffix == actual else path.rename(path.with_suffix("." + actual))
