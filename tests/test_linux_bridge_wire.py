import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from companion_core.errors import AssistantError
from qiban.linux_bridge import atspi, x11
from qiban.linux_bridge.atspi import NativeDesktop, qq_rows, wechat_rows
from qiban.linux_bridge.desktop import Message

ROOT = Path(__file__).resolve().parents[1]


class Node:
    def __init__(self, role, name="", css="", children=()):
        self.role, self.name, self.css, self.children = role, name, css, children

    def get_role(self):
        return type("Role", (), {"value_nick":self.role})()

    def get_name(self):
        return self.name

    def get_attributes(self):
        return {"class":self.css}

    def get_child_count(self):
        return len(self.children)

    def get_child_at_index(self, index):
        return self.children[index]


def test_linux_bili_dependency_matches_shared_project():
    project = tomllib.loads((ROOT/"pyproject.toml").read_text(encoding="utf-8"))
    pinned = [s for s in project["project"]["dependencies"] if s.startswith("bilibili-api-python==")]
    requirements = (ROOT/"platforms/linux/bridges/requirements.txt").read_text().splitlines()
    assert len(pinned) == 1 and pinned[0] in requirements


def test_authenticated_bili_bridge_binds_without_codex_package():
    # A signed-in account constructs the real connector. CLI --help only imports its front end.
    program = textwrap.dedent("""
        import sys
        from types import SimpleNamespace
        sys.path.insert(0, sys.argv[1])
        sys.modules["companion_codex"] = None
        from qiban.linux_bridge import service
        store = SimpleNamespace(root="test", read=lambda kind: {"data": {"account_uid": "123"}})
        core = service.runtime(store, "bilibili")
        port, = core.platforms.all()
        assert port.account == "123" and port.engine.core is core
    """)
    subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", program, str(ROOT / "src")],
                   check=True, timeout=30)


def test_qq_only_reads_text_from_a_message_body_in_display_order():
    def bubble(kind, *nodes):
        return Node("section",css="msg-content-container "+kind,
                    children=[Node("section",css="message-content",children=nodes)])
    history = Node("embedded", children=[
        Node("static","聊天标题"), bubble("container--others",Node("static","你好"),Node("static","！")),
        bubble("container--self",Node("static","你好！")), bubble("container--others",Node("image","附件")),
    ])
    assert qq_rows(history) == [Message("in","你好！"), Message("out","你好！")]
    rows = Node("list", children=[Node("list-item","16:32"), Node("list-item","我到了")])
    assert wechat_rows(rows) == [Message("unknown","我到了")]


@pytest.mark.parametrize(("two_matches","expected"), [(False,22), (True,None)])
def test_x11_selects_one_exact_frame_even_if_its_title_differs(monkeypatch,two_matches,expected):
    def query(argv, **options):
        if "_NET_CLIENT_LIST_STACKING" in argv:
            value = "0x16 0x17 0x18"
        elif argv[0] == "xprop":
            pid = 42 if argv[2] in ("0x16","0x17") else 92
            value = f"_NET_WM_PID(CARDINAL) = {pid}\n_NET_WM_WINDOW_TYPE_NORMAL"
        else:
            width = 800 if argv[2] == "0x16" or two_matches else 700
            value = f"Absolute upper-left X: 4\nAbsolute upper-left Y: -7\nWidth: {width}\nHeight: 600"
        return type("Result",(),{"stdout":value})()
    monkeypatch.setattr(x11.subprocess,"run",query)
    assert x11.frame_window(42,(4,-7,800,600)) == expected


@pytest.mark.parametrize("condition", ["empty", "primary", "both_owned", "owner_changed"])
def test_unicode_paste_only_uses_vacant_selections_and_clears_its_own(monkeypatch, condition):
    import sys

    owners = {"CLIPBOARD": 7 if condition in ("primary", "both_owned") else 0,
              "PRIMARY": 8 if condition == "both_owned" else 0}
    writes, keys, cleared = [], [], []
    editor = {"text": ""}
    body = "栖伴，第二行\n你好"

    class Selection:
        def __init__(self, name):
            self.name = name

        def set_text(self, text, length):
            assert owners[self.name] == 0 and length == -1
            writes.append((self.name, text))
            owners[self.name] = 11

        def clear(self):
            assert owners[self.name] == 11
            owners[self.name] = 0
            cleared.append(self.name)

    gdk = SimpleNamespace(Atom=SimpleNamespace(intern=lambda name, _: name), flush=lambda: None,
                          selection_owner_get=lambda name: owners[name])
    gtk = SimpleNamespace(Clipboard=SimpleNamespace(get=Selection), events_pending=lambda: False)
    gi = SimpleNamespace(require_version=lambda *args: None)
    monkeypatch.setitem(sys.modules, "gi", gi)
    monkeypatch.setitem(sys.modules, "gi.repository", SimpleNamespace(
        Gdk=gdk, Gtk=gtk, GdkX11=SimpleNamespace(X11Window=SimpleNamespace(get_xid=lambda owner: owner))))
    monkeypatch.setattr(x11, "selection_owner", owners.get)

    def paste(key):
        keys.append(key)
        editor["text"] = body
        if condition == "owner_changed":
            owners["CLIPBOARD"] = 99
        return True

    ui = NativeDesktop.__new__(NativeDesktop)
    ui.bus_error = RuntimeError
    ui._editor_text = lambda _node: editor["text"]
    ui._focus = lambda *_: (42, 10, 20)
    ui._x = lambda args: paste(args[-1])
    ui.api = SimpleNamespace(generate_mouse_event=lambda _x, _y, button: paste(button))
    ticks = iter(i / 10 for i in range(100))
    monkeypatch.setattr(atspi, "time", SimpleNamespace(monotonic=lambda: next(ticks), sleep=lambda _: None))
    view = SimpleNamespace(editor=object())
    if condition == "both_owned":
        with pytest.raises(AssistantError) as caught:
            ui._paste(view, body)
        assert caught.value.code == "desktop_clipboard_busy"
        assert not keys and not writes and not cleared
    else:
        ui._paste(view, body)
        name = "PRIMARY" if condition == "primary" else "CLIPBOARD"
        assert writes == [(name, body)] and keys == ["b2c" if condition == "primary" else "ctrl+v"]
        assert cleared == ([] if condition == "owner_changed" else [name])
