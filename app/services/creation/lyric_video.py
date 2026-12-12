"""Local WeChat lyric video. The only moving parts are text and the playhead."""

import os
from pathlib import Path
import tempfile
import unicodedata

from . import media
from .store import CreationError

_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 1280
PlayResY: 720
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.601

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Song,{font},48,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,4,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def _text(value):
    # No user-provided ASS overrides, escape sequences or event separators.
    return " ".join(value.split()).translate(str.maketrans("\\{}", "＼（）"))


def _wrap(text, width):
    """Fit CJK and Latin text, preferring breaks between words."""
    rows = []
    while text:
        count = space = 0
        for i, char in enumerate(text):
            count += 2 if unicodedata.east_asian_width(char) in "WFA" else 1
            if char.isspace():
                space = i
            if count > width:
                cut = space if space > i // 2 else i
                rows.append(text[:cut].rstrip())
                text = text[cut:].lstrip()
                break
        else:
            rows.append(text)
            break
    return rows


def _clock(seconds):
    tick = round(seconds * 100)
    return f"{tick // 360000}:{tick // 6000 % 60:02}:{tick // 100 % 60:02}.{tick % 100:02}"


def _script(title, cues, total, synced):
    font = "Microsoft YaHei" if os.name == "nt" else "WenQuanYi Zen Hei"
    output = [_HEADER.format(font=font)]

    def add(start, end, tags, text):
        if round(start * 100) < round(end * 100):
            output.append(f"Dialogue: 0,{_clock(start)},{_clock(end)},Song,,0,0,0,,{{{tags}}}{text}\n")

    gold = "&HA5D9FF&"
    # A small waveform, song title and progress line sit on the darker part of the cover.
    for i, size in enumerate((9, 22, 34, 16, 26, 11)):
        add(
            0,
            total,
            rf"\an7\pos({66 + 9 * i},{471 - size // 2})\c{gold}\p1",
            f"m 0 0 l 5 0 5 {size} 0 {size}",
        )
    add(0, total, rf"\pos(133,470)\fs23\b1\fsp3\c{gold}", "NOW PLAYING")
    label = _text(title)
    title_lines = _wrap(label, 16)
    if len(title_lines) > 2:
        title_lines = [title_lines[0], title_lines[1][:-1] + "…"]
    size = 47
    if len(title_lines) == 1:
        size = 74 if len(_wrap(label, 12)) == 1 else 56
    add(0, total, rf"\pos(62,548)\clip(50,482,596,617)\fs{size}\b1", r"\N".join(title_lines))
    add(0, total, r"\an7\pos(66,631)\alpha&H9F&\p1", "m 0 0 l 406 0 406 4 0 4")
    add(
        0,
        total,
        rf"\an7\pos(66,631)\c{gold}\clip(66,631,66,635)\t(0,{round(total * 1000)},\clip(66,631,472,635))\p1",
        "m 0 0 l 406 0 406 4 0 4",
    )
    add(0, total, r"\pos(487,633)\fs24\b1", f"{int(total) // 60}:{int(total) % 60:02}")

    # Give wrapped lines their own vertical space so long lyrics never overlap.
    lines, positions, sizes = [], [], []
    cursor = 0
    for cue in cues:
        text = _text(cue["text"])
        size = 53
        rows = _wrap(text, 24)
        if len(rows) > 2:
            size = 41
            rows = _wrap(text, 31)
        if len(rows) > 4:
            raise CreationError("歌词行过长，请按乐句换行再制作歌词视频。")
        height = size * len(rows) + 43
        positions.append(cursor + height / 2)
        cursor += height
        sizes.append(size)
        lines.append(r"\N".join(rows))

    def appearance(i, focus, active):
        distance = abs(positions[i] - positions[focus])
        if i == focus and active and synced:
            return rf"\c{gold}\alpha&H00&\fscx100\fscy100"
        opacity = min(1, max(0, (distance - 80) / 235))
        alpha = round(55 + 200 * opacity)
        return rf"\c&HFFFFFF&\alpha&H{alpha:02X}&\fscx88\fscy88"

    def draw(begin, end, before, after, highlight, next_highlight):
        if end <= begin:
            return
        for i in range(max(0, before - 4), min(len(lines), after + 5)):
            y1 = round(360 + positions[i] - positions[before])
            y2 = round(360 + positions[i] - positions[after])
            if min(y1, y2) >= 680 or max(y1, y2) <= 40:
                continue
            tags = rf"\b1\fs{sizes[i]}\clip(600,24,1260,696)"
            tags += rf"\pos(630,{y1})" if y1 == y2 else rf"\move(630,{y1},630,{y2})"
            tags += appearance(i, before, highlight)
            if before != after or highlight != next_highlight:
                tags += rf"\t({appearance(i, after, next_highlight)})"
            add(begin, end, tags, lines[i])

    last = 0
    for i, cue in enumerate(cues):
        start = min(total, cue["start"])
        end = min(total, cue["end"])
        prior = max(0, i - 1)
        move = min(0.40, (end - start) * 0.5)
        switch = max(last, start - move * 0.55)
        finish = min(end, switch + move)
        draw(last, switch, prior, prior, False, False)
        draw(switch, finish, prior, i, False, True)
        next_time = cues[i + 1]["start"] if i + 1 < len(cues) else total
        release = max(finish, min(end, next_time - 0.22))
        draw(finish, max(finish, release - 0.14), i, i, True, True)
        draw(max(finish, release - 0.14), release, i, i, True, False)
        last = release
    draw(last, total, len(lines) - 1, len(lines) - 1, False, False)
    return "".join(output)


def render(browser, audio, title, words, cues, cover, check):
    from app.utils.video_frames import _resolve_media_tools
    from .lyrics import lyric_lines

    ffmpeg, _ = _resolve_media_tools()
    info = media.inspect(audio, check)
    total = info["duration"]
    if not 0 < total <= 240 or not any(t["codec_type"] == "audio" for t in info["streams"]):
        raise CreationError("歌词视频需要 4 分钟以内的有效歌曲。")
    rows = lyric_lines(words)
    if not rows or len(rows) > 400:
        raise CreationError("没有可用的分行歌词，已保留歌曲，请补充歌词或指定 MP3。")
    synced = bool(cues) and [c["text"] for c in cues] == rows
    if not synced:
        # No reliable times: scroll through the full text without claiming vocal sync.
        step = total / len(rows)
        cues = [dict(start=i * step, end=(i + 1) * step, text=line) for i, line in enumerate(rows)]
    if cover:
        from PIL import Image

        if cover.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise CreationError("歌词封面需要本轮静态图片。")
        with Image.open(cover, formats=["JPEG", "PNG", "WEBP"]) as picture:
            if picture.width * picture.height > 40_000_000 or picture.is_animated:
                raise CreationError("请使用 4000 万像素以内的静态封面。")
        inputs = media._input(cover)
        source = "[1:v:0]"
    else:
        picture = next((t for t in info["streams"] if t["codec_type"] == "video"), {})
        if (
            not picture.get("disposition", {}).get("attached_pic")
            or picture["width"] * picture["height"] > 40_000_000
        ):
            raise CreationError("歌曲未附可用封面，请生成一张静态封面后带 cover_ref 重试，无需重新作曲。")
        inputs = []
        source = "[0:v:0]"
    with tempfile.TemporaryDirectory(prefix="mabobot-lyric-") as tmp:
        (Path(tmp) / "song.ass").write_text(_script(title, cues, total, synced), encoding="utf-8")
        # Composite one still once. FFmpeg repeats it before animating the text.
        mix = "clip((810-X)/400,0,1)*clip((800-Y)/510,0.18,1)"
        channels = ":".join(f"{c}='{base}+({c}(X,Y)-{base})*{mix}'" for c, base in zip("rgb", (16, 20, 26)))
        graph = (
            source + "scale=810:720:force_original_aspect_ratio=increase,crop=810:720,setsar=1,"
            "pad=1280:720:0:0,format=gbrp,geq=" + channels + ",trim=end_frame=1,"
            "loop=loop=-1:size=1:start=0,settb=1/24,setpts=N,fps=24,format=yuv420p,"
            "ass=song.ass,scale=640:360:flags=lanczos:out_range=tv,setparams=range=tv[v]"
        )
        result = Path(tmp) / "song.mp4"
        media._run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-filter_complex_threads",
                "2",
                *media._input(audio),
                *inputs,
                "-filter_complex",
                graph,
                "-map",
                "[v]",
                "-map",
                "0:a:0",
                "-map_metadata",
                "-1",
                "-t",
                str(total),
                "-c:v",
                "libx264",
                "-threads",
                "4",
                "-profile:v",
                "main",
                "-pix_fmt",
                "yuv420p",
                "-color_range",
                "tv",
                "-preset",
                "veryfast",
                "-crf",
                "16",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-ac",
                "2",
                "-movflags",
                "+faststart",
                result.name,
            ],
            tmp,
            check,
            240,
        )
        final = media.inspect(result, check)
        if {t["codec_type"] for t in final["streams"] if abs(float(t.get("duration", 0)) - total) < 0.3} != {
            "audio",
            "video",
        }:
            raise CreationError("歌词视频时长校验未通过，请保留原曲。")
        ref = media.stage(browser, result, check, title=title + " - 歌词版")
    return {
        "duration": total,
        "delivery_refs": [ref],
        "subtitle_status": "local_estimate" if synced else "untimed",
        "subtitle_lines": len(cues),
    }
