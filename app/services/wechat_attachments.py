"""Freeze final files, verify the delivery manifest and convert WeChat media."""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from pathlib import Path
import tempfile

from app.services.wechat_photos import normalize_wechat_photo
from app.services.wechat_video_compat import VIDEO_SUFFIXES, prepare_wechat_video

MAX_FILE_BYTES = 256 * 1024 * 1024


@dataclass(frozen=True)
class PreparedAttachment:
    original_path: Path
    snapshot: Path
    digest: str
    send_path: Path
    is_photo: bool


def snapshot_file(source: Path, destination: Path) -> str:
    if source.is_symlink() or not source.is_file():
        raise ValueError("附件不是有效文件，暂不发送。")
    digest, size = hashlib.sha256(), 0
    with source.open("rb") as incoming, destination.open("xb") as outgoing:
        for chunk in iter(lambda: incoming.read(64 * 1024), b""):
            size += len(chunk)
            if size > MAX_FILE_BYTES:
                raise ValueError("附件超出微信发送大小限制。")
            digest.update(chunk)
            outgoing.write(chunk)
    if not size:
        raise ValueError("附件为空，暂不发送。")
    return digest.hexdigest()


@contextmanager
def prepare_attachments(paths: list[str], *, manifests=None):
    with tempfile.TemporaryDirectory(prefix="mabobot_delivery_") as directory:
        snapshots = []
        for index, raw in enumerate(paths):
            source = Path(raw)
            folder = Path(directory) / str(index)
            folder.mkdir()
            snapshot = folder / source.name
            digest = snapshot_file(source, snapshot)
            if manifests is not None and (snapshot.stat().st_size, digest) != manifests[str(source)]:
                raise ValueError("附件与交付清单不符，暂不发送。")
            snapshots.append((source, snapshot, digest))
        prepared = []
        for source, snapshot, digest in snapshots:
            destination = snapshot.parent / "photo" / snapshot.with_suffix(".png").name
            photo = normalize_wechat_photo(snapshot, destination)
            send_path = photo or snapshot
            if snapshot.suffix.lower() in VIDEO_SUFFIXES:
                send_path = prepare_wechat_video(snapshot, snapshot.parent / "video").path
            prepared.append(PreparedAttachment(source, snapshot, digest, send_path, photo is not None))
        yield prepared
