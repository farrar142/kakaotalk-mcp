"""Open an open chat 1:1 conversation with a participant of a room.

Path: find the participant's nickname in the room's message list (scrolling up when
needed), click their profile picture, press "1:1오픈채팅" in the profile window, and
return the title of the 1:1 chat window that opens.

Sender labels are small text on the message background, which OCR of the whole
window mostly misses. So the profile pictures are found first by their pixels, and
only the strip beside each one is read, a few ways, and compared jamo by jamo
(OCR slips are mostly one jamo: 새콤달콤 → 새곰달콤). The profile window's nickname is
then checked strictly before anything is pressed.

A profile without the "1:1오픈채팅" button is reported as
``error_code: "direct_not_allowed"``. On the VM (2026-12-13) the button showed on
open profiles (those with "프로필 보기") and not on the default Kakao Friends
picture profiles (only "차단") nor on a host joined without an open profile; no
room setting for it was found.
Several different people with the same nickname are never guessed between:
``error_code: "ambiguous_nickname"`` with the candidate count.

The pure parts (finding the pictures, matching labels, telling senders apart by
their picture, judging the button) take images / text so tests need no KakaoTalk.
"""
import difflib
import time
from typing import Dict, List, Optional, Tuple

import win32gui
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps, ImageStat

from . import config, controller, ocr
from .openchat import (UIError, _kakao_windows, _owner, _post_click, _post_wheel, _size,
                       _wait_for, _wait_new_window, WM_CLOSE)
from .screen import dpi_scale, px

DIRECT_BUTTON_LABEL = "1:1오픈채팅"
OWN_PROFILE_DIALOG_TITLE = "프로필 설정"


class DirectChatError(UIError):
    def __init__(self, message: str, error_code: str, **extra):
        super().__init__(message)
        self.error_code = error_code
        self.extra = extra


# ---------------------------------------------------------------------------
# Pure logic
# ---------------------------------------------------------------------------

def is_same_nickname(text: str, nickname: str) -> bool:
    """OCR line ``text`` is the sender label ``nickname`` (not a longer text that contains it)."""
    a, b = ocr.normalize(text), ocr.normalize(nickname)
    if not a or not b:
        return False
    if a == b:
        return True
    return min(len(a), len(b)) >= 4 and ocr.similarity(a, b) >= config.DIRECT_NICKNAME_MIN_SIMILARITY \
        and abs(len(a) - len(b)) <= 1


def _jamo(text: str) -> str:
    """Normalized text with Hangul syllables split into jamo."""
    out = []
    for ch in ocr.normalize(text):
        c = ord(ch) - 0xAC00
        if 0 <= c < 11172:
            out += [chr(0x1100 + c // 588), chr(0x1161 + c % 588 // 28)]
            if c % 28:
                out.append(chr(0x11A7 + c % 28))
        else:
            out.append(ch)
    return "".join(out)


def _jamo_similarity(a: str, b: str) -> float:
    ja, jb = _jamo(a), _jamo(b)
    return difflib.SequenceMatcher(None, ja, jb).ratio() if ja and jb else 0.0


def label_matches(text: str, nickname: str) -> bool:
    """OCR of a sender label strip ``text`` reads ``nickname``, allowing OCR slips
    (a jamo here and there, or a lost first/last syllable of a long nickname).
    Loose on purpose: the profile window is checked strictly before pressing."""
    a, b = ocr.normalize(text), ocr.normalize(nickname)
    if not a or not b:
        return False
    if _jamo_similarity(a, b) >= config.DIRECT_LABEL_MIN_SIMILARITY:
        return True
    if 3 <= len(a) < len(b):
        return any(_jamo_similarity(a, part) >= config.DIRECT_LABEL_MIN_SIMILARITY
                   for part in (b[:len(a)], b[-len(a):]))
    return False


def find_avatars(shot: Image.Image, scale: float = 1.0,
                 band: Optional[Tuple[int, int]] = None) -> List[Tuple[int, int]]:
    """(top, bottom) of the profile pictures in the message list's left column.

    A picture is a run of rows that differ from the background (sampled at the
    window's left margin) over the picture column, as tall as a picture, with
    background just right of it (date lines and notices run across that gap).
    ``band`` limits the rows (the message list), so the header's room icon is skipped.
    """
    img = shot.convert("RGB")
    pix = img.load()
    w, h = img.size
    x0 = int((config.DIRECT_AVATAR_CENTER_X - config.DIRECT_AVATAR_SIZE / 2) * scale)
    x1 = int((config.DIRECT_AVATAR_CENTER_X + config.DIRECT_AVATAR_SIZE / 2) * scale)
    bg_x, tol = int(config.DIRECT_AVATAR_BG_X * scale), config.DIRECT_AVATAR_BG_TOLERANCE
    lo_h, hi_h = (config.DIRECT_AVATAR_SIZE - 6) * scale, (config.DIRECT_AVATAR_SIZE + 6) * scale
    differs = lambda p, q: sum(abs(i - j) for i, j in zip(p, q)) > tol
    top, bottom = band or (0, h)
    found, start = [], None
    for y in range(max(0, top), min(h, bottom)):
        bg = pix[bg_x, y]
        hit = sum(differs(pix[x, y], bg) for x in range(x0, x1)) > (x1 - x0) / 4
        if hit and start is None:
            start = y
        elif not hit and start is not None:
            ry = start + int(4 * scale)
            gap_clear = not any(differs(pix[x, ry], pix[bg_x, ry]) for x in (x1, x1 + 1))
            if lo_h <= y - start <= hi_h and gap_clear:
                found.append((start, y))
            start = None
    return found


_LABEL_PREFIX = "보낸사람"  # a known word before short labels: OCR drops lines of one or two syllables


def _label_variants(strip: Image.Image, scale: float) -> List[Tuple[Image.Image, float]]:
    """The strip prepared a few ways; each reads some labels the others miss."""
    hist = strip.histogram()
    n, acc, hi = sum(hist), 0, 255
    for v, c in enumerate(hist):  # 60th percentile ≈ background
        acc += c
        if acc >= n * 0.6:
            hi = v
            break
    stretched = strip.point(lambda v: max(0, min(255, (v - 25) * 255 // max(1, hi - 25))))
    binary = strip.point(lambda v: 0 if v < 120 else 255)

    def prefixed(img):
        font = ImageFont.truetype("malgun.ttf", max(8, int(12 * scale)))
        pre = Image.new("L", (int(70 * scale), img.height), 255)
        ImageDraw.Draw(pre).text((2, (img.height - 16 * scale) // 2), _LABEL_PREFIX, fill=0, font=font)
        out = Image.new("L", (pre.width + img.width, img.height), 255)
        out.paste(pre, (0, 0))
        out.paste(img, (pre.width, 0))
        return out

    pad = lambda img: ImageOps.expand(img, border=int(16 * scale), fill=255)
    return [(pad(binary), 4.0), (pad(prefixed(stretched)), 4.0), (pad(prefixed(binary)), 3.0)]


def read_label(shot: Image.Image, top: int, scale: float = 1.0) -> List[str]:
    """OCR readings of the sender label beside the picture whose top is ``top``."""
    w = shot.width
    strip = shot.convert("L").crop((int(config.DIRECT_LABEL_X * scale), top - int(7 * scale),
                                    int(w * config.DIRECT_LABEL_MAX_X_RATIO), top + int(17 * scale)))
    texts = []
    for img, ocr_scale in _label_variants(strip, scale):
        for ln in ocr.recognize(img.convert("RGB"), scale=ocr_scale):
            t = ln["text"].replace(_LABEL_PREFIX, "").strip()
            if ocr.normalize(t):
                texts.append(t)
    return texts


def sender_labels(shot: Image.Image, nickname: str, scale: float = 1.0,
                  band: Optional[Tuple[int, int]] = None) -> List[Dict]:
    """Senders in ``shot`` whose label reads ``nickname``, with their picture box.
    Our own messages sit on the right without a picture, so they never show up."""
    x0 = int((config.DIRECT_AVATAR_CENTER_X - config.DIRECT_AVATAR_SIZE / 2) * scale)
    x1 = int((config.DIRECT_AVATAR_CENTER_X + config.DIRECT_AVATAR_SIZE / 2) * scale)
    found = []
    for top, bottom in find_avatars(shot, scale, band):
        texts = read_label(shot, top, scale)
        match = next((t for t in texts if label_matches(t, nickname)), None)
        if match is not None:
            found.append({"text": match, "y": top, "h": bottom - top, "avatar": (x0, top, x1, bottom)})
    return found


def avatar_box(line: Dict, scale: float = 1.0) -> tuple:
    """Profile picture box of the sender label ``line`` (window pixels)."""
    if "avatar" in line:
        return line["avatar"]
    size = config.DIRECT_AVATAR_SIZE * scale
    cx = config.DIRECT_AVATAR_CENTER_X * scale
    cy = line["y"] + line["h"] / 2 + config.DIRECT_AVATAR_CENTER_DY * scale
    return (int(cx - size / 2), int(cy - size / 2), int(cx + size / 2), int(cy + size / 2))


def same_picture(a: Image.Image, b: Image.Image) -> bool:
    """Two profile pictures look the same (mean absolute difference below a small bound)."""
    size = (16, 16)
    a, b = a.convert("L").resize(size), b.convert("L").resize(size)
    diff = ImageChops.difference(a, b)
    return ImageStat.Stat(diff).mean[0] <= config.DIRECT_AVATAR_MAX_DIFF


def group_senders(shot: Image.Image, labels: List[Dict], scale: float = 1.0) -> List[List[Dict]]:
    """Group sender labels by profile picture: one group per distinct person."""
    groups: List[tuple] = []  # (picture, [labels])
    for ln in labels:
        pic = shot.crop(avatar_box(ln, scale))
        for g_pic, members in groups:
            if same_picture(g_pic, pic):
                members.append(ln)
                break
        else:
            groups.append((pic, [ln]))
    return [m for _, m in groups]


def profile_nickname_matches(text: str, nickname: str) -> bool:
    """The profile window reads ``nickname``: same length, at most a jamo slip (최서연 → 최서언)."""
    if is_same_nickname(text, nickname):
        return True
    a, b = ocr.normalize(text), ocr.normalize(nickname)
    return len(a) == len(b) and _jamo_similarity(a, b) >= config.DIRECT_PROFILE_MIN_SIMILARITY


def profile_readings(img: Image.Image, lines: List[Dict]) -> List[str]:
    """Texts of the profile window: the OCR lines, and each line's row read again
    inverted (the nickname is white on the profile's background picture)."""
    texts = [ln["text"] for ln in lines]
    gray = img.convert("L")
    for ln in lines:
        row = gray.crop((0, max(0, int(ln["y"]) - 6), img.width, min(img.height, int(ln["y"] + ln["h"]) + 6)))
        inverted = ImageOps.invert(row)
        for t in (60, 90):
            binary = inverted.point(lambda v, t=t: 0 if v < t else 255)
            texts += [r["text"] for r in ocr.recognize(ImageOps.expand(binary, border=16, fill=255).convert("RGB"),
                                                       scale=4.0)]
    return texts


def find_button(lines: List[Dict]) -> Optional[Dict]:
    """The "1:1오픈채팅" label of a profile window (OCR reads it 1:1으픈재팅, or as one
    line with "프로필 보기" beside it, so words are looked at one by one)."""
    for ln in lines:
        for word in ln.get("words") or [ln]:
            t = ocr.normalize(word["text"])
            if "오픈채팅" in t or ocr.similarity(t, DIRECT_BUTTON_LABEL) >= 0.75:
                return word
    return None


def button_state(lines: List[Dict], img: Image.Image) -> Optional[str]:
    """``"enabled"`` / ``"disabled"`` for the 1:1 button of a profile window, None when absent.
    The label is white on the profile's background, so a usable one has white in it."""
    word = find_button(lines)
    if word is None:
        return None
    box = (int(word["x"]), int(word["y"]), int(word["x"] + word["w"]) + 1, int(word["y"] + word["h"]) + 1)
    _, bright = img.crop(box).convert("L").getextrema()
    return "enabled" if bright >= config.DIRECT_BUTTON_ENABLED_MIN_LUMA else "disabled"


def few_members(header: Image.Image, scale: float = 1.0) -> bool:
    """The member count beside the person icon of a chat window header is one digit
    (OCR does not read a lone digit, so the width of the digits is measured)."""
    img = header.convert("RGB")
    pix = img.load()
    x0, y0, x1, y1 = (int(v * scale) for v in config.DIRECT_HEADER_COUNT_BOX)
    bg = pix[x1, (y0 + y1) // 2]
    cols = [x for x in range(x0, x1)
            if any(sum(abs(a - b) for a, b in zip(pix[x, y], bg)) > 60 for y in range(y0, y1))]
    return bool(cols) and cols[-1] - cols[0] + 1 <= config.DIRECT_HEADER_COUNT_MAX_WIDTH * scale


def is_direct_with(window_shot: Image.Image, picture: Image.Image, scale: float = 1.0) -> bool:
    """``window_shot`` is a 1:1 open chat with the person whose room picture is ``picture``:
    the header shows that picture and one-digit member count (a 1:1 shows 2)."""
    box = tuple(int(v * scale) for v in config.DIRECT_HEADER_AVATAR_BOX)
    return same_picture(window_shot.crop(box), picture) and few_members(window_shot, scale)


# ---------------------------------------------------------------------------
# UI steps
# ---------------------------------------------------------------------------

def _locate_sender(room: int, nickname: str) -> Dict:
    """Scroll the room up until a sender label ``nickname`` shows; return the label
    (window pixels) of the single person with that name."""
    scale = dpi_scale(room)
    w, h = _size(room)
    band = _list_band(room)
    prev = None
    for step in range(config.DIRECT_MAX_SCROLLS + 1):
        shot = ocr.grab_window(room)
        found = sender_labels(shot, nickname, scale, band)
        if found:
            groups = group_senders(shot, found, scale)
            if len(groups) > 1:
                raise DirectChatError(
                    f"{len(groups)} different participants named '{nickname}' are visible in the room; "
                    "not choosing between them", "ambiguous_nickname", candidates=len(groups))
            # the most recent label shows the picture best (bottom-most)
            label = dict(max(groups[0], key=lambda ln: ln["y"]))
            label["picture"] = shot.crop(avatar_box(label, scale))
            return label
        if prev is not None and not ImageChops.difference(prev.convert("L"), shot.convert("L")).getbbox():
            break  # the view did not move: top of the history
        prev = shot
        _post_wheel(room, w / 2, h / 2, -config.DIRECT_SCROLL_NOTCHES)
        time.sleep(config.DIRECT_SCROLL_WAIT_SEC)
    raise DirectChatError(f"No message from '{nickname}' found in the loaded history of the room",
                          "nickname_not_found")


def _list_band(room: int) -> Optional[Tuple[int, int]]:
    """Rows of the room window covered by its message list (None when not found)."""
    lst = controller.find_child_window_recursive(room, config.KAKAO_LIST_CONTROL_CLASS)
    if not lst:
        return None
    top = win32gui.GetWindowRect(room)[1]
    r = win32gui.GetWindowRect(lst)
    return r[1] - top, r[3] - top


def _open_profile(room: int, label: Dict) -> int:
    scale = dpi_scale(room)
    box = avatar_box(label, scale)
    x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    for attempt in range(config.BACKGROUND_CLICK_ATTEMPTS):
        if attempt:
            time.sleep(config.BACKGROUND_CLICK_RETRY_SEC)
        before = _kakao_windows()
        _post_click(room, x, y)
        popup = _wait_new_window(before, timeout=1.5)
        if popup:
            return popup
    raise DirectChatError("The profile window did not open", "profile_not_opened")


def _close(hwnd: int):
    win32gui.PostMessage(hwnd, WM_CLOSE, 0, 0)


def open_direct(room_name: str, nickname: str) -> Dict:
    """Open the 1:1 chat with ``nickname`` of open chat room ``room_name``.

    Returns {"success", "room_name": title of the 1:1 chat window}.
    """
    nickname = nickname.strip()
    if not nickname:
        return {"success": False, "error": "nickname is empty"}
    room = controller.find_chat_window(room_name)
    if room is None:
        return {"success": False, "error": f"Chat window '{room_name}' not found (open it first)"}

    label = _locate_sender(room, nickname)
    popup = _open_profile(room, label)
    time.sleep(0.4)
    try:
        img = ocr.grab_window(popup)
        lines = ocr.recognize(img)
        if not any(profile_nickname_matches(t, nickname) for t in profile_readings(img, lines)):
            raise DirectChatError("The profile window opened is not that of the requested nickname; "
                                  "nothing was pressed", "profile_mismatch")
        state = button_state(lines, img)
        if state != "enabled":
            raise DirectChatError("1:1 not allowed in this room with this participant (their profile "
                                  f"has no usable '{DIRECT_BUTTON_LABEL}' button: seen on default "
                                  "Kakao Friends profiles and on a host without an open profile)",
                                  "direct_not_allowed")
        button = find_button(lines)
        before = _kakao_windows()
        # A 1:1 chat already open with them gets no new window: press once, then use it
        same_title = _windows_titled(nickname)
        if len(same_title) > 1:
            raise DirectChatError(f"{len(same_title)} chat windows are titled '{nickname}'; not choosing "
                                  "between them (close the others)", "ambiguous_chat_window",
                                  windows=len(same_title))
        existing = same_title[0] if same_title else None
        chat = None
        for attempt in range(1 if existing else config.BACKGROUND_CLICK_ATTEMPTS):
            if attempt:
                time.sleep(config.BACKGROUND_CLICK_RETRY_SEC)
            if not win32gui.IsWindow(popup):
                break  # the click went through and the profile closed
            _post_click(popup, button["cx"], button["cy"])
            chat = _wait_new_window(before, _is_chat_window, timeout=2.0)
            if chat:
                break
        if chat is None and not existing:
            chat = _wait_new_window(before, _is_chat_window, timeout=2.0)
        if chat is None and existing:
            if not is_direct_with(ocr.grab_window(existing), label["picture"], dpi_scale(existing)):
                raise DirectChatError(f"A chat window titled '{nickname}' is open but is not shown to be the "
                                      "1:1 with this participant (header picture / member count differ); "
                                      "nothing sent", "direct_not_confirmed")
            return {"success": True, "room_name": win32gui.GetWindowText(existing), "from_room": room_name,
                    "hwnd": existing, "already_open": True}
        if chat is None:
            raise DirectChatError("The 1:1 chat window did not open", "direct_not_opened")
        confirmed = _confirm_own_profile(chat)
        return {"success": True, "room_name": win32gui.GetWindowText(chat), "from_room": room_name,
                "hwnd": chat, "own_profile_confirmed": confirmed}
    finally:
        if win32gui.IsWindow(popup):
            _close(popup)


def _is_chat_window(hwnd: int) -> bool:
    """A titled chat window; owned windows of the same class ("프로필 설정") are dialogs."""
    return (win32gui.GetClassName(hwnd) == config.KAKAO_CHAT_WINDOW_CLASS and bool(win32gui.GetWindowText(hwnd))
            and not _owner(hwnd))


def _windows_titled(title: str) -> List[int]:
    """Open chat windows titled exactly ``title`` (a 1:1 chat is titled with their nickname)."""
    return [w["hwnd"] for w in controller.list_chat_windows() if w["title"] == title]


def _confirm_own_profile(chat: int) -> bool:
    """A new 1:1 open chat first asks, in a "프로필 설정" dialog over it, which of our
    profiles to show; the one we use in the room is preselected. Confirm that choice
    (nothing new is shown to them). False when no such dialog came up."""
    find = lambda: next((h for h in _kakao_windows()  # noqa: E731
                         if _owner(h) == chat and win32gui.GetWindowText(h) == OWN_PROFILE_DIALOG_TITLE), None)
    dialog = _wait_for(find, timeout=config.DIRECT_PROFILE_DIALOG_WAIT_SEC)
    if not dialog:
        return False
    time.sleep(0.3)
    w, h = _size(dialog)
    x = w / 2 - px(dialog, config.PROFILE_CONFIRM_FROM_CENTER)
    y = h - px(dialog, config.DIALOG_BUTTON_FROM_BOTTOM)
    for attempt in range(config.BACKGROUND_CLICK_ATTEMPTS):
        if attempt:
            time.sleep(config.BACKGROUND_CLICK_RETRY_SEC)
        _post_click(dialog, x, y)
        if _wait_for(lambda: None if win32gui.IsWindow(dialog) and win32gui.IsWindowVisible(dialog) else True, 2):
            return True
    raise DirectChatError(f"The 1:1 chat opened but its '{OWN_PROFILE_DIALOG_TITLE}' dialog did not close "
                          "on '확인'", "profile_dialog_open")


def send_direct(room_name: str, nickname: str, text: str) -> Dict:
    """Open the 1:1 chat with ``nickname`` and send ``text`` there."""
    opened = open_direct(room_name, nickname)
    if not opened.get("success"):
        return opened
    # send_message_to_room picks the window by title: send only when that is the one opened
    same_title = _windows_titled(opened["room_name"])
    if same_title != [opened.get("hwnd")]:
        return {"success": False, "error_code": "ambiguous_chat_window", "room_name": opened["room_name"],
                "error": f"{len(same_title)} chat windows are titled '{opened['room_name']}' (or the opened one "
                         "is gone); nothing sent"}
    sent = controller.send_message_to_room(opened["room_name"], text)
    # verified / warning (sent) and error_code (not sent) come from the send's own check
    extra = {k: sent[k] for k in ("verified", "warning", "error_code") if sent.get(k) is not None}
    if not sent.get("success"):
        return {"success": False, "error": sent.get("error", "send failed"), "room_name": opened["room_name"], **extra}
    return {"success": True, "room_name": opened["room_name"], "sent": True, **extra}
