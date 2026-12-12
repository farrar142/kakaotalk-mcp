"""Tests for the open chat 1:1 helpers; screen elements are faked (no KakaoTalk needed)."""
from unittest.mock import patch

import pytest
from PIL import Image

from kakao_mcp import direct


def line(text, x=60, y=100, w=60, h=14):
    return {"text": text, "x": x, "y": y, "w": w, "h": h, "cx": x + w / 2, "cy": y + h / 2}


def shot_with_avatars(colors):
    """A 420x600 white shot; picture i (at the label y of `line(y=100 + 100*i)`) filled with colors[i]."""
    img = Image.new("RGB", (420, 600), (255, 255, 255))
    for i, color in enumerate(colors):
        box = direct.avatar_box(line("x", y=100 + 100 * i))
        img.paste(Image.new("RGB", (box[2] - box[0], box[3] - box[1]), color), box[:2])
    return img


class TestNicknameLines:
    def test_exact_and_ocr_noise(self):
        lines = [line("홍길동"), line("홍 길 동 ", y=200), line("홍길동님 안녕하세요", y=300)]
        assert [ln["y"] for ln in direct.nickname_lines(lines, "홍길동", 420)] == [100, 200]

    def test_message_text_containing_nickname_is_not_a_label(self):
        assert direct.nickname_lines([line("저는 외주개발자입니다")], "외주개발자", 420) == []

    def test_own_messages_on_the_right_ignored(self):
        assert direct.nickname_lines([line("홍길동", x=300)], "홍길동", 420) == []

    def test_empty_nickname_never_matches(self):
        assert not direct.is_same_nickname("아무개", "  ")


class TestGroupSenders:
    def test_same_picture_is_one_person(self):
        labels = [line("a", y=100), line("a", y=200)]
        groups = direct.group_senders(shot_with_avatars([(200, 50, 50), (200, 50, 50)]), labels)
        assert [len(g) for g in groups] == [2]

    def test_different_pictures_are_candidates(self):
        labels = [line("a", y=100), line("a", y=200)]
        groups = direct.group_senders(shot_with_avatars([(200, 50, 50), (30, 30, 200)]), labels)
        assert len(groups) == 2


class TestButtonState:
    def _img(self, luma):
        img = Image.new("RGB", (300, 200), (255, 255, 255))
        img.paste(Image.new("RGB", (40, 14), (luma,) * 3), (100, 150))
        return img

    def test_enabled_when_dark(self):
        assert direct.button_state([line("1:1 채팅", x=100, y=150, w=40)], self._img(40)) == "enabled"

    def test_disabled_when_greyed(self):
        assert direct.button_state([line("1:1 채팅", x=100, y=150, w=40)], self._img(200)) == "disabled"

    def test_absent(self):
        assert direct.button_state([line("차단"), line("신고")], self._img(40)) is None


def _room_patches(shots_lines, popup_lines, popup_alive=True):
    """Patch the screen/OS layer: the room shows `shots_lines` (one OCR result per scroll step)."""
    results = iter(shots_lines)
    popup_results = iter([popup_lines])
    recognized = {"room": results, "popup": popup_results}

    state = {"now": "room"}

    def grab(hwnd):
        state["now"] = "room" if hwnd == 1 else "popup"
        return shot_with_avatars([(200, 50, 50)] * 3)

    def recognize(img):
        return next(recognized[state["now"]])

    return [
        patch.object(direct.controller, "find_chat_window", return_value=1),
        patch.object(direct.ocr, "grab_window", side_effect=grab),
        patch.object(direct.ocr, "recognize", side_effect=recognize),
        patch.object(direct, "dpi_scale", return_value=1.0),
        patch.object(direct, "_size", return_value=(420, 600)),
        patch.object(direct, "_post_wheel"),
        patch.object(direct.time, "sleep"),
        patch.object(direct, "_open_profile", return_value=2),
        patch.object(direct.win32gui, "IsWindow", return_value=popup_alive),
        patch.object(direct, "_close"),
    ]


def _run(fn, patches):
    from contextlib import ExitStack
    with ExitStack() as stack:
        mocks = [stack.enter_context(p) for p in patches]
        return fn(), mocks


class TestOpenDirect:
    def test_room_not_open(self):
        with patch.object(direct.controller, "find_chat_window", return_value=None):
            assert "not found" in direct.open_direct("방", "홍길동")["error"]

    def test_not_found_after_scrolling_to_the_top(self):
        patches = _room_patches([[line("다른사람")]] * 10, [])
        # the view never moves (same picture): stops at the top
        with pytest.raises(direct.DirectChatError) as e:
            _run(lambda: direct.open_direct("방", "홍길동"), patches)
        assert e.value.error_code == "nickname_not_found"

    def test_ambiguous_nickname_reports_candidates(self):
        labels = [line("홍길동", y=100), line("홍길동", y=200)]
        patches = _room_patches([labels], [])
        patches[1] = patch.object(direct.ocr, "grab_window", side_effect=lambda h: shot_with_avatars(
            [(200, 50, 50), (30, 30, 200)]))
        with pytest.raises(direct.DirectChatError) as e:
            _run(lambda: direct.open_direct("방", "홍길동"), patches)
        assert (e.value.error_code, e.value.extra) == ("ambiguous_nickname", {"candidates": 2})

    def test_no_button_means_1on1_not_allowed(self):
        patches = _room_patches([[line("홍길동")]], [line("홍길동"), line("신고")])
        with pytest.raises(direct.DirectChatError) as e:
            _run(lambda: direct.open_direct("방", "홍길동"), patches)
        assert e.value.error_code == "direct_not_allowed"
        assert "1:1 not allowed in this room" in str(e.value)

    def test_profile_of_someone_else_is_not_pressed(self):
        patches = _room_patches([[line("홍길동")]], [line("김철수"), line("1:1 채팅")])
        with pytest.raises(direct.DirectChatError) as e:
            _run(lambda: direct.open_direct("방", "홍길동"), patches)
        assert e.value.error_code == "profile_mismatch"

    def test_opens_chat_and_returns_its_title(self):
        patches = _room_patches([[line("홍길동")]], [line("홍길동", y=40), line("1:1 채팅", x=100, y=150, w=40)])
        patches.append(patch.object(direct, "_post_click"))
        patches.append(patch.object(direct, "_kakao_windows", return_value=set()))
        patches.append(patch.object(direct, "_wait_new_window", return_value=7))
        patches.append(patch.object(direct.win32gui, "GetWindowText", return_value="홍길동"))
        patches.append(patch.object(direct.ocr, "line_darkness", return_value=40))
        result, _ = _run(lambda: direct.open_direct("방", "홍길동"), patches)
        assert result == {"success": True, "room_name": "홍길동", "from_room": "방"}


class TestSendDirect:
    def test_sends_in_the_opened_chat(self):
        with patch.object(direct, "open_direct", return_value={"success": True, "room_name": "홍길동"}), \
             patch.object(direct.controller, "send_message_to_room", return_value={"success": True}) as send:
            assert direct.send_direct("방", "홍길동", "안녕하세요")["sent"] is True
            send.assert_called_once_with("홍길동", "안녕하세요")

    def test_open_failure_sends_nothing(self):
        with patch.object(direct, "open_direct", return_value={"success": False, "error": "x"}), \
             patch.object(direct.controller, "send_message_to_room") as send:
            assert direct.send_direct("방", "홍길동", "t")["success"] is False
            send.assert_not_called()
