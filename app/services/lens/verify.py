"""Compare a Lens input with images on an opened public source page."""

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from app.services.codex_browser_proxy import PinnedPublicProxy


_MAX_IMAGES = 40
_MAX_BYTES = 2 * 1024 * 1024


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _features(data):
    import cv2
    import numpy
    from PIL import Image

    with Image.open(BytesIO(data)) as image:
        if image.width * image.height > 20_000_000 or min(image.size) < 160:
            return (), None, image.size
        image.thumbnail((1300, 1300))
        points, descriptors = cv2.SIFT_create(nfeatures=1500).detectAndCompute(numpy.asarray(image.convert("L")), None)
        return points, descriptors, image.size


def _compare(reference, data):
    import cv2
    import numpy

    source_points, source_descriptors, source_size = reference
    points, descriptors, _ = _features(data)
    if descriptors is None or len(descriptors) < 2:
        return 0
    matches = cv2.BFMatcher().knnMatch(source_descriptors, descriptors, k=2)
    good = [first for first, second in matches if first.distance < 0.7 * second.distance]
    if len(good) < 30:
        return 0
    source = numpy.float32([source_points[match.queryIdx].pt for match in good])
    target = numpy.float32([points[match.trainIdx].pt for match in good])
    _, mask = cv2.findHomography(source, target, cv2.RANSAC, 5)
    if mask is None:
        return 0
    inliers = source[mask.ravel().astype(bool)]
    if len(inliers) < max(30, len(good) * 0.5):
        return 0
    # Require the matched features to cover a substantial part of the crop,
    # so a shared watermark or logo alone won't confirm the whole image.
    if cv2.contourArea(cv2.convexHull(inliers)) < source_size[0] * source_size[1] * 0.15:
        return 0
    return len(inliers)


def verify_page_image(page, reference_bytes, guard, cancelled=None):
    reference = _features(reference_bytes)
    if reference[1] is None:
        return {"status": "no_comparable_reference"}
    # Prefer the reader's real lazy-load URLs to placeholders. Keep the order
    # inside each group so sequential gallery pages stay together.
    sources = page.locator("img").evaluate_all("""(images, limit) => {
        const lazy = images.map(img => img.dataset.src || img.dataset.original).filter(Boolean);
        const rendered = images.map(img => img.currentSrc || img.src).filter(Boolean);
        return [...new Set([...lazy, ...rendered])]
            .map(src => { try { return new URL(src, document.baseURI).href; } catch { return ""; } })
            .filter(src => src.startsWith("http")).slice(0, limit);
    }""", _MAX_IMAGES)
    deadline = time.monotonic() + 25
    page_url = urlsplit(page.url)
    referer = f"{page_url.scheme}://{page_url.netloc}/"
    with PinnedPublicProxy(guard.resolve_public_endpoint) as proxy:
        proxy_url = proxy.playwright_settings["server"]

        def examine(url):
            if (cancelled and cancelled()) or time.monotonic() >= deadline:
                return None
            try:
                guard.validate_public_url(url)
                # This is an evidence read. No credentials or cookies and no
                # files are saved for delivery.
                opener = build_opener(ProxyHandler({"http": proxy_url, "https": proxy_url}), _NoRedirect())
                request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": referer})
                with opener.open(request, timeout=min(5, max(0.1, deadline - time.monotonic()))) as response:
                    if response.headers.get_content_maintype() != "image":
                        return None
                    data = bytearray()
                    while time.monotonic() < deadline and not (cancelled and cancelled()):
                        chunk = response.read1(65536)
                        if not chunk:
                            return (_compare(reference, data), url) if data else None
                        data.extend(chunk)
                        if len(data) > _MAX_BYTES:
                            return None
            except Exception:
                # Individual blocked, missing or invalid resources are not
                # evidence that the image is absent from the page.
                return None
            return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = [result for result in pool.map(examine, sources) if result is not None]
    best = max(results, default=(0, ""))
    answer = {"status": "matched" if best[0] else "unconfirmed", "images_checked": len(results)}
    if best[0]:
        answer["matched_image_url"] = best[1]
        answer["matching_features"] = best[0]
    return answer
