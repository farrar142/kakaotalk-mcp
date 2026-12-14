"""Tests for the chat history store and the CRLF clipboard format."""
from kakao_mcp import history
from kakao_mcp.parser import parse_chat_text

# KakaoTalk 26.x: records end with CRLF, line breaks inside a message are LF
CRLF_SAMPLE = (
    "2026년 10월 28일 수요일\r\n"
    "[봇] [오후 11:59] 어서오세요 \n공지 확인 부탁드려요\r\n"
    "2026년 10월 29일 목요일\r\n"
    "새봄님이 들어왔습니다.\r\n"
    "[달빛K] [오전 12:05] 반가워요\r\n"
    "[달빛K] [오전 12:05] ㅋㅋ\r\n"
    "[달빛K] [오전 12:05] ㅋㅋ\r\n"
    "[새봄] [오후 12:30] 점심!\r\n"
)


def _store(tmp_path):
    return history.HistoryStore(tmp_path / "h.db")


class TestCrlfParsing:
    def test_dates_and_24h_times(self):
        msgs = parse_chat_text(CRLF_SAMPLE)["messages"]
        assert [(m["date"], m["time24"]) for m in msgs] == [
            ("2026-10-28", "23:59"), ("2026-10-29", "00:05"), ("2026-10-29", "00:05"),
            ("2026-10-29", "00:05"), ("2026-10-29", "12:30")]

    def test_multiline_text_kept(self):
        assert parse_chat_text(CRLF_SAMPLE)["messages"][0]["text"] == "어서오세요\n공지 확인 부탁드려요"

    def test_system_lines_are_not_message_text(self):
        parsed = parse_chat_text(CRLF_SAMPLE)
        assert parsed["system"] == [{"date": "2026-10-29", "text": "새봄님이 들어왔습니다."}]
        assert all("들어왔습니다" not in m["text"] for m in parsed["messages"])

    def test_messages_before_first_separator_are_undated(self):
        msgs = parse_chat_text("[a] [오전 9:00] hi\r\n")["messages"]
        assert msgs[0]["date"] is None


class TestHistoryStore:
    def test_save_is_idempotent_and_keeps_repeats(self, tmp_path):
        store = _store(tmp_path)
        msgs = parse_chat_text(CRLF_SAMPLE)["messages"]
        assert store.save("room", msgs) == {"new": 5, "known": 0, "undated": 0}
        assert store.save("room", msgs) == {"new": 0, "known": 5, "undated": 0}
        assert [r["text"] for r in store.search("room")].count("ㅋㅋ") == 2

    def test_undated_not_stored(self, tmp_path):
        store = _store(tmp_path)
        assert store.save("room", parse_chat_text("[a] [오전 9:00] hi\r\n")["messages"])["undated"] == 1
        assert store.search() == []

    def test_latest_n_oldest_first(self, tmp_path):
        store = _store(tmp_path)
        store.save("room", parse_chat_text(CRLF_SAMPLE)["messages"])
        rows = store.search("room", limit=2)
        assert [r["text"] for r in rows] == ["ㅋㅋ", "점심!"]

    def test_filters(self, tmp_path):
        store = _store(tmp_path)
        store.save("room", parse_chat_text(CRLF_SAMPLE)["messages"])
        store.save("other", parse_chat_text(CRLF_SAMPLE.replace("점심!", "저녁!").replace("반가워요", "안녕"))["messages"])
        assert len(store.search("room", date="2026-10-28")) == 1
        assert len(store.search("room", date_from="2026-10-29", date_to="2026-10-29")) == 4
        assert [r["room"] for r in store.search(keyword="점심")] == ["room"]
        assert len(store.search("room", sender="달빛")) == 3
        assert store.search(keyword="%") == []  # LIKE wildcards are literal

    def test_recorded_rooms(self, tmp_path):
        store = _store(tmp_path)
        store.set_recorded("a", 60)
        store.set_recorded("a", 120)
        store.mark_sync("a", 3, None)
        [row] = store.recorded()
        assert (row["room"], row["interval_sec"], row["last_new"]) == ("a", 120, 3)
        assert store.unset_recorded() == 1
        assert store.recorded() == []


class TestWrongRoomCopy:
    def _msgs(self, n, sender="a"):
        lines = ["2026년 10월 29일 목요일"] + [f"[{sender}] [오후 3:{i:02d}] 메시지 {i}" for i in range(n)]
        return parse_chat_text("\r\n".join(lines) + "\r\n")["messages"]

    def test_copy_of_another_room_is_rejected(self, tmp_path):
        store = _store(tmp_path)
        store.save("dev", self._msgs(20))
        store.save("insider", self._msgs(3, sender="other"))
        result = store.save("insider", self._msgs(20))
        assert result["new"] == 0 and "'dev'" in result["rejected"]
        assert len(store.search("insider")) == 3

    def test_new_room_sharing_one_crosspost_is_saved(self, tmp_path):
        store = _store(tmp_path)
        store.save("dev", self._msgs(20))
        msgs = self._msgs(1) + self._msgs(10, sender="b")
        assert store.save("vibe", msgs)["new"] == 11

    def test_recopy_of_same_room_is_fine(self, tmp_path):
        store = _store(tmp_path)
        store.save("dev", self._msgs(20))
        assert "rejected" in store.save("other", self._msgs(20))  # a copy of "dev" under another name
        assert store.save("dev", self._msgs(20))["known"] == 20


class TestRecorderInterval:
    def test_minimum_interval_is_10s(self, tmp_path, monkeypatch):
        st = _store(tmp_path)
        rec = history.HistoryRecorder(st)
        monkeypatch.setattr(history, "capture", lambda room: {"success": True, "new": 0})
        monkeypatch.setattr(rec, "ensure_running", lambda: None)
        rec.add(["a", "b"], 3)
        rec.add(["c"], 10)
        assert {r["room"]: r["interval_sec"] for r in st.recorded()} == {"a": 10, "b": 10, "c": 10}

    def test_tick_is_well_under_minimum(self):
        assert history.TICK_SEC * 5 <= history.MIN_INTERVAL_SEC


class TestCaptureTiming:
    def test_logs_lock_wait_and_hold(self, tmp_path, monkeypatch):
        logs = []
        monkeypatch.setattr(history, "store", _store(tmp_path))
        monkeypatch.setattr(history.controller, "_log", logs.append)
        monkeypatch.setattr(history.controller, "find_chat_window", lambda room: object())
        monkeypatch.setattr(history.controller, "read_chat_messages",
                            lambda room: {"success": True, "raw_text": CRLF_SAMPLE})
        r = history.capture("a")
        assert r["success"] and r["new"] == 5
        assert len(logs) == 1 and logs[0].startswith("History capture 'a': lock wait ")

    def test_unopenable_room_still_logs(self, monkeypatch):
        logs = []
        monkeypatch.setattr(history.controller, "_log", logs.append)
        monkeypatch.setattr(history.controller, "find_chat_window", lambda room: None)
        monkeypatch.setattr(history.controller, "search_and_open_room", lambda room: {"success": False})
        r = history.capture("x")
        assert not r["success"] and "could not be opened" in r["error"] and len(logs) == 1


class TestCaptureBackgroundFlag:
    def _capture(self, monkeypatch, tmp_path, read):
        monkeypatch.setattr(history, "store", _store(tmp_path))
        monkeypatch.setattr(history.controller, "_log", lambda m: None)
        monkeypatch.setattr(history.controller, "find_chat_window", lambda room: object())
        monkeypatch.setattr(history.controller, "read_chat_messages", lambda room: read)
        return history.capture("a")

    def test_background_copy(self, monkeypatch, tmp_path):
        r = self._capture(monkeypatch, tmp_path, {"success": True, "raw_text": CRLF_SAMPLE, "background": True})
        assert r["success"] and r["background"] is True

    def test_foreground_fallback(self, monkeypatch, tmp_path):
        r = self._capture(monkeypatch, tmp_path, {"success": True, "raw_text": CRLF_SAMPLE})
        assert r["success"] and r["background"] is False

    def test_failed_read_counts_as_failed_copy(self, monkeypatch, tmp_path):
        r = self._capture(monkeypatch, tmp_path, {"success": False, "error": "x", "raw_text": ""})
        assert not r["success"] and r["background"] is False

    def test_unopenable_room_has_no_flag(self, monkeypatch):
        monkeypatch.setattr(history.controller, "_log", lambda m: None)
        monkeypatch.setattr(history.controller, "find_chat_window", lambda room: None)
        monkeypatch.setattr(history.controller, "search_and_open_room", lambda room: {"success": False})
        assert "background" not in history.capture("x")


class TestCopyHealth:
    def _health(self, tmp_path, monkeypatch, now=100000.0):
        exits, logs = [], []
        monkeypatch.setattr(history.controller, "_log", logs.append)
        clock = {"t": now}
        h = history.CopyHealth(marker=tmp_path / "self_restart.txt", exit_fn=exits.append, now=lambda: clock["t"])
        return h, exits, logs, clock

    def _fail(self, h, rooms, times):
        for i in range(times):
            h.record(rooms[i % len(rooms)], False)

    def test_restarts_after_failures_in_several_rooms(self, tmp_path, monkeypatch):
        h, exits, logs, _ = self._health(tmp_path, monkeypatch)
        self._fail(h, ["a", "b", "c"], history.SELF_RESTART_FAILS - 1)
        assert exits == []
        h.record("a", False)
        assert exits == [history.SELF_RESTART_EXIT_CODE]
        assert (tmp_path / "self_restart.txt").read_text(encoding="utf-8").strip() == "100000"

    def test_one_room_failing_is_not_enough(self, tmp_path, monkeypatch):
        h, exits, _, _ = self._health(tmp_path, monkeypatch)
        self._fail(h, ["a"], history.SELF_RESTART_FAILS * 3)
        assert exits == []

    def test_a_background_success_resets(self, tmp_path, monkeypatch):
        h, exits, _, _ = self._health(tmp_path, monkeypatch)
        self._fail(h, ["a", "b", "c"], history.SELF_RESTART_FAILS - 1)
        h.record("b", True)
        self._fail(h, ["a", "b", "c"], history.SELF_RESTART_FAILS - 1)
        assert exits == []

    def test_no_copy_tried_is_ignored(self, tmp_path, monkeypatch):
        h, exits, _, _ = self._health(tmp_path, monkeypatch)
        self._fail(h, ["a", "b", "c"], history.SELF_RESTART_FAILS - 1)
        h.record("d", None)
        h.record("a", False)
        assert exits == [history.SELF_RESTART_EXIT_CODE]

    def test_no_second_restart_within_the_gap(self, tmp_path, monkeypatch):
        h, exits, logs, clock = self._health(tmp_path, monkeypatch)
        (tmp_path / "self_restart.txt").write_text(f"{clock['t'] - 60:.0f}\n", encoding="utf-8")
        self._fail(h, ["a", "b", "c"], history.SELF_RESTART_FAILS * 2)
        assert exits == []
        assert sum("not restarting" in m for m in logs) == 1
        clock["t"] += history.SELF_RESTART_MIN_GAP_SEC
        h.record("a", False)
        assert exits == [history.SELF_RESTART_EXIT_CODE]

    def test_unreadable_marker_allows_restart(self, tmp_path, monkeypatch):
        h, exits, _, _ = self._health(tmp_path, monkeypatch)
        (tmp_path / "self_restart.txt").write_text("garbage", encoding="utf-8")
        self._fail(h, ["a", "b", "c"], history.SELF_RESTART_FAILS)
        assert exits == [history.SELF_RESTART_EXIT_CODE]

    def test_recorder_reports_each_capture(self, tmp_path, monkeypatch):
        seen = []
        monkeypatch.setattr(history, "watchdog", FakeWatchdog())

        class Health:
            def record(self, room, background):
                seen.append((room, background))
                rec._stop.set()

        st = _store(tmp_path)
        st.set_recorded("a", 10)
        rec = history.HistoryRecorder(st, health=Health())
        monkeypatch.setattr(history, "TICK_SEC", 0.01)
        monkeypatch.setattr(history.controller, "_log", lambda m: None)
        monkeypatch.setattr(history, "capture", lambda room: {"success": True, "new": 0, "background": False})
        rec._loop()
        assert seen == [("a", False)]


class FakeWatchdog:
    def __init__(self, event=None, trouble=False):
        self.event, self.trouble = event, trouble

    def check(self, rooms):
        return self.event


class TestCopyHealthWithWatchdog:
    def _run(self, tmp_path, monkeypatch, wd):
        calls = []

        class Health:
            def reset(self):
                calls.append("reset")

            def record(self, room, background):
                calls.append(background)
                rec._stop.set()

        st = _store(tmp_path)
        st.set_recorded("a", 10)
        rec = history.HistoryRecorder(st, health=Health())
        monkeypatch.setattr(history, "TICK_SEC", 0.01)
        monkeypatch.setattr(history, "watchdog", wd)
        monkeypatch.setattr(history.controller, "_log", lambda m: None)
        monkeypatch.setattr(history, "capture", lambda room: {"success": True, "new": 0, "background": False})
        rec._loop()
        return calls

    def test_failed_copy_counts_while_kakaotalk_is_fine(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, FakeWatchdog()) == [False]

    def test_not_counted_while_kakaotalk_is_in_trouble(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, FakeWatchdog(trouble=True)) == ["reset", None]

    def test_watchdog_recovery_resets_the_count(self, tmp_path, monkeypatch):
        assert self._run(tmp_path, monkeypatch, FakeWatchdog(event={"success": True})) == ["reset", None]

    def test_a_failing_watchdog_does_not_block_the_count(self, tmp_path, monkeypatch):
        class Broken(FakeWatchdog):
            def check(self, rooms):
                raise RuntimeError("x")
        assert self._run(tmp_path, monkeypatch, Broken()) == [False]

    def test_reset(self, tmp_path, monkeypatch):
        monkeypatch.setattr(history.controller, "_log", lambda m: None)
        exits = []
        h = history.CopyHealth(marker=tmp_path / "m.txt", exit_fn=exits.append, now=lambda: 100000.0)
        for i in range(history.SELF_RESTART_FAILS - 1):
            h.record("abc"[i % 3], False)
        h.reset()
        h.record("a", False)
        assert exits == []
