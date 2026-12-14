"""Read KakaoTalk's chat list (the first screen): room name, last-message preview, time
and unread count of every visible row.

Read-only and background: the list is rendered with PrintWindow (the window stays where
it is, the mouse, keyboard and clipboard are not used) and its rows are read with OCR.
Splitting rows and interpreting their text (``parse_rows``) works on an image, so it is
tested without KakaoTalk.
"""
import re
from typing import Callable, Dict, List, Optional

import win32gui
from PIL import Image

from . import config, ocr, screen
from .controller import _find_chat_list_view

TIME_RE = re.compile(
    r"^(?:(?:오전|오후)\s*\d{1,2}\s*:\s*\d{2}|어제|방금|\d{1,2}\s*월\s*\d{1,2}\s*일|"
    r"\d{4}\s*[.\-]\s*\d{1,2}\s*[.\-]\s*\d{1,2}\.?|\d{1,2}\s*:\s*\d{2})$")
# The OCR often drops the colon of "오후 3:08" ("오후 308"); minutes are always two digits
LOST_COLON_RE = re.compile(r"^(오전|오후)\s*(\d{1,2})(\d{2})$")
UNREAD_RE = re.compile(r"^(\d{1,4})\s*\+?$")
ELLIPSIS_RE = re.compile(r"(?:…|\.{2,})\s*\)?$")


class ChatListError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _count_pill(img: Image.Image, box) -> Optional[tuple]:
    """Bounding box of the unread-count pill (red/orange or gray, white digits) inside ``box``."""
    x0, y0, x1, y1 = (int(v) for v in box)
    crop = img.convert("RGB").crop((x0, y0, x1, y1))
    xs, ys, n = [], [], 0
    px = crop.load()
    for y in range(crop.height):
        for x in range(crop.width):
            r, g, b = px[x, y]
            if config.CHATLIST_PILL_MIN_R <= r and abs(g - config.CHATLIST_PILL_G) <= 20 \
                    and abs(b - config.CHATLIST_PILL_B) <= 20:
                xs.append(x)
                ys.append(y)
                n += 1
    if n < config.CHATLIST_PILL_MIN_PIXELS:
        return None
    return (x0 + min(xs), y0 + min(ys), x0 + max(xs) + 1, y0 + max(ys) + 1)


def _inside(line: Dict, box) -> bool:
    return box[0] - 3 <= line["cx"] <= box[2] + 3 and box[1] - 3 <= line["cy"] <= box[3] + 3


def _read_pill(img: Image.Image, pill, recognize: Callable) -> str:
    """The number in a count pill, or "" when it is not read the same way twice.

    White digits on color read badly, and a lone digit is not read at all, so the digits
    are redrawn dark on white (keeping the soft edges), repeated three times side by side
    and enlarged. Most of the copies must read the same and none a different number; the pill's
    rounded rim is left out.
    """
    inset = config.CHATLIST_PILL_INSET
    crop = img.convert("RGB").crop((pill[0] + inset, pill[1] + inset, pill[2] - inset, pill[3] - inset))
    base = config.CHATLIST_PILL_B  # the darkest channel of the pill's own color
    src = crop.load()
    soft = Image.new("L", crop.size, 255)
    out = soft.load()
    for y in range(crop.height):
        for x in range(crop.width):
            out[x, y] = 255 - max(0, min(255, int((min(src[x, y]) - base - 3) * 255 / (255 - base - 3))))
    box = soft.point(lambda v: 255 if v < 200 else 0).getbbox()
    if box is None:
        return ""
    digits, gap = soft.crop(box), config.CHATLIST_PILL_COPY_GAP
    strip = Image.new("L", (3 * digits.width + 2 * gap + 40, digits.height + 40), 255)
    for k in range(3):
        strip.paste(digits, (20 + k * (digits.width + gap), 20))
    tokens = []
    for scale in config.CHATLIST_PILL_OCR_SCALES:
        big = strip.resize((strip.width * scale, strip.height * scale), Image.LANCZOS)
        tokens += "".join(l["text"] + " " for l in recognize(big.convert("RGB"), scale=1.0)).split()
    numbers = [t for t in tokens if re.fullmatch(r"\d{1,4}\+?", t)]
    best = max(set(numbers), key=numbers.count, default="")
    # a stray unreadable copy is tolerated; a different number is not
    return best if numbers.count(best) >= config.CHATLIST_PILL_MIN_AGREE and len(set(numbers)) == 1 else ""


def _group_lines(lines: List[Dict], span: float) -> List[List[Dict]]:
    """Lines of one row start within ``span`` px of the row's first (topmost) line."""
    groups: List[List[Dict]] = []
    for ln in sorted(lines, key=lambda l: l["y"]):
        if groups and ln["y"] - groups[-1][0]["y"] < span:
            groups[-1].append(ln)
        else:
            groups.append([ln])
    return groups


def _clean_name(words: List[Dict], img: Image.Image) -> Dict:
    """Name line -> name, member count (the lighter number after the name) and truncation."""
    # the room icon in front of the name reads as a stray symbol or digit
    while len(words) > 1 and len(words[0]["text"]) == 1 and not re.match(r"[A-Za-z가-힣]", words[0]["text"]):
        words = words[1:]
    words = [w for w in words if not (len(w["text"]) == 1 and not w["text"].isalnum())]
    members = None
    if len(words) >= 2 and re.fullmatch(r"\d[\d,]*", words[-1]["text"]) \
            and ocr.line_darkness(img, words[-1]) >= config.CHATLIST_NAME_MAX_LUMA:
        members = int(words[-1]["text"].replace(",", ""))
        words = words[:-1]
    name = " ".join(w["text"] for w in words).strip()
    return {"name": name, "members": members, "truncated": bool(ELLIPSIS_RE.search(name))}


def parse_rows(img: Image.Image, scale: float = 1.0,
               recognize: Callable = ocr.recognize) -> List[Dict]:
    """Rows of a chat-list picture (the rows area only, top to bottom).

    ``scale`` is the display scale of the picture (1.5 at 150%). Each row has ``name``,
    ``preview``, ``time``, ``unread`` (int, 0 = none, None = not readable) and ``members``
    (group chats), plus ``truncated_name`` and ``cut_off`` when they apply. Anything not
    read clearly is None and named in ``uncertain``: nothing is guessed.
    """
    w, h = img.size
    text_left = config.CHATLIST_TEXT_LEFT * scale
    lines = [l for l in recognize(img, scale=config.CHATLIST_OCR_SCALE) if l["x"] >= text_left]
    rows = []
    for group in _group_lines(lines, config.CHATLIST_ROW_SPAN * scale):
        top = min(l["y"] for l in group)
        band = config.CHATLIST_NAME_BAND * scale
        pill = _count_pill(img, (w * 0.7, max(0, top - 4 * scale), w, min(h, top + config.CHATLIST_PILL_REACH * scale)))
        rest = [l for l in group if not (pill and _inside(l, pill))]
        first = [l for l in rest if l["cy"] < top + band]
        time_line = next((l for l in sorted(first, key=lambda l: -l["x"])
                          if l["x"] > w * 0.5 and not UNREAD_RE.match(l["text"].strip())), None)
        name_lines = [l for l in first if l is not time_line and l["x"] < w * 0.5]
        uncertain = []

        name_info = {"name": None, "members": None, "truncated": False}
        if name_lines:
            words = [wd for l in sorted(name_lines, key=lambda l: l["x"]) for wd in l["words"]]
            # a count printed to the right of the name sits in the same band
            words += [wd for l in first if l is not time_line and l not in name_lines for wd in l["words"]]
            words.sort(key=lambda wd: wd["x"])
            name_info = _clean_name(words, img)
        if not name_info["name"]:
            uncertain.append("name")
            name_info["name"] = None

        time_text = time_line["text"].strip() if time_line else None
        if time_text:
            time_text = LOST_COLON_RE.sub(r'\1 \2:\3', time_text)
        if time_text is not None and not TIME_RE.match(time_text):
            uncertain.append("time")
            time_text = None
        elif time_text is None:
            uncertain.append("time")

        unread = 0
        stray = [l for l in rest if l["x"] > w * 0.8 and UNREAD_RE.match(l["text"].strip())
                 and l["cy"] >= top + band]
        if pill:
            m = UNREAD_RE.match(_read_pill(img, pill, recognize))
            unread = int(m.group(1)) if m else None
        elif stray:  # digits where a badge should be: not trusted
            unread = None
        if unread is None:
            uncertain.append("unread")
        rest = [l for l in rest if l not in stray]
        preview_lines = [l for l in rest if l not in first]

        preview = " ".join(l["text"].strip() for l in sorted(preview_lines, key=lambda l: (round(l["y"]), l["x"])))
        row = {
            "name": name_info["name"],
            "preview": preview or None,
            "time": time_text,
            "unread": unread,
        }
        if name_info["members"] is not None:
            row["members"] = name_info["members"]
        if name_info["truncated"]:
            row["truncated_name"] = True
        if top + config.CHATLIST_ROW_MIN_HEIGHT * scale > h:
            row["cut_off"] = True
        if uncertain:
            row["uncertain"] = uncertain
        rows.append(row)
    return rows


def _list_state(main: int) -> Dict:
    """The chat-list hwnds, or a ChatListError saying why the list can't be read now."""
    import ctypes
    user32 = ctypes.windll.user32
    if not main:
        raise ChatListError("not_running", "KakaoTalk main window not found (is KakaoTalk running?)")
    if user32.IsIconic(main):
        raise ChatListError("minimized", "KakaoTalk is minimized; its list can't be read without restoring it")
    if not win32gui.IsWindowVisible(main):
        raise ChatListError("hidden", "KakaoTalk is hidden in the tray; its list can't be read without showing it")
    names = {}

    def _cb(hwnd, _):
        t = win32gui.GetWindowText(hwnd)
        for key in ("LockModeView", "ChatRoomListView", "ChatRoomListCtrl", "SearchListCtrl"):
            if t.startswith(key):
                names[key] = hwnd
        return True

    win32gui.EnumChildWindows(main, _cb, None)
    lock = names.get("LockModeView")
    if lock and win32gui.IsWindowVisible(lock):
        raise ChatListError("locked", "KakaoTalk is locked; unlock it first")
    view = names.get("ChatRoomListView") or _find_chat_list_view(main)
    if not view or not win32gui.IsWindowVisible(view):
        raise ChatListError("not_chat_tab", "The chat tab is not showing (KakaoTalk is on another tab)")
    search = names.get("SearchListCtrl")
    if search and win32gui.IsWindowVisible(search):
        raise ChatListError("search_active", "The chat list is showing search results; clear the search first")
    ctrl = names.get("ChatRoomListCtrl")
    if not ctrl:
        raise ChatListError("list_not_found", "The chat list control was not found")
    return {"view": view, "ctrl": ctrl}


def _scrollable(ctrl: int) -> bool:
    """The list's scroll bar is showing: there are more rooms than fit the screen."""
    found = []

    def _cb(hwnd, _):
        if win32gui.GetParent(hwnd) == ctrl and win32gui.GetClassName(hwnd) == "_EVA_CustomScrollCtrl":
            found.append(win32gui.IsWindowVisible(hwnd))
        return True

    win32gui.EnumChildWindows(ctrl, _cb, None)
    return any(found)


def list_chats(limit: int = 20, unread_only: bool = False) -> Dict:
    """Rows of the chat list's first screen (at most ``limit``; ``has_more`` says more exist).

    Raises ChatListError with a code when the list can't be read (locked, minimized, ...).
    """
    main = win32gui.FindWindow(config.KAKAO_MAIN_WINDOW_CLASS, config.KAKAO_MAIN_WINDOW_TITLE)
    state = _list_state(main)
    img = ocr.grab_window(state["ctrl"])
    if img.width < 50 or img.height < 50:
        raise ChatListError("list_not_visible", "The chat list has no visible area")
    rows = parse_rows(img, screen.dpi_scale(main))
    if not rows:
        raise ChatListError("list_unreadable", "No chat rows were read from the list")
    cut_off = bool(rows[-1].get("cut_off")) or _scrollable(state["ctrl"])
    if unread_only:
        rows = [r for r in rows if r["unread"] != 0]
    shown = rows[:limit]
    return {"chats": shown, "count": len(shown),
            "has_more": len(rows) > limit or cut_off,
            "scope": "visible_screen"}
