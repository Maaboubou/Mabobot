"""Conservative sender matching on the visible avatar pixels of a chat row."""

from collections import Counter, OrderedDict
import hashlib
import threading
import time


class AvatarSenderCache:
    def __init__(self, capacity=256, ttl=600.0, clock=time.monotonic):
        self.capacity = capacity
        self.ttl = ttl
        self.clock = clock
        self._entries = OrderedDict()
        self._lock = threading.Lock()

    def remember(self, chat, direction, pixels, sender, label=None):
        if not chat or not pixels or not sender:
            return
        key = (chat, direction, pixels)
        now = self.clock()
        with self._lock:
            old = self._entries.get(key)
            if old and old[0] > now and old[1] != sender:
                sender = None  # identical fingerprints observed for multiple names
            self._entries[key] = (now + self.ttl, sender, label)
            self._entries.move_to_end(key)
            while len(self._entries) > self.capacity:
                self._entries.popitem(last=False)

    def lookup(self, chat, direction, pixels, label=None):
        if not pixels:
            return None
        key = (chat, direction, pixels)
        with self._lock:
            now = self.clock()
            entry = self._entries.get(key)
            if not entry or entry[0] <= now or not entry[1] or entry[2] != label:
                return None
            for (name, side, other), (expiry, sender, _) in self._entries.items():
                if (name, side) != (chat, direction) or expiry <= now or sender == entry[1]:
                    continue
                if sum(abs(a - b) for a, b in zip(pixels, other)) <= 6 * len(pixels):
                    return None
            self._entries.move_to_end(key)
            return entry[1]


def confirmed_group_rows(previous, current, directions):
    """Reuse a direction only for unique runtime IDs in an unchanged row run."""
    old_indices = {token: index for index, token in enumerate(previous)}
    previous_ids = Counter(token[0] for token in previous)
    current_ids = Counter(token[0] for token in current)
    old_tokens = {token[0]: token for token in previous}
    if any(token[0] in old_tokens and token != old_tokens[token[0]] for token in current):
        return {}
    old_names = Counter(token[1] for token in previous)
    live_names = Counter(token[1] for token in current)

    def old_index(token):
        runtime_id = token[0]
        if (not runtime_id or runtime_id.startswith("rect:")
                or previous_ids[runtime_id] != 1 or current_ids[runtime_id] != 1
                or old_names[token[1]] != 1 or live_names[token[1]] != 1):
            return None
        return old_indices.get(token)

    indices = [old_index(token) for token in current]
    result = {}
    for index, (token, old) in enumerate(zip(current, indices)):
        if old is None or token not in directions:
            continue
        adjacent = ((index > 0 and indices[index - 1] == old - 1)
                    or (index + 1 < len(indices) and indices[index + 1] == old + 1))
        if adjacent:
            result[token] = directions[token]
    return result


def avatar_evidence(image, centers, radius):
    """Accept one detailed, textured avatar opposite a flat background patch."""
    from PIL import ImageStat

    patches = []
    for x, y in centers:
        if min(x, y, image.width - x, image.height - y) < radius:
            return None
        patch = image.crop((x-radius, y-radius, x+radius, y+radius)).convert("RGB")
        patches.append((patch, max(ImageStat.Stat(patch).stddev)))
    for index, direction in enumerate(("friend", "self")):
        patch, deviation = patches[index]
        if deviation < 22 or patches[1-index][1] > 3:
            continue
        small = patch.resize((12, 12))
        if len(small.getcolors(144)) < 24:
            continue
        # Reject smooth gradients and defocused crops.
        detail = small.convert("L")
        a = detail.crop((0, 0, 11, 11))
        b = detail.crop((1, 1, 12, 12))
        if sum(abs(x-y) for x, y in zip(a.tobytes(), b.tobytes())) < 14 * 121:
            continue
        return direction, small.tobytes()
    return None


def group_label_stamp(row, avatar_x, scale):
    """Corroborate an incoming avatar with the rendered name above its bubble.

    A new member can use a previously seen avatar. Reject blank, clipped, or
    multi-line bands so a cache hit also requires the same complete glyphs.
    """
    left = avatar_x + round(23 * scale)
    right = row.width - left
    if right <= left:
        return None
    band = row.crop((left, 0, right, round(29 * scale))).convert("L")
    background = band.getpixel((0, 0))
    ink = band.point(lambda value: 255 if abs(value - background) >= 24 else 0)
    bounds = ink.getbbox()
    if bounds is None:
        return None
    x, y, end_x, end_y = bounds
    if (x == 0 or y == 0 or end_x == ink.width or end_y == ink.height
            or not 5 * scale <= end_y-y <= 20 * scale):
        return None
    return hashlib.blake2s(ink.crop(bounds).tobytes(), digest_size=12).digest()
