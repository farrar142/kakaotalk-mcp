"""Which tools are registered, with and without the opt-in variables."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
PYPROJECT = SRC.parent / "pyproject.toml"
BULK = "KAKAO_MCP_ENABLE_BULK_SEND"
DIRECT = "KAKAO_MCP_ENABLE_OPENCHAT_DIRECT"

DEFAULT_TOOLS = {
    f"kakao_{name}" for name in (
        "health_check", "list_open_rooms", "list_chats", "open_room", "send_message", "send_image", "read_messages",
        "extract_links", "send_mention", "download_images", "start_monitor", "stop_monitor",
        "get_monitor_events", "history_record", "history_stop", "history_status", "history_search",
        "read_board", "openchat_search", "openchat_join", "openchat_create", "leave_room", "get_room_link",
    )
}
BULK_TOOLS = {"kakao_send_bulk"}
DIRECT_TOOLS = {"kakao_open_openchat_direct", "kakao_send_openchat_direct"}


def registered_tools(**opt_in):
    """Registration happens at import, so each combination needs its own process."""
    env = {k: v for k, v in os.environ.items() if k not in (BULK, DIRECT)}
    env.update(opt_in, PYTHONPATH=str(SRC))
    code = ("import asyncio, json; from kakao_mcp.server import app; "
            "print(json.dumps([t.name for t in asyncio.run(app.list_tools())]))")
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    return set(json.loads(out.stdout.splitlines()[-1]))


@pytest.mark.parametrize("opt_in, extra", [
    ({}, set()),
    ({BULK: "0", DIRECT: ""}, set()),
    ({BULK: "1"}, BULK_TOOLS),
    ({DIRECT: "true"}, DIRECT_TOOLS),
    ({BULK: "1", DIRECT: "1"}, BULK_TOOLS | DIRECT_TOOLS),
])
def test_registered_tools(opt_in, extra):
    assert registered_tools(**opt_in) == DEFAULT_TOOLS | extra


def test_version_is_the_same_everywhere():
    from kakao_mcp import __version__
    from kakao_mcp.server import app

    declared = re.search(r'^version = "([^"]+)"', PYPROJECT.read_text(encoding="utf-8"), re.M).group(1)
    assert __version__ == declared
    assert app._mcp_server.create_initialization_options().server_version == declared
