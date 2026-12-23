"""Associate a live WeChat text with its sender's next image, before chat queues."""
from concurrent.futures import Future, TimeoutError
import time


ARRIVAL_WINDOW_SECONDS = 2.0
TOTAL_WAIT_SECONDS = 5.0
_IMAGE_HINTS = ("看下", "看一下", "这张", "如图", "帮我看", "帮看", "图片", "图里", "图中", "截图", "这幅")


def expects_image(message):
    text = (message or "").strip()
    return text.endswith(("：", ":", "…", "...", "，", ",")) or (
        len(text) <= 40 and (
            any(hint in text for hint in _IMAGE_HINTS)
            or text.rstrip("？?！!。").endswith(("这个", "这个呢", "这个是什么", "这个怎么样", "这个怎么弄"))
        )
    )


class FollowingImageWindow:
    def __init__(self, received_at):
        self.received_at = received_at
        now = time.time()
        self.deadline = time.monotonic() + min(ARRIVAL_WINDOW_SECONDS, received_at + ARRIVAL_WINDOW_SECONDS - now)
        self.arrival = Future()
        self.image_sequence = None
        self.archive_id = Future()

    @property
    def read_deadline(self):
        return self.deadline + (TOTAL_WAIT_SECONDS - ARRIVAL_WINDOW_SECONDS)

    def candidate(self):
        """Stop early on another message; an arrived image only needs its archive ID."""
        try:
            if self.arrival.result(timeout=max(0, self.deadline - time.monotonic())):
                return self.archive_id.result(timeout=max(0, self.read_deadline - time.monotonic()))
        except TimeoutError:
            pass
        return None


class FollowingImages:
    """Called under the EventBus ingress lock, in the same order as chat sequences."""
    def __init__(self):
        self.pending = {}

    def observe(self, event):
        data = event.data
        if event.source != "wx_bot_internal" or not data.get("archive_source") or data.get("history_recovered"):
            return
        now = time.monotonic()
        self.pending = {key: slot for key, slot in self.pending.items() if slot.deadline >= now}
        sender = data.get("sender_id") or data.get("sender")
        if not sender:
            return
        key = (data["archive_source"], data["chat_name"], bool(data.get("sender_id")), sender)
        kind = data.get("message_type")
        received = float(data.get("received_at") or data.get("timestamp") or event.timestamp)
        previous = self.pending.pop(key, None)
        if previous:
            matched = kind == "image" and 0 <= received - previous.received_at <= ARRIVAL_WINDOW_SECONDS
            if matched:
                previous.image_sequence = data.get("_chat_seq")
                event.context["following_image"] = previous
            previous.arrival.set_result(matched)
        if (kind == "text" and not data.get("quote_content") and not data.get("is_tickle")
                and not data.get("has_quote_file") and expects_image(data.get("message"))):
            slot = FollowingImageWindow(received)
            if slot.deadline >= now:
                self.pending[key] = event.context["following_image"] = slot
