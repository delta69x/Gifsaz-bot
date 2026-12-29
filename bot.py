#!/usr/bin/env python3
"""Telegram GIF editor bot.

Flow:
  1. User sends a GIF (Telegram animation / .gif or .mp4 document),
     optionally with the caption as the text.
  2. If there is no caption, the bot asks for the text.
  3. The bot replies with inline ("glass") buttons:
       Font:  [IRANSans ✓]            (more fonts can be added in FONTS)
       Size:  [25%] [50% ✓] [75%]
              [✅ Confirm]
  4. Confirm renders the text at the bottom of every frame and
     sends the finished GIF back.

The bot token never lives in this file. It is held in Muse's Secure
Vault as the custom.telegram connection and swapped in on requests to
api.telegram.org (see dynamic_credentials).
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageSequence

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
try:
    from dynamic_credentials import dynamic_credential_entry  # noqa: E402
except ImportError:  # external host: token comes from BOT_TOKEN instead
    dynamic_credential_entry = None

BASE = Path(__file__).resolve().parent
WORK = BASE / "work"
WORK.mkdir(exist_ok=True)
# On Railway, point STATE_PATH at a mounted volume (e.g. /data/state.json)
# so sessions and the update offset survive redeploys.
STATE_FILE = Path(os.environ.get("STATE_PATH", BASE / "state.json"))
CREDENTIAL = "custom.telegram"
ALLOWED_HOSTS = ["api.telegram.org"]

# Add more fonts here later: id -> ((en label, fa label), font file).
# The bundled font is Vazirmatn Bold (OFL, Persian + Latin), so the
# button says Vazirmatn — it is not IRANSans (commercial).
# id -> ((English label, Persian label), font file, variation weight)
FONTS = {
    "vazirmatn": (("Vazirmatn", "وزیرمتن"),
                  BASE / "fonts" / "Vazirmatn-Bold.ttf", None),
    "parastoo": (("Parastoo", "پرستو"),
                 BASE / "fonts" / "Parastoo.ttf", 700),
}
DEFAULT_FONT = "vazirmatn"
SIZES = (25, 40, 50, 60, 75)
DEFAULT_SIZE = 50

# Bot UI language, chosen by each user on /start (فارسی or English).
STRINGS = {
    "en": {
        "welcome": "Send me a GIF or a photo and I'll write your text on the bottom "
                   "of it.\nYou can send the GIF with a caption, or send "
                   "the GIF first and the text after it.",
        "please_gif": "Please send a GIF or a photo.",
        "got_gif": "Got it 👍 Send me the text to write on the bottom "
                   "of it, or tap Confirm to get the GIF as-is.",
        "send_gif_first": "Send me a GIF first 🙂",
        "expired": "That GIF expired — send it again.",
        "error": "Something went wrong making that GIF. Tap Confirm "
                 "to try again, or send a new GIF.",
        "confirm": "✅ Confirm",
        "color": "Color",
        "bw": "Black & White",
        "options": "Text: {text}\nFont: {font}   Size: {size}%\n"
                   "Pick a font and size, then tap Confirm.",
    },
    "fa": {
        "welcome": "یه گیف یا عکس بفرست تا متنت رو پایینش بنویسم.\n"
                   "می‌تونی گیف رو با کپشن بفرستی، یا اول گیف رو بفرستی "
                   "و بعدش متن رو.",
        "please_gif": "لطفاً یه گیف یا عکس بفرست.",
        "got_gif": "گرفتم 👍 متنی رو که می‌خوای پایینش نوشته بشه بفرست، "
                   "یا «تایید» رو بزن تا خود گیف رو بگیری.",
        "send_gif_first": "اول یه گیف بفرست 🙂",
        "expired": "این گیف منقضی شده — دوباره بفرستش.",
        "error": "یه مشکلی پیش اومد و گیف ساخته نشد. دوباره «تایید» "
                 "رو بزن یا یه گیف جدید بفرست.",
        "confirm": "✅ تایید",
        "color": "رنگی",
        "bw": "سیاه‌وسفید",
        "options": "متن: {text}\nفونت: {font}   اندازه: {size}٪\n"
                   "فونت و اندازه رو انتخاب کن و بعد «تایید» رو بزن.",
    },
}


def t(lang: str, key: str) -> str:
    return STRINGS.get(lang, STRINGS["en"])[key]

MAX_WIDTH = 640          # downscale wider GIFs to keep files sendable
MAX_FRAMES = 300
MAX_SECONDS = 15


# ---------------------------------------------------------------- Telegram API
def _surrogate() -> str:
    # On an external host there is no Secure Vault, so the token comes
    # from the BOT_TOKEN environment variable set in the host's panel.
    env_token = os.environ.get("BOT_TOKEN", "").strip()
    if env_token:
        return env_token
    # NOTE: the surrogate must go into the URL unquoted. The stock
    # url_with_surrogate_path_segment() percent-encodes its colon
    # (hsurr%3A...), which the credential swap does not recognise, and
    # Telegram then answers 404. Verified 2026-12-26 against getMe.
    entry = dynamic_credential_entry(CREDENTIAL)
    surrogate = str(entry["surrogate"]).strip()
    if not surrogate.startswith("hsurr:"):
        raise RuntimeError("credential surrogate missing")
    return surrogate


def api_url(method: str) -> str:
    assert ALLOWED_HOSTS == ["api.telegram.org"]
    return f"https://api.telegram.org/bot{_surrogate()}/{method}"


def file_url(file_path: str) -> str:
    return f"https://api.telegram.org/file/bot{_surrogate()}/{file_path}"


def api_call(method: str, params: dict | None = None,
             files: dict | None = None, timeout: int = 60) -> dict:
    url = api_url(method)
    if files:
        boundary = "----gifbot" + uuid.uuid4().hex
        body = b""
        for key, value in (params or {}).items():
            body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{key}"\r\n\r\n{value}\r\n').encode()
        for key, path in files.items():
            path = Path(path)
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{key}"; filename="{path.name}"\r\n'
                     f"Content-Type: {ctype}\r\n\r\n").encode()
            body += path.read_bytes() + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            url, data=body, method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        data = json.dumps(params or {}).encode()
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode())
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {payload}")
    return payload["result"]


def download_file(file_id: str, dest: Path) -> Path:
    info = api_call("getFile", {"file_id": file_id})
    url = file_url(info["file_path"])
    with urllib.request.urlopen(url, timeout=120) as resp:
        dest.write_bytes(resp.read())
    return dest


# ------------------------------------------------------------------- rendering
def load_frames(src: Path) -> tuple[list[Image.Image], list[int]]:
    """Return (frames, durations_ms). Handles .gif directly, mp4/webm via ffmpeg."""
    if src.suffix.lower() == ".gif":
        img = Image.open(src)
        frames, durations = [], []
        for frame in ImageSequence.Iterator(img):
            frames.append(frame.convert("RGB").copy())
            durations.append(int(frame.info.get("duration", 100)) or 100)
            if len(frames) >= MAX_FRAMES:
                break
        return frames, durations

    probe = subprocess.run(
        ["ffprobe", "-v", "quiet", "-select_streams", "v:0",
         "-show_entries", "stream=r_frame_rate,width,height:format=duration",
         "-of", "json", str(src)], capture_output=True, text=True, check=True)
    meta = json.loads(probe.stdout)
    stream = meta["streams"][0]
    num, _, den = stream["r_frame_rate"].partition("/")
    fps = float(num) / float(den or 1) if float(num) else 15
    fps = min(max(fps, 5), 20)
    with tempfile.TemporaryDirectory(dir=WORK) as tmp:
        subprocess.run(
            ["ffmpeg", "-v", "quiet", "-i", str(src), "-t", str(MAX_SECONDS),
             "-vf", f"fps={fps},scale='min({MAX_WIDTH},iw)':-2",
             f"{tmp}/f%05d.png"], check=True)
        paths = sorted(Path(tmp).glob("f*.png"))[:MAX_FRAMES]
        frames = [Image.open(p).convert("RGB").copy() for p in paths]
    if not frames:
        raise RuntimeError("no frames could be read from that file")
    return frames, [round(1000 / fps)] * len(frames)


def wrap_text(draw: ImageDraw.ImageDraw, text: str,
              font: ImageFont.FreeTypeFont, max_width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in text.split("\n"):
        words, current = paragraph.split(), ""
        for word in words:
            trial = f"{current} {word}".strip()
            if draw.textlength(trial, font=font) <= max_width or not current:
                current = trial
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)
    return lines or [text]


def is_rtl(text: str) -> bool:
    return bool(re.search(r"[\u0590-\u08FF]", text))


def draw_caption(frame: Image.Image, text: str,
                 font_spec: tuple[Path, int | None],
                 size_pct: int) -> Image.Image:
    font_path, weight = font_spec
    img = frame.copy()
    w, h = img.size
    draw = ImageDraw.Draw(img)
    # 50% = normal caption size (~8% of width); 25% half, 75% 1.5x.
    font_px = max(12, round(w * 0.16 * size_pct / 100))
    while True:
        font = ImageFont.truetype(str(font_path), font_px)
        if weight:  # variable font: pin the bold instance
            font.set_variation_by_axes([weight])
        lines = wrap_text(draw, text, font, int(w * 0.92))
        widest = max(draw.textlength(line, font=font) for line in lines)
        if (len(lines) <= 3 and widest <= w * 0.96) or font_px <= 12:
            break
        font_px = round(font_px * 0.9)
    line_h = round(font_px * 1.25)
    block_h = line_h * len(lines)
    y = h - block_h - round(h * 0.04)
    stroke = max(2, font_px // 12)
    for line in lines:
        kwargs = {"direction": "rtl", "language": "fa"} if is_rtl(line) else {}
        draw.text((w / 2, y), line, font=font, fill="white", anchor="ma",
                  stroke_width=stroke, stroke_fill="black", **kwargs)
        y += line_h
    return img


def probe(src: Path) -> dict:
    out = subprocess.run(
        ["ffprobe", "-v", "quiet", "-select_streams", "v:0",
         "-show_entries",
         "stream=width,height,r_frame_rate:format=duration,size,bit_rate",
         "-of", "json", str(src)], capture_output=True, text=True, check=True)
    meta = json.loads(out.stdout)
    stream, fmt = meta["streams"][0], meta.get("format", {})
    num, _, den = stream["r_frame_rate"].partition("/")
    fps = float(num) / float(den or 1) if float(num) else 15
    duration = float(fmt.get("duration") or 0)
    size = int(fmt.get("size") or src.stat().st_size)
    bitrate = int(fmt.get("bit_rate") or
                  (size * 8 / duration if duration else 800_000))
    return {"width": int(stream["width"]), "height": int(stream["height"]),
            "fps": fps, "duration": duration, "size": size,
            "bitrate": bitrate}


def render_animation(src: Path, text: str, font_id: str, size_pct: int,
                     dest: Path, bw: bool = False) -> Path:
    """Overlay the caption with ffmpeg and return an MP4 animation.

    Telegram GIFs are MP4 animations under the hood, so this returns the
    GIF the same way it arrived: same dimensions, similar bitrate and
    file size, playing inline as a normal GIF. Encoding frame-by-frame
    to a real .gif with Pillow ballooned a 400 KB GIF to 21 MB.
    """
    info = probe(src)
    w, h = info["width"], info["height"]
    if w > 1280:
        h = round(h * 1280 / w)
        w = 1280
    w, h = w // 2 * 2, h // 2 * 2  # h264 needs even dimensions
    overlay = dest.with_suffix(".overlay.png")
    blank = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw_caption(blank, text, FONTS[font_id][1:], size_pct).save(overlay)
    # Aim at the input's own bitrate so the result is about the same size.
    bitrate = min(max(info["bitrate"], 200_000), 2_500_000)
    fps = min(max(info["fps"], 5), 30)
    try:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(src), "-i", str(overlay),
             "-filter_complex",
             f"[0:v]fps={fps},scale={w}:{h}"
             + (",hue=s=0" if bw else "")
             + "[bg];[bg][1:v]overlay=0:0:format=auto",
             "-t", str(MAX_SECONDS), "-an", "-c:v", "libx264",
             "-preset", "veryfast", "-crf", "23",
             "-maxrate", str(bitrate), "-bufsize", str(bitrate * 2),
             "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dest)],
            check=True, capture_output=True, text=True)
    finally:
        overlay.unlink(missing_ok=True)
    print(f"rendered {src.stat().st_size} -> {dest.stat().st_size} bytes",
          flush=True)
    return dest


def render_gif(src: Path, text: str, font_id: str, size_pct: int,
               dest: Path, bw: bool = False) -> Path:
    """Pillow .gif fallback, only if the ffmpeg route fails."""
    frames, durations = load_frames(src)
    if frames[0].width > MAX_WIDTH:
        ratio = MAX_WIDTH / frames[0].width
        size = (MAX_WIDTH, round(frames[0].height * ratio))
        frames = [f.resize(size, Image.LANCZOS) for f in frames]
    font_spec = FONTS[font_id][1:]
    if bw:
        frames = [f.convert("L").convert("RGB") for f in frames]
    out = [draw_caption(f, text, font_spec, size_pct) for f in frames]
    out[0].save(dest, save_all=True, append_images=out[1:],
                duration=durations, loop=0, optimize=True)
    return dest



def photo_to_animation(src: Path, dest: Path) -> Path:
    """Turn a still photo into a short MP4 animation (a Telegram GIF)."""
    with Image.open(src) as img:
        w, h = img.size
    if w > 1280:
        h = round(h * 1280 / w)
        w = 1280
    w, h = max(2, w // 2 * 2), max(2, h // 2 * 2)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-loop", "1", "-i", str(src),
         "-t", "0.5", "-r", "15", "-vf", f"scale={w}:{h}",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
         "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dest)],
        check=True, capture_output=True, text=True)
    return dest


# ---------------------------------------------------------------------- bot UI
def font_label(font_id: str, lang: str) -> str:
    labels = FONTS[font_id][0]
    return labels[1] if lang == "fa" else labels[0]


def keyboard(session: dict, lang: str) -> dict:
    font_row = [
        {"text": ("✓ " if fid == session["font"] else "")
                 + font_label(fid, lang),
         "callback_data": f"font:{fid}"}
        for fid in FONTS
    ]
    size_row = [
        {"text": ("✓ " if s == session["size"] else "") + f"{s}%",
         "callback_data": f"size:{s}"}
        for s in SIZES
    ]
    bw = session.get("bw", False)
    color_row = [
        {"text": ("" if bw else "✓ ") + t(lang, "color"),
         "callback_data": "color:color"},
        {"text": ("✓ " if bw else "") + t(lang, "bw"),
         "callback_data": "color:bw"},
    ]
    return {"inline_keyboard": [font_row, size_row, color_row,
                                [{"text": t(lang, "confirm"),
                                  "callback_data": "confirm"}]]}


def options_text(session: dict, lang: str) -> str:
    return t(lang, "options").format(
        text=session["text"], font=font_label(session["font"], lang),
        size=session["size"])


def language_keyboard() -> dict:
    return {"inline_keyboard": [[
        {"text": "فارسی", "callback_data": "lang:fa"},
        {"text": "English", "callback_data": "lang:en"},
    ]]}


class Bot:
    def __init__(self) -> None:
        self.offset = 0
        self.sessions: dict[str, dict] = {}
        self.langs: dict[str, str] = {}
        if STATE_FILE.exists():
            state = json.loads(STATE_FILE.read_text())
            self.offset = state.get("offset", 0)
            self.sessions = state.get("sessions", {})
            self.langs = state.get("langs", {})

    def save(self) -> None:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(
            {"offset": self.offset, "sessions": self.sessions,
             "langs": self.langs},
            ensure_ascii=False))

    def lang(self, key: str) -> str:
        return self.langs.get(key, "en")

    def ask_language(self, chat_id: int) -> None:
        api_call("sendMessage", {
            "chat_id": chat_id,
            "text": "زبان ربات رو انتخاب کن / Choose the bot language:",
            "reply_markup": language_keyboard()})

    def render(self, session: dict, text: str | None = None) -> Path:
        """Download the original and render the caption; returns the file."""
        stamp = uuid.uuid4().hex[:8]
        src = Path(session.get("cache") or WORK / f"in-{stamp}{session['ext']}")
        dest = WORK / f"out-{stamp}.mp4"
        try:
            if not src.exists():
                download_file(session["file_id"], src)
            try:
                render_animation(src, session["text"] if text is None else text,
                                 session["font"],
                                 session["size"], dest,
                                 bw=session.get("bw", False))
            except Exception as exc:
                print(f"ffmpeg render failed, gif fallback: {exc}",
                      flush=True)
                dest = dest.with_suffix(".gif")
                render_gif(src, session["text"] if text is None else text,
                           session["font"],
                           session["size"], dest,
                           bw=session.get("bw", False))
            return dest
        finally:
            if not session.get("cache"):
                src.unlink(missing_ok=True)

    def send_preview(self, chat_id: int, key: str, session: dict) -> None:
        """Send the GIF back with the glass buttons under it.

        Without text yet it is the original GIF; with text it is the
        rendered preview, so font/size changes are visible before
        Confirm sends the final GIF alone.
        """
        lang = self.lang(key)
        if session.get("text"):
            dest = self.render(session)
            try:
                result = api_call("sendAnimation", {
                    "chat_id": chat_id,
                    "caption": options_text(session, lang),
                    "reply_markup": json.dumps(keyboard(session, lang))},
                    files={"animation": dest}, timeout=180)
            finally:
                dest.unlink(missing_ok=True)
            session["preview_file_id"] = result["animation"]["file_id"]
        elif session.get("file_id"):
            result = api_call("sendAnimation", {
                "chat_id": chat_id, "animation": session["file_id"],
                "caption": t(lang, "got_gif"),
                "reply_markup": keyboard(session, lang)})
            session["preview_file_id"] = None
        else:  # converted photo: upload it, keep its new file_id
            result = api_call("sendAnimation", {
                "chat_id": chat_id, "caption": t(lang, "got_gif"),
                "reply_markup": json.dumps(keyboard(session, lang))},
                files={"animation": Path(session["cache"])}, timeout=180)
            session["file_id"] = result["animation"]["file_id"]
            session["preview_file_id"] = None
        session["preview_message_id"] = result["message_id"]

    def update_preview(self, chat_id: int, key: str, session: dict,
                       message_id: int, force_render: bool = False) -> None:
        lang = self.lang(key)
        if session.get("text") or force_render:
            # Color/B&W toggles re-render even before text exists, so
            # the preview itself changes, not just the caption.
            dest = self.render(session, text=session.get("text") or "")
            caption = (options_text(session, lang) if session.get("text")
                       else t(lang, "got_gif"))
            try:
                result = api_call("editMessageMedia", {
                    "chat_id": chat_id, "message_id": message_id,
                    "media": json.dumps({
                        "type": "animation", "media": "attach://preview",
                        "caption": caption}),
                    "reply_markup": json.dumps(keyboard(session, lang))},
                    files={"preview": dest}, timeout=180)
            finally:
                dest.unlink(missing_ok=True)
            session["preview_file_id"] = result["animation"]["file_id"]
            session["preview_message_id"] = message_id
        else:
            api_call("editMessageCaption", {
                "chat_id": chat_id, "message_id": message_id,
                "caption": t(lang, "got_gif"),
                "reply_markup": keyboard(session, lang)})

    def handle_message(self, msg: dict) -> None:
        chat_id = msg["chat"]["id"]
        key = f"{chat_id}:{msg['from']['id']}"
        text = (msg.get("text") or "").strip()

        if text.startswith("/start") or text.startswith("/language"):
            self.ask_language(chat_id)
            return
        if text.startswith("/help"):
            if key in self.langs:
                api_call("sendMessage", {"chat_id": chat_id,
                         "text": t(self.lang(key), "welcome")})
            else:
                self.ask_language(chat_id)
            return
        lang = self.lang(key)

        photo = msg.get("photo")
        media = msg.get("animation") or msg.get("document") or (
            photo[-1] if photo else None)
        if media:
            name = (media.get("file_name") or "").lower()
            mime = media.get("mime_type") or ""
            is_photo = bool(photo) or mime in (
                "image/jpeg", "image/png", "image/webp") or name.endswith(
                (".jpg", ".jpeg", ".png", ".webp"))
            if not (msg.get("animation") or is_photo or mime in
                    ("image/gif", "video/mp4") or name.endswith((".gif", ".mp4"))):
                api_call("sendMessage", {"chat_id": chat_id,
                         "text": t(lang, "please_gif")})
                return
            old = self.sessions.get(key)
            if old and old.get("cache"):
                Path(old["cache"]).unlink(missing_ok=True)
            if old and old.get("preview_message_id"):
                try:
                    api_call("deleteMessage", {
                        "chat_id": chat_id,
                        "message_id": old["preview_message_id"]})
                except Exception:
                    pass
            cache = WORK / f"cache-{uuid.uuid4().hex[:8]}.mp4"
            session = {"file_id": None if is_photo else media["file_id"],
                       "ext": ".mp4",
                       "font": DEFAULT_FONT, "size": DEFAULT_SIZE, "bw": False,
                       "text": (msg.get("caption") or "").strip(),
                       "cache": str(cache)}
            if is_photo:
                # Convert the photo to a GIF (MP4 animation) up front,
                # then the usual flow works on it unchanged.
                raw = WORK / f"photo-{uuid.uuid4().hex[:8]}.jpg"
                try:
                    download_file(media["file_id"], raw)
                    photo_to_animation(raw, cache)
                except Exception as exc:
                    print(f"photo conversion failed: {exc}", flush=True)
                    api_call("sendMessage", {"chat_id": chat_id,
                             "text": t(lang, "error")})
                    return
                finally:
                    raw.unlink(missing_ok=True)
            elif session["text"]:
                pass
            self.sessions[key] = session
            self.send_preview(chat_id, key, session)
            if not session["text"] and not is_photo:
                # Pre-download the original while the user types the
                # text, so rendering the preview does not wait on it.
                try:
                    download_file(session["file_id"], cache)
                except Exception as exc:
                    print(f"cache download failed: {exc}", flush=True)
            return

        session = self.sessions.get(key)
        if text and session:
            session["text"] = text
            old_preview = session.get("preview_message_id")
            self.send_preview(chat_id, key, session)
            if old_preview:
                try:
                    api_call("deleteMessage", {
                        "chat_id": chat_id, "message_id": old_preview})
                except Exception:
                    pass
        elif text:
            api_call("sendMessage", {"chat_id": chat_id,
                     "text": t(lang, "send_gif_first")})

    def handle_callback(self, cb: dict) -> None:
        chat_id = cb["message"]["chat"]["id"]
        key = f"{chat_id}:{cb['from']['id']}"
        session = self.sessions.get(key)
        data = cb.get("data") or ""
        api_call("answerCallbackQuery", {"callback_query_id": cb["id"]})
        if data in ("lang:fa", "lang:en"):
            self.langs[key] = data[5:]
            api_call("editMessageText", {
                "chat_id": chat_id,
                "message_id": cb["message"]["message_id"],
                "text": t(data[5:], "welcome")})
            return
        lang = self.lang(key)
        if not session:
            api_call("sendMessage", {"chat_id": chat_id,
                     "text": t(lang, "expired")})
            return

        if data.startswith("font:") and data[5:] in FONTS:
            session["font"] = data[5:]
        elif data.startswith("size:") and int(data[5:]) in SIZES:
            session["size"] = int(data[5:])
        elif data in ("color:color", "color:bw"):
            session["bw"] = data == "color:bw"
        elif data == "confirm":
            self.confirm(chat_id, key, session,
                         cb["message"]["message_id"])
            return
        else:
            return
        try:
            self.update_preview(chat_id, key, session,
                                cb["message"]["message_id"],
                                force_render=data.startswith("color:"))
        except Exception as exc:
            print(f"preview update failed: {exc}", flush=True)
            api_call("sendMessage", {"chat_id": chat_id,
                     "text": t(lang, "error")})

    def confirm(self, chat_id: int, key: str, session: dict,
                preview_message_id: int | None = None) -> None:
        """Send the final GIF alone, then delete the preview entirely."""
        try:
            if session.get("preview_file_id") or session.get("file_id"):
                api_call("sendAnimation", {
                    "chat_id": chat_id,
                    "animation": session.get("preview_file_id")
                                 or session["file_id"]})
            else:
                dest = self.render(session)
                try:
                    api_call("sendAnimation", {"chat_id": chat_id},
                             files={"animation": dest}, timeout=180)
                finally:
                    dest.unlink(missing_ok=True)
            target = preview_message_id or session.get("preview_message_id")
            if target:
                try:
                    api_call("deleteMessage", {
                        "chat_id": chat_id, "message_id": target})
                except Exception as exc:
                    print(f"could not delete preview: {exc}", flush=True)
            if session.get("cache"):
                Path(session["cache"]).unlink(missing_ok=True)
            del self.sessions[key]
        except Exception as exc:  # keep the session so Confirm can be retried
            print(f"confirm failed: {exc}", flush=True)
            try:
                api_call("sendMessage", {"chat_id": chat_id,
                         "text": t(self.lang(key), "error")})
            except Exception as exc2:
                print(f"could not send error message: {exc2}", flush=True)

    def run(self) -> None:
        # Startup must survive a transient connection error (e.g. the
        # SSL WRONG_VERSION_NUMBER seen overnight 2026-12-26/27, which
        # killed the process before polling even began). Retry with
        # backoff instead of dying and waiting for the watchdog.
        delay = 5
        while True:
            try:
                me = api_call("getMe")
                break
            except Exception as exc:
                print(f"startup error, retrying in {delay}s: {exc}",
                      flush=True)
                time.sleep(delay)
                delay = min(delay * 2, 60)
        print(f"running as @{me['username']}", flush=True)
        while True:
            try:
                updates = api_call("getUpdates", {
                    "offset": self.offset, "timeout": 30,
                    "allowed_updates": ["message", "callback_query"]},
                    timeout=40)
            except Exception as exc:
                print(f"poll error: {exc}", flush=True)
                time.sleep(5)
                continue
            for update in updates:
                self.offset = update["update_id"] + 1
                try:
                    if "message" in update:
                        self.handle_message(update["message"])
                    elif "callback_query" in update:
                        self.handle_callback(update["callback_query"])
                except Exception as exc:
                    print(f"update error: {exc}", flush=True)
                self.save()


def selftest() -> None:
    """Render a sample GIF locally (no Telegram) to verify the pipeline."""
    src = WORK / "sample.gif"
    frames = []
    for i in range(12):
        img = Image.new("RGB", (480, 360), (30 + i * 10, 60, 120))
        d = ImageDraw.Draw(img)
        d.ellipse([180 + i * 5, 90, 300 + i * 5, 210], fill=(240, 200, 80))
        frames.append(img)
    frames[0].save(src, save_all=True, append_images=frames[1:],
                   duration=100, loop=0)
    for pct in SIZES:
        out = WORK / f"sample-{pct}.mp4"
        render_animation(src, "سلام دنیا! Hello GIF", DEFAULT_FONT, pct, out)
        print(out, out.stat().st_size, "bytes")
    subprocess.run(["ffmpeg", "-v", "quiet", "-y", "-ss", "0.6",
                    "-i", str(WORK / "sample-50.mp4"), "-frames:v", "1",
                    str(WORK / "sample-preview.png")], check=True)
    print("preview:", WORK / "sample-preview.png")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        Bot().run()
