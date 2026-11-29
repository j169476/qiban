import builtins
import json
import sys
from types import SimpleNamespace

import httpx
import pytest

from qiban.linux_bridge import control_window as client
from qiban.linux_bridge.__main__ import arguments
from qiban.linux_bridge.host import ProjectModel
from qiban.linux_bridge.login import human_check
from tests.test_plan_web import completed, message, sse


def test_manual_and_imported_ssh_have_the_same_pins_and_only_the_fixed_command(tmp_path):
    values = {"host": "127.0.0.1", "user": "qiban_test", "port": 2202, "identity_file": "key",
              "known_hosts": "host pins"}
    for item in ("key", "host pins"):
        (tmp_path / item).touch()
    f = tmp_path / "profile.json"
    f.write_text(json.dumps(values), encoding="utf-8")
    direct = client.profile(values, tmp_path)
    assert direct == client.from_file(f)
    argv = client.command(direct)
    assert argv[-3:] == ["127.0.0.1", client.MANAGEMENT, "gateway"]
    assert "StrictHostKeyChecking=yes" in argv and "GlobalKnownHostsFile=none" in argv
    assert argv[argv.index("-i") + 1] == str((tmp_path / "key").resolve())
    assert client.command(None) == [client.MANAGEMENT, "local"]
    for invalid in ({"user": "qiban-status"}, {"host": "-oProxyCommand"}, {"port": True},
                    {"identity_file": "%d/key"}, {"known_hosts": "/x\ncommand"}):
        with pytest.raises(ValueError):
            client.profile({**values, **invalid}, tmp_path)


def test_terminal_status_and_access_use_no_gi(monkeypatch, capsys):
    imports = builtins.__import__
    def guarded(name, *args, **kwargs):
        assert name != "gi" and not name.startswith("gi.")
        return imports(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", guarded)
    actions = []
    async def access(operation):
        actions.append(operation)
        return {"remote_enabled": False}
    async def connect(channel, target):
        assert target is None
        return {"locked": True, "identity_source": "local-linux-peer-uid"}
    monkeypatch.setattr(client, "local_access", access)
    monkeypatch.setattr(client.Channel, "connect", connect)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert client.main(["--once"]) == 0
    assert json.loads(capsys.readouterr().out)["locked"]
    assert client.main(["--terminal", "--access", "status"]) == 0
    assert not json.loads(capsys.readouterr().out)["remote_enabled"] and actions == ["status"]
    assert arguments(["login", "bilibili"]).method == "qr"


async def test_project_replies_only_send_explicit_project_credentials():
    posted = []
    def server(request):
        posted.append(request)
        return httpx.Response(200, content=sse(completed([message('{"text":"收到。"}')], model="fixture-model")))
    model = ProjectModel("synthetic-project-key", "fixture-model", transport=httpx.MockTransport(server))
    result = await model.generate_role("当前来信", {"event": {"text": "你好"}},
                                       {"type": "object", "properties": {"text": {"type": "string"}},
                                        "required": ["text"], "additionalProperties": False},
                                       store=None, policy={"worker_timeout_seconds": 5}, guard=lambda: None)
    assert result == {"text": "收到。"} and len(posted) == 1
    request, = posted
    assert str(request.url) == "https://api.openai.com/v1/responses"
    assert request.headers["authorization"] == "Bearer synthetic-project-key"
    body = json.loads(request.content)
    assert body["model"] == "fixture-model" and not body["store"] and body["stream"]
    assert [item["role"] for item in body["input"]] == ["developer", "user"]
    assert b"synthetic-project-key" not in request.content


@pytest.mark.parametrize("outcome", ["completed", "cancelled", "failed"])
async def test_sms_challenge_releases_its_own_webview_and_loopback(outcome, monkeypatch):
    from bilibili_api.utils import geetest

    from companion_core.errors import AssistantError
    resources = []
    class Check:
        thread = None

        async def generate_test(self, kind):
            assert kind == "login"

        def start_geetest_server(self):
            self.thread = object()
            resources.append("listener")

        def get_geetest_server_url(self):
            return "http://127.0.0.1:12345/"

        def has_done(self):
            return outcome == "completed"

        def close_geetest_server(self):
            resources.remove("listener")
            self.thread = None

    class Widget:
        def __init__(self, **options):
            resources.append("window")

        def set_default_size(self, width, height):
            pass

        def add(self, child):
            pass

        def show_all(self):
            pass

        def get_visible(self):
            return outcome != "cancelled"

        def destroy(self):
            resources.remove("window")

    def load_uri(url):
        if outcome == "failed":
            raise RuntimeError("synthetic browser failure")
    gtk = SimpleNamespace(Window=Widget, init_check=lambda: (True, []))
    web = SimpleNamespace(WebContext=SimpleNamespace(new_ephemeral=object),
                          WebView=SimpleNamespace(new_with_context=lambda _: SimpleNamespace(load_uri=load_uri)))
    monkeypatch.setitem(sys.modules, "gi", SimpleNamespace(require_version=lambda *args: None))
    monkeypatch.setitem(sys.modules, "gi.repository", SimpleNamespace(Gtk=gtk, WebKit2=web))
    monkeypatch.setattr(geetest, "Geetest", Check)
    if outcome == "completed":
        await human_check("login")
    else:
        with pytest.raises(AssistantError if outcome == "cancelled" else RuntimeError):
            await human_check("login")
    assert not resources
