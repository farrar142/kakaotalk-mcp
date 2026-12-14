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


class TestLabelMatches:
    @pytest.mark.parametrize("read, nickname", [
        ("홍길동", "홍길동"), ("홍 길 동 ", "홍길동"),
        # OCR slips seen on the VM: one jamo off, a lost first syllable, a badge after the name
        ("새곰달콤", "새콤달콤"), ("두루들들", "두루둘둘"), ("한도인", "한도언"), ("른 고래팝", "푸른 고래밥"),
        ("Sample UserKk", "Sample User"),
    ])
    def test_reads_with_ocr_slips(self, read, nickname):
        assert direct.label_matches(read, nickname)

    @pytest.mark.parametrize("read, nickname", [
        ("다른사람", "홍길동"), ("가나다", "라마"), ("민수", "지호"), ("저는 취미사진가입니다", "취미사진가"),
    ])
    def test_other_names_do_not_match(self, read, nickname):
        assert not direct.label_matches(read, nickname)

    def test_empty_nickname_never_matches(self):
        assert not direct.label_matches("아무개", "  ")
        assert not direct.is_same_nickname("아무개", "  ")


class TestProfileNickname:
    def test_one_jamo_slip_same_length(self):
        assert direct.profile_nickname_matches("최서언", "최서연")

    @pytest.mark.parametrize("read", ["최서", "최서연님", "정서연다", "한도윤"])
    def test_other_names(self, read):
        assert not direct.profile_nickname_matches(read, "최서연")

    def test_white_nickname_read_again_inverted(self):
        img = Image.new("RGB", (300, 600), (40, 160, 90))
        lines = [line("71승卜04", x=126, y=436, w=44, h=10)]
        with patch.object(direct.ocr, "recognize", side_effect=[[line("최서연")], []]) as rec:
            assert "최서연" in direct.profile_readings(img, lines)
        assert rec.call_count == 2


class TestFindAvatars:
    def _shot(self):
        img = Image.new("RGB", (380, 640), (190, 205, 220))
        img.paste(Image.new("RGB", (40, 40), (240, 160, 40)), (16, 212))  # a picture
        img.paste(Image.new("RGB", (40, 40), (60, 90, 60)), (16, 315))  # another
        img.paste(Image.new("RGB", (60, 40), (120, 120, 120)), (60, 212))  # its message, past the gap
        img.paste(Image.new("RGB", (348, 26), (150, 160, 170)), (16, 272))  # a date line across the gap
        img.paste(Image.new("RGB", (40, 22), (90, 90, 90)), (16, 400))  # too short for a picture
        img.paste(Image.new("RGB", (40, 40), (40, 40, 40)), (14, 38))  # header room icon
        return img

    def test_pictures_only(self):
        assert direct.find_avatars(self._shot(), band=(88, 520)) == [(212, 252), (315, 355)]

    def test_band_skips_header(self):
        assert (38, 78) in direct.find_avatars(self._shot())
        assert (38, 78) not in direct.find_avatars(self._shot(), band=(88, 520))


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
        img = Image.new("RGB", (300, 200), (200, 100, 90))
        img.paste(Image.new("RGB", (40, 14), (luma,) * 3), (100, 150))
        return img

    def test_enabled_when_white(self):
        assert direct.button_state([line("1:1오픈채팅", x=100, y=150, w=40)], self._img(255)) == "enabled"

    def test_disabled_when_greyed(self):
        assert direct.button_state([line("1:1오픈채팅", x=100, y=150, w=40)], self._img(150)) == "disabled"

    def test_absent(self):
        assert direct.button_state([line("차단"), line("신고")], self._img(255)) is None

    def test_ocr_spellings(self):
        assert direct.find_button([line("1:1으픈재팅")])["text"] == "1:1으픈재팅"

    def test_word_inside_a_merged_line(self):
        merged = line(":1오픈재팅 프로필 보기", x=70, y=550, w=160)
        merged["words"] = [line(":1오픈재팅", x=70, y=550, w=50), line("프로필", x=160, y=550, w=30),
                           line("보기", x=195, y=550, w=20)]
        assert direct.find_button([merged])["cx"] == 95


def _room_patches(shots_lines, popup_lines, popup_alive=True):
    """Patch the screen/OS layer: the room shows `shots_lines` (the sender labels of
    each scroll step, a picture at each label's `y`); the profile window OCRs as `popup_lines`."""
    steps = iter(shots_lines)
    shown = {}

    def grab(hwnd):
        return shot_with_avatars([(200, 50, 50)] * 3)

    def avatars(shot, scale=1.0, band=None):
        shown.clear()
        for ln in next(steps):
            box = direct.avatar_box(ln)
            shown[box[1]] = ln["text"]
        return [(top, top + 40) for top in shown]

    popup_results = iter([popup_lines])  # then the profile's rows read again: nothing more

    return [
        patch.object(direct.controller, "find_chat_window", return_value=1),
        patch.object(direct.ocr, "grab_window", side_effect=grab),
        patch.object(direct, "find_avatars", side_effect=avatars),
        patch.object(direct, "read_label", side_effect=lambda shot, top, scale=1.0: [shown[top]]),
        patch.object(direct.ocr, "recognize", side_effect=lambda img, scale=2.0: next(popup_results, [])),
        patch.object(direct, "_list_band", return_value=None),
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
        patches = _room_patches([[line("홍길동")]], [line("김철수"), line("1:1오픈채팅")])
        with pytest.raises(direct.DirectChatError) as e:
            _run(lambda: direct.open_direct("방", "홍길동"), patches)
        assert e.value.error_code == "profile_mismatch"

    def test_opens_chat_and_returns_its_title(self):
        patches = _room_patches([[line("홍길동")]], [line("홍길동", y=40), line("1:1오픈채팅", x=100, y=150, w=40)])
        patches.append(patch.object(direct, "_post_click"))
        patches.append(patch.object(direct, "_kakao_windows", return_value=set()))
        patches.append(patch.object(direct, "_wait_new_window", return_value=7))
        patches.append(patch.object(direct.win32gui, "GetWindowText", return_value="홍길동"))
        patches.append(patch.object(direct, "_confirm_own_profile", return_value=True))
        patches.append(patch.object(direct, "_windows_titled", return_value=[]))
        patches.append(patch.object(direct, "button_state", return_value="enabled"))
        result, _ = _run(lambda: direct.open_direct("방", "홍길동"), patches)
        assert result == {"success": True, "room_name": "홍길동", "from_room": "방", "hwnd": 7,
                          "own_profile_confirmed": True}


class TestAlreadyOpen:
    def _patches(self, new_window, titled=(9,), is_direct=True):
        patches = _room_patches([[line("홍길동")]], [line("홍길동", y=40), line("1:1오픈채팅", x=100, y=150, w=40)])
        patches += [
            patch.object(direct, "_post_click"),
            patch.object(direct, "_kakao_windows", return_value=set()),
            patch.object(direct, "_wait_new_window", return_value=new_window),
            patch.object(direct.win32gui, "GetWindowText", return_value="홍길동"),
            patch.object(direct, "button_state", return_value="enabled"),
            patch.object(direct, "_confirm_own_profile", return_value=False),
            patch.object(direct, "_windows_titled", return_value=list(titled)),
            patch.object(direct, "is_direct_with", return_value=is_direct),
        ]
        return patches

    def test_existing_window_is_used_after_one_press(self):
        result, mocks = _run(lambda: direct.open_direct("방", "홍길동"), self._patches(None))
        assert result == {"success": True, "room_name": "홍길동", "from_room": "방", "hwnd": 9, "already_open": True}
        assert mocks[-8].call_count == 1  # _post_click: pressed once, not retried

    def test_same_title_window_of_someone_else_is_not_used(self):
        with pytest.raises(direct.DirectChatError) as e:
            _run(lambda: direct.open_direct("방", "홍길동"), self._patches(None, is_direct=False))
        assert e.value.error_code == "direct_not_confirmed"

    def test_two_windows_with_that_title(self):
        with pytest.raises(direct.DirectChatError) as e:
            _run(lambda: direct.open_direct("방", "홍길동"), self._patches(None, titled=(8, 9)))
        assert (e.value.error_code, e.value.extra) == ("ambiguous_chat_window", {"windows": 2})

    def test_new_window_wins(self):
        result, _ = _run(lambda: direct.open_direct("방", "홍길동"), self._patches(7, titled=()))
        assert result["hwnd"] == 7 and result["own_profile_confirmed"] is False and "already_open" not in result


class TestHeader:
    def _header(self, picture_color, count_width):
        img = Image.new("RGB", (380, 640), (190, 205, 220))
        img.paste(Image.new("RGB", (40, 40), picture_color), (14, 38))
        img.paste(Image.new("RGB", (10, 12), (60, 60, 60)), (67, 62))  # person icon
        img.paste(Image.new("RGB", (count_width, 10), (60, 60, 60)), (81, 63))  # the count
        return img

    def test_one_digit_count(self):
        assert direct.few_members(self._header((200, 50, 50), 6))
        assert not direct.few_members(self._header((200, 50, 50), 27))  # e.g. 1426

    def test_header_picture_must_be_theirs(self):
        theirs = Image.new("RGB", (40, 40), (200, 50, 50))
        assert direct.is_direct_with(self._header((200, 50, 50), 6), theirs)
        assert not direct.is_direct_with(self._header((30, 30, 200), 6), theirs)
        assert not direct.is_direct_with(self._header((200, 50, 50), 20), theirs)  # a group


class TestOwnProfileDialog:
    def _patches(self, dialog_closes=True):
        alive = {"open": True}

        def click(hwnd, x, y):
            if dialog_closes:
                alive["open"] = False
        return [
            patch.object(direct, "_kakao_windows", return_value={7, 8}),
            patch.object(direct, "_owner", side_effect=lambda h: 7 if h == 8 else 0),
            patch.object(direct.win32gui, "GetWindowText", side_effect=lambda h: "프로필 설정" if h == 8 else "홍길동"),
            patch.object(direct.win32gui, "IsWindow", side_effect=lambda h: alive["open"]),
            patch.object(direct.win32gui, "IsWindowVisible", side_effect=lambda h: alive["open"]),
            patch.object(direct, "_size", return_value=(300, 307)),
            patch.object(direct, "px", side_effect=lambda h, v: v),
            patch.object(direct, "_post_click", side_effect=click),
            patch.object(direct.time, "sleep"),
        ]

    def test_confirms_preselected_profile(self):
        result, mocks = _run(lambda: direct._confirm_own_profile(7), self._patches())
        assert result is True
        mocks[7].assert_called_once_with(8, 136, 266)  # "확인", left of the center

    def test_dialog_that_stays_is_an_error(self):
        with patch.object(direct, "_wait_for", side_effect=lambda pred, timeout=5.0: pred()):
            with pytest.raises(direct.DirectChatError) as e:
                _run(lambda: direct._confirm_own_profile(7), self._patches(dialog_closes=False))
        assert e.value.error_code == "profile_dialog_open"

    def test_no_dialog(self):
        with patch.object(direct, "_kakao_windows", return_value=set()),              patch.object(direct, "_wait_for", side_effect=lambda pred, timeout=5.0: pred()):
            assert direct._confirm_own_profile(7) is False

    def test_owned_window_is_not_the_chat(self):
        with patch.object(direct.win32gui, "GetClassName", return_value=direct.config.KAKAO_CHAT_WINDOW_CLASS),              patch.object(direct.win32gui, "GetWindowText", return_value="프로필 설정"),              patch.object(direct, "_owner", return_value=7):
            assert not direct._is_chat_window(8)


class TestSendDirect:
    def test_sends_in_the_opened_chat(self):
        with patch.object(direct, "open_direct", return_value={"success": True, "room_name": "홍길동", "hwnd": 7}), \
             patch.object(direct, "_windows_titled", return_value=[7]), \
             patch.object(direct.controller, "send_message_to_room", return_value={"success": True}) as send:
            assert direct.send_direct("방", "홍길동", "안녕하세요")["sent"] is True
            send.assert_called_once_with("홍길동", "안녕하세요")

    def test_two_windows_with_the_title_sends_nothing(self):
        with patch.object(direct, "open_direct", return_value={"success": True, "room_name": "홍길동", "hwnd": 7}), \
             patch.object(direct, "_windows_titled", return_value=[5, 7]), \
             patch.object(direct.controller, "send_message_to_room") as send:
            assert direct.send_direct("방", "홍길동", "t")["error_code"] == "ambiguous_chat_window"
            send.assert_not_called()

    def test_title_now_names_another_window_sends_nothing(self):
        with patch.object(direct, "open_direct", return_value={"success": True, "room_name": "홍길동", "hwnd": 7}), \
             patch.object(direct, "_windows_titled", return_value=[5]), \
             patch.object(direct.controller, "send_message_to_room") as send:
            assert direct.send_direct("방", "홍길동", "t")["error_code"] == "ambiguous_chat_window"
            send.assert_not_called()

    def test_send_check_is_passed_on(self):
        with patch.object(direct, "open_direct", return_value={"success": True, "room_name": "홍길동", "hwnd": 7}), \
             patch.object(direct, "_windows_titled", return_value=[7]), \
             patch.object(direct.controller, "send_message_to_room",
                          return_value={"success": False, "error": "x", "error_code": "not_posted"}):
            assert direct.send_direct("방", "홍길동", "t")["error_code"] == "not_posted"
        with patch.object(direct, "open_direct", return_value={"success": True, "room_name": "홍길동", "hwnd": 7}), \
             patch.object(direct, "_windows_titled", return_value=[7]), \
             patch.object(direct.controller, "send_message_to_room", return_value={"success": True, "verified": True}):
            assert direct.send_direct("방", "홍길동", "t")["verified"] is True

    def test_open_failure_sends_nothing(self):
        with patch.object(direct, "open_direct", return_value={"success": False, "error": "x"}), \
             patch.object(direct.controller, "send_message_to_room") as send:
            assert direct.send_direct("방", "홍길동", "t")["success"] is False
            send.assert_not_called()
