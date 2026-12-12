"""Open an open chat 1:1 conversation with a participant of a room.

Path: find the participant's nickname in the room's message list (scrolling up when
needed), click their profile picture, press "1:1 채팅" in the profile window, and
return the title of the 1:1 chat window that opens.

Rooms whose host switched 1:1 chat off show the profile without that button (or
with it greyed out): that is reported as ``error_code: "direct_not_allowed"``.
Several different people with the same nickname are never guessed between:
``error_code: "ambiguous_nickname"`` with the candidate count.

The pure parts (finding the nickname lines, telling senders apart by their
picture, judging the button) take OCR lines / images so tests need no KakaoTalk.
"""
import time
from typing import Dict, List, Optional

import win32gui
from PIL import Image, ImageChops, ImageStat

from . import config, controller, ocr
from .openchat import (UIError, _kakao_windows, _post_click, _post_wheel, _size,
                       _wait_new_window, WM_CLOSE)
from .screen import dpi_scale, px

DIRECT_BUTTON_LABEL = "1:1 채팅"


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


def nickname_lines(lines: List[Dict], nickname: str, list_width: float) -> List[Dict]:
    """Sender labels reading ``nickname``: the left part of the message list only
    (our own messages sit on the right and carry no label)."""
    return [ln for ln in lines
            if ln["x"] < list_width * config.DIRECT_LABEL_MAX_X_RATIO and is_same_nickname(ln["text"], nickname)]


def avatar_box(line: Dict, scale: float = 1.0) -> tuple:
    """Profile picture box of the sender label ``line`` (window pixels)."""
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


def button_state(lines: List[Dict], img: Image.Image) -> Optional[str]:
    """``"enabled"`` / ``"disabled"`` for the 1:1 button of a profile window, None when absent."""
    line = ocr.find_line(lines, DIRECT_BUTTON_LABEL, threshold=0.75)
    if line is None:
        return None
    dark = ocr.line_darkness(img, line)
    return "enabled" if dark <= config.DIRECT_BUTTON_ENABLED_MAX_LUMA else "disabled"


# ---------------------------------------------------------------------------
# UI steps
# ---------------------------------------------------------------------------

def _locate_sender(room: int, nickname: str) -> Dict:
    """Scroll the room up until a sender label ``nickname`` shows; return the label
    (window pixels) of the single person with that name."""
    scale = dpi_scale(room)
    w, h = _size(room)
    prev = None
    for step in range(config.DIRECT_MAX_SCROLLS + 1):
        shot = ocr.grab_window(room)
        lines = ocr.recognize(shot)
        found = nickname_lines(lines, nickname, w)
        if found:
            groups = group_senders(shot, found, scale)
            if len(groups) > 1:
                raise DirectChatError(
                    f"{len(groups)} different participants named '{nickname}' are visible in the room; "
                    "not choosing between them", "ambiguous_nickname", candidates=len(groups))
            # the most recent label shows the picture best (bottom-most)
            return max(groups[0], key=lambda ln: ln["y"])
        if prev is not None and not ImageChops.difference(prev.convert("L"), shot.convert("L")).getbbox():
            break  # the view did not move: top of the history
        prev = shot
        _post_wheel(room, w / 2, h / 2, -config.DIRECT_SCROLL_NOTCHES)
        time.sleep(config.DIRECT_SCROLL_WAIT_SEC)
    raise DirectChatError(f"No message from '{nickname}' found in the loaded history of the room",
                          "nickname_not_found")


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
        if not any(is_same_nickname(ln["text"], nickname) for ln in lines):
            raise DirectChatError("The profile window opened is not that of the requested nickname; "
                                  "nothing was pressed", "profile_mismatch")
        state = button_state(lines, img)
        if state != "enabled":
            raise DirectChatError("1:1 not allowed in this room (the host turned off 1:1 chat: "
                                  f"the profile has no usable '{DIRECT_BUTTON_LABEL}' button)",
                                  "direct_not_allowed")
        button = ocr.find_line(lines, DIRECT_BUTTON_LABEL, threshold=0.75)
        before = _kakao_windows()
        chat = None
        for attempt in range(config.BACKGROUND_CLICK_ATTEMPTS):
            if attempt:
                time.sleep(config.BACKGROUND_CLICK_RETRY_SEC)
            if not win32gui.IsWindow(popup):
                break  # the click went through and the profile closed
            _post_click(popup, button["cx"], button["cy"])
            chat = _wait_new_window(before, _is_chat_window, timeout=2.0)
            if chat:
                break
        if chat is None:
            chat = _wait_new_window(before, _is_chat_window, timeout=2.0)
        if chat is None:
            raise DirectChatError("The 1:1 chat window did not open", "direct_not_opened")
        return {"success": True, "room_name": win32gui.GetWindowText(chat), "from_room": room_name}
    finally:
        if win32gui.IsWindow(popup):
            _close(popup)


def _is_chat_window(hwnd: int) -> bool:
    return win32gui.GetClassName(hwnd) == config.KAKAO_CHAT_WINDOW_CLASS and bool(win32gui.GetWindowText(hwnd))


def send_direct(room_name: str, nickname: str, text: str) -> Dict:
    """Open the 1:1 chat with ``nickname`` and send ``text`` there."""
    opened = open_direct(room_name, nickname)
    if not opened.get("success"):
        return opened
    sent = controller.send_message_to_room(opened["room_name"], text)
    if not sent.get("success"):
        return {"success": False, "error": sent.get("error", "send failed"), "room_name": opened["room_name"]}
    return {"success": True, "room_name": opened["room_name"], "sent": True}
