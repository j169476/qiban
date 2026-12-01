import sys
from types import SimpleNamespace

import pytest

from qiban.linux_bridge import control_window
from qiban.linux_bridge.client_login_view import login_url
from qiban.remote_host import Session


@pytest.mark.parametrize(("platform", "value", "valid"), (
    ("qq", b"https://txz.qq.com/p?k=synthetic", True),
    ("wechat", b"http://weixin.qq.com/x/example", True),
    ("wechat", b"https://login.weixin.qq.com/l/example", True),
    ("qq", b"https://example.org/?k=synthetic", False),
    ("qq", b"https://txz.qq.com/p?ad=some-other-code", False),
    ("wechat", b"https://weixin.qq.com.evil.invalid/x/example", False),
    ("wechat", b"https://weixin.qq.com/x/../../arbitrary", False),
    ("wechat", b"https://login.weixin.qq.com@unrelated.invalid/l/example", False),
    ("qq", b"https://weixin.qq.com/x/example", False),
))
def test_only_official_login_codes_can_leave_the_native_window(platform, value, valid):
    assert bool(login_url(platform, value)) is valid


def test_qr_display_is_requested_per_management_connection_and_removed_on_close(monkeypatch):
    from qiban.linux_bridge import client_login_view

    reads = []
    monkeypatch.setattr(client_login_view, "request_view", lambda platform: reads.append(platform) or {"state": "scan"})
    manager = SimpleNamespace(_lock=lambda: {"enabled": False}, request=lambda: object(),
                              authority=SimpleNamespace(require=lambda *_a, **_k: None),
                              dispatch=lambda _: {"ok": True, "result": {"opened": True}})
    def connected():
        s = Session.__new__(Session)
        s.manager, s.login_views, s.bindings, s.aliases = manager, {}, {}, {}
        s.files = SimpleNamespace(exchange=lambda msg, fn: fn(msg))
        return s
    def call(s, op, **args):
        return s.dispatch({"action": "management", "operation": op, "arguments": args, "request_id": "example"})

    first, other = connected(), connected()
    call(first, "qq.client_login")
    assert call(other, "bridge.login_view", platform="qq")["result"]["state"] == "unavailable"
    assert call(first, "bridge.login_view", platform="wechat")["result"]["state"] == "unavailable"
    assert call(first, "bridge.login_view", platform="qq")["result"]["state"] == "scan"
    call(first, "bridge.login_close", platform="qq")
    assert call(first, "bridge.login_view", platform="qq")["result"]["state"] == "unavailable"
    assert reads == ["qq"]


@pytest.mark.asyncio
async def test_headless_platform_command_reaches_the_authorized_runtime(monkeypatch):
    calls = []

    class LocalChannel:
        async def connect(self, target):
            assert target is None
            return {"locked": False}

        async def query(self, op, **args):
            calls.append((op, args))
            return {"status": "active"}

        async def close(self):
            calls.append("close")

    monkeypatch.setattr(control_window, "Channel", LocalChannel)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    args = SimpleNamespace(access=None, profile=None, start="bilibili", stop=None, once=False)
    assert await control_window.terminal(args) == {"status": "active"}
    assert calls == [("runtime.control", {"platform": "bilibili", "action": "start"}), "close"]
