"""Tests for the watchdog's detection (what counts as a crash, restart or hang)."""
import pytest

from kakao_mcp import config, watchdog

KAKAO = "KakaoTalk.exe"


@pytest.fixture
def env(monkeypatch):
    state = {"procs": {KAKAO: [(100, 1000, "k")], config.KAKAO_CRASH_REPORTER_EXE: []},
             "hung": False, "now": 10_000.0, "recovered": []}
    monkeypatch.setattr(watchdog, "_processes", lambda exe: list(state["procs"][exe]))
    monkeypatch.setattr(watchdog, "_main_window", lambda: 1)
    monkeypatch.setattr(watchdog, "_is_hung", lambda hwnd: state["hung"])
    monkeypatch.setattr(watchdog.time, "time", lambda: state["now"])

    def _recover(self, reasons, reporters, kakao, stuck, rooms):
        state["recovered"].append((reasons, stuck))
        return {"success": state.get("success", True)}

    monkeypatch.setattr(watchdog.Watchdog, "_recover", _recover)
    return state


def test_healthy_kakaotalk_is_left_alone(env):
    w = watchdog.Watchdog()
    assert w.check(["a"]) is None and w.check(["a"]) is None
    assert env["recovered"] == []


def test_new_process_is_a_restart(env):
    w = watchdog.Watchdog()
    w.check(["a"])
    env["procs"][KAKAO] = [(200, 2000, "k")]
    w.check(["a"])
    assert "restarted" in env["recovered"][0][0][0]


def test_missing_kakaotalk(env):
    env["procs"][KAKAO] = []
    watchdog.Watchdog().check(["a"])
    assert env["recovered"][0][0] == ["KakaoTalk is not running"]


def test_crash_reporter_with_hung_kakaotalk_is_stuck(env):
    env["procs"][config.KAKAO_CRASH_REPORTER_EXE] = [(300, 1500, "r")]
    env["hung"] = True
    watchdog.Watchdog().check(["a"])
    reasons, stuck = env["recovered"][0]
    assert stuck and any("CrashReporter" in r for r in reasons)


def test_short_hang_without_crash_is_waited_out(env):
    w = watchdog.Watchdog()
    w.check(["a"])
    env["hung"] = True
    w.check(["a"])
    env["now"] += config.WATCHDOG_HUNG_KILL_SEC - 1
    w.check(["a"])
    assert env["recovered"] == []
    env["now"] += 2
    w.check(["a"])
    assert env["recovered"] == [(["KakaoTalk is not responding"], True)]


def test_failed_recovery_waits_before_retrying(env):
    env["procs"][KAKAO] = []
    env["success"] = False
    w = watchdog.Watchdog()
    w.check(["a"])
    w.check(["a"])
    assert len(env["recovered"]) == 1
    env["now"] += config.WATCHDOG_RETRY_SEC + 1
    w.check(["a"])
    assert len(env["recovered"]) == 2


def test_age_from_filetime():
    now_ticks = int(watchdog.time.time() * 1e7) + 116444736000000000
    assert abs(watchdog._age_sec(now_ticks - 30 * 10**7) - 30) < 1


def test_trouble_flag(env):
    w = watchdog.Watchdog()
    w.check(["a"])
    assert not w.trouble
    env["hung"] = True
    w.check(["a"])  # a short hang is waited out, but it is still trouble
    assert w.trouble and env["recovered"] == []
    env["hung"] = False
    env["procs"][KAKAO] = []
    w.check(["a"])
    assert w.trouble
    env["procs"][KAKAO] = [(100, 1000, "k")]
    w.check(["a"])
    assert not w.trouble
