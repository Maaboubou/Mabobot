"""Validate still photos by their contents and prepare WeChat-compatible files."""

from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image


MIN_MERGE_PHOTOS = 3
MAX_PHOTO_BYTES = 50 * 1024 * 1024
PHOTO_FORMATS = {"PNG", "JPEG", "WEBP", "BMP", "GIF", "TIFF"}


def normalize_wechat_photo(source: Path, destination: Path) -> Path | None:
    """Keep valid PNG/JPEG bytes, convert other still photos, or return None."""
    try:
        if not 0 < source.stat().st_size <= MAX_PHOTO_BYTES:
            return None
        with Image.open(source) as image:
            kind = image.format
            if (kind not in PHOTO_FORMATS or getattr(image, "n_frames", 1) != 1
                    or image.width * image.height > 40_000_000):
                return None
            image.verify()
        with Image.open(source) as image:
            image.load()
            if (kind == "PNG" and source.suffix.lower() == ".png"
                    or kind == "JPEG" and source.suffix.lower() in {".jpg", ".jpeg"}):
                return source
            destination.parent.mkdir(parents=True, exist_ok=True)
            if image.mode in {"1", "L", "LA", "P", "RGB", "RGBA", "I", "I;16"}:
                image.save(destination, format="PNG")
            else:
                with image.convert("RGB") as converted:
                    converted.save(destination, format="PNG")
        return destination
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


def send_task_photos(wx, chat_name, paths):
    """Send a generated file batch, requiring merge for three or more photos."""
    with TemporaryDirectory(prefix="mabobot_task_photos_") as directory:
        prepared = []
        for index, raw in enumerate(paths):
            path = Path(raw)
            photo = normalize_wechat_photo(path, Path(directory) / str(index) / path.with_suffix(".png").name)
            prepared.append((str(photo or path), photo is not None))
        photos = [path for path, is_photo in prepared if is_photo]
        merge = merge_pending = len(photos) >= MIN_MERGE_PHOTOS
        if not merge and len(photos) == len(prepared):
            return wx.send_files(chat_name, photos)
        for path, is_photo in prepared:
            if not merge or not is_photo:
                if not wx.send_files(chat_name, [path]):
                    return False
            elif merge_pending:
                merge_pending = False
                if not wx.send_files(chat_name, photos, require_photo_merge=True):
                    return False
        return True
