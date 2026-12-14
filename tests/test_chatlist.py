"""Tests for the chat-list reader that don't need a running KakaoTalk."""
import os
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw, ImageFont

from kakao_mcp import chatlist, ocr

FONT_DIR = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
PILL = (255, 122, 107)
W, H, PITCH = 325, 408, 70


def _korean_ocr_missing():
    try:
        ocr.recognize(Image.new("RGB", (40, 40), "white"))
    except RuntimeError as e:
        if "Korean OCR language" not in str(e):
            raise
        return True
    return False


# Only for tests that look at what the real OCR reads; CI runners have no Korean OCR
needs_korean_ocr = pytest.mark.skipif(_korean_ocr_missing(), reason="Korean OCR language is not installed")


def _font(name, size):
    try:
        return ImageFont.truetype(os.path.join(FONT_DIR, name), size)
    except OSError:
        pytest.skip(f"font {name} not available")


def _draw_list(rows, height=H):
    """Invented rows: (name, count or None, time, preview, unread or None)."""
    img = Image.new("RGB", (W, height), "white")
    d = ImageDraw.Draw(img)
    bold, small = _font("malgunbd.ttf", 14), _font("malgun.ttf", 12)
    for i, (name, count, time, preview, unread) in enumerate(rows):
        top = 10 + i * PITCH
        d.ellipse((16, top + 4, 62, top + 50), fill=(200, 210, 220))
        d.text((78, top), name, font=bold, fill=(20, 20, 20))
        if count:
            d.text((78 + d.textlength(name, font=bold) + 8, top + 2), count, font=small, fill=(150, 150, 150))
        d.text((250, top + 2), time, font=small, fill=(110, 110, 110))
        d.text((78, top + 24), preview, font=small, fill=(110, 110, 110))
        if unread:
            d.rounded_rectangle((276, top + 24, 306, top + 42), radius=9, fill=PILL)
            d.text((283, top + 25), unread, font=small, fill="white")
    return img


def _line(text, x, y, w=40, h=12, words=None):
    return {"text": text, "x": x, "y": y, "w": w, "h": h, "cx": x + w / 2, "cy": y + h / 2,
            "words": words or [{"text": t, "x": x, "y": y, "w": w, "h": h} for t in text.split()]}


class TestLostColon:
    def test_restored(self):
        assert chatlist.LOST_COLON_RE.sub(r"\1 \2:\3", "오후 308") == "오후 3:08"
        assert chatlist.LOST_COLON_RE.sub(r"\1 \2:\3", "오전 1105") == "오전 11:05"

    def test_time_formats(self):
        for t in ("오후 3:08", "어제", "12월 3일", "2025. 3. 4"):
            assert chatlist.TIME_RE.match(t), t
        assert not chatlist.TIME_RE.match("감삼다")


class TestParseRows:
    def _rows(self, rows, **kw):
        return chatlist.parse_rows(_draw_list(rows, **kw))

    @needs_korean_ocr
    def test_fields_of_each_row(self):
        rows = self._rows([
            ("테스트 모임", "12", "오후 3:08", "내일 일정 확인해 주세요", "7"),
            ("가나다", None, "어제", "사진을 보냈습니다", None),
            ("호두나무 모임", None, "9월 3일", "알겠습니다", "104"),
        ])
        assert [r["name"] for r in rows] == ["테스트 모임", "가나다", "호두나무 모임"]
        assert [r["unread"] for r in rows] == [7, 0, 104]
        assert [r["time"] for r in rows] == ["오후 3:08", "어제", "9월 3일"]
        assert "members" not in rows[1]
        assert rows[1]["preview"].startswith("사진을")
        assert not any("uncertain" in r for r in rows)

    @needs_korean_ocr
    def test_one_row_per_room_even_with_a_long_preview(self):
        rows = self._rows([("가나다", None, "어제", "아주 " * 12 + "긴 미리보기", None),
                           ("호두나무 모임", None, "어제", "짧음", None)])
        assert [r["name"] for r in rows] == ["가나다", "호두나무 모임"]

    def test_empty_list(self):
        img = Image.new("RGB", (W, H), "white")
        assert chatlist.parse_rows(img, recognize=lambda _i, scale=1.0: []) == []

    def test_last_row_cut_off_by_the_edge(self):
        lines = [_line("가나다", 78, 10), _line("어제", 270, 12), _line("하나", 78, 34),
                 _line("호두", 78, 10 + PITCH), _line("어제", 270, 12 + PITCH)]
        img = Image.new("RGB", (W, PITCH + 30), "white")
        rows = chatlist.parse_rows(img, recognize=lambda _i, scale=1.0: lines)
        assert [r["name"] for r in rows] == ["가나다", "호두"]
        assert not rows[0].get("cut_off")
        assert rows[-1]["cut_off"] is True


class TestUncertain:
    def _parse(self, lines, img=None):
        img = img or Image.new("RGB", (W, H), "white")
        return chatlist.parse_rows(img, recognize=lambda i, scale=1.0: lines if i.size == img.size else [])

    def test_unreadable_time_is_not_guessed(self):
        rows = self._parse([_line("가나다", 80, 20, 60), _line("후 3:0", 250, 22), _line("안녕", 80, 44)])
        assert rows[0]["time"] is None and "time" in rows[0]["uncertain"]

    def test_missing_name_is_null(self):
        rows = self._parse([_line("오후 3:08", 250, 22), _line("안녕", 80, 44)])
        assert rows[0]["name"] is None and "name" in rows[0]["uncertain"]

    def test_badge_without_digits_is_unreadable_not_zero(self):
        img = Image.new("RGB", (W, H), "white")
        ImageDraw.Draw(img).rounded_rectangle((276, 44, 306, 62), radius=9, fill=PILL)
        rows = self._parse([_line("가나다", 80, 20, 60), _line("오후 3:08", 250, 22), _line("안녕", 80, 44)], img)
        assert rows[0]["unread"] is None and "unread" in rows[0]["uncertain"]

    def test_digits_without_badge_is_unreadable(self):
        rows = self._parse([_line("가나다", 80, 20, 60), _line("오후 3:08", 250, 22),
                            _line("안녕", 80, 44), _line("5", 285, 46, 8)])
        assert rows[0]["unread"] is None

    def test_truncated_name_flagged(self):
        rows = self._parse([_line("긴 이름의 방 (...", 80, 20, 100), _line("어제", 270, 22), _line("안녕", 80, 44)])
        assert rows[0]["truncated_name"] is True


def _state(**visible):
    """Patch the window checks: names -> (class text) of children, ``visible`` -> hwnd visibility."""
    children = {"LockModeView_1": 1, "ChatRoomListView_1": 2, "ChatRoomListCtrl_1": 3, "SearchListCtrl_1": 4}
    vis = {1: False, 2: True, 3: True, 4: False}
    vis.update({{"lock": 1, "view": 2, "ctrl": 3, "search": 4}[k]: v for k, v in visible.items()})
    patches = [
        patch.object(chatlist.win32gui, "EnumChildWindows",
                     side_effect=lambda _m, cb, _x: [cb(h, None) for h in children.values()]),
        patch.object(chatlist.win32gui, "GetWindowText",
                     side_effect=lambda h: next(n for n, v in children.items() if v == h)),
        patch.object(chatlist.win32gui, "IsWindowVisible",
                     side_effect=lambda h: True if h == 99 else vis[h]),
        patch("ctypes.windll.user32.IsIconic", return_value=False),
    ]
    return patches


class TestListState:
    def _call(self, **kw):
        ps = _state(**kw)
        for p in ps:
            p.start()
        try:
            return chatlist._list_state(99)
        finally:
            for p in ps:
                p.stop()

    def test_readable(self):
        assert self._call()["ctrl"] == 3

    @pytest.mark.parametrize("kw,code", [
        ({"lock": True}, "locked"),
        ({"view": False}, "not_chat_tab"),
        ({"search": True}, "search_active"),
    ])
    def test_reasons(self, kw, code):
        with pytest.raises(chatlist.ChatListError) as e:
            self._call(**kw)
        assert e.value.code == code

    def test_not_running(self):
        with pytest.raises(chatlist.ChatListError) as e:
            chatlist._list_state(0)
        assert e.value.code == "not_running"

    def test_minimized_and_tray(self):
        with patch("ctypes.windll.user32.IsIconic", return_value=True):
            with pytest.raises(chatlist.ChatListError) as e:
                chatlist._list_state(99)
        assert e.value.code == "minimized"
        with patch("ctypes.windll.user32.IsIconic", return_value=False), \
                patch.object(chatlist.win32gui, "IsWindowVisible", return_value=False):
            with pytest.raises(chatlist.ChatListError) as e:
                chatlist._list_state(99)
        assert e.value.code == "hidden"


class TestListChats:
    ROWS = [{"name": "a", "unread": 0}, {"name": "b", "unread": 3}, {"name": "c", "unread": None},
            {"name": "d", "unread": 1, "cut_off": True}]

    def _run(self, scrollable=False, **kw):
        with patch.object(chatlist.win32gui, "FindWindow", return_value=99), \
                patch.object(chatlist, "_list_state", return_value={"ctrl": 3}),                 patch.object(chatlist, "_scrollable", return_value=scrollable), \
                patch.object(chatlist.ocr, "grab_window", return_value=Image.new("RGB", (W, H))), \
                patch.object(chatlist.screen, "dpi_scale", return_value=1.0), \
                patch.object(chatlist, "parse_rows", return_value=[dict(r) for r in self.ROWS]):
            return chatlist.list_chats(**kw)

    def test_unread_only_keeps_unreadable_counts(self):
        assert [r["name"] for r in self._run(unread_only=True)["chats"]] == ["b", "c", "d"]

    def test_limit_and_has_more(self):
        res = self._run(limit=2)
        assert res["count"] == 2 and res["has_more"] is True

    def test_cut_off_row_means_more(self):
        assert self._run(limit=10)["has_more"] is True

    def test_scroll_bar_means_more(self):
        with patch.object(self, "ROWS", [{"name": "a", "unread": 0}]):
            assert self._run(scrollable=True)["has_more"] is True
            assert self._run(scrollable=False)["has_more"] is False
