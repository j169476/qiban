"""Exercise the installed GTK app against a dedicated local service and its own SSH gateway."""
import argparse
import json
import sys
import tempfile
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, type=Path,
                        help="Pinned SSH profile to this same isolated test user on loopback")
    args = parser.parse_args()
    sys.path[:0] = ["/usr/lib/qiban/app", "/usr/lib/qiban/vendor"]
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib, Gtk

    from qiban.linux_bridge.control_window import from_file, window
    target = from_file(args.profile)
    if target["host"] not in ("localhost", "127.0.0.1", "::1"):
        parser.error("Run only against your disposable loopback management server")
    app = window(Gtk, GLib, None)

    def children(widget):
        yield widget
        for child in widget.get_children() if isinstance(widget, Gtk.Container) else ():
            yield from children(child)

    widgets = list(children(app))
    labels = [w for w in widgets if isinstance(w, Gtk.Label)]
    buttons = {w.get_label(): w for w in widgets if isinstance(w, Gtk.Button)}
    mode, = (w for w in widgets if isinstance(w, Gtk.ComboBoxText))
    grid, = (w for w in widgets if isinstance(w, Gtk.Grid))
    for n, key in enumerate(("host", "port", "user", "identity_file", "known_hosts")):
        grid.get_child_at(1, n).set_text(str(target[key]))

    def wait_for(text):
        until = time.monotonic() + 30
        while time.monotonic() < until:
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)
            if any(w.get_visible() and text in w.get_text() for w in labels):
                return
            time.sleep(.02)
        raise AssertionError(f"Missing {text}: {[w.get_text() for w in labels if w.get_visible()]}")

    checks = []
    def check(name, text):
        wait_for(text)
        checks.append(name)

    try:
        check("default_access", "仅允许本机管理")
        buttons["连接"].clicked()
        check("local_connected", "已连接 · 本机")
        check("local_runtime", "会客室 ·")
        buttons["开启 SSH"].clicked()
        check("ssh_enabled_from_local", "允许通过 SSH 连接本机")
        buttons["断开"].clicked()
        mode.set_active_id("ssh")
        with tempfile.NamedTemporaryFile() as no_pins:
            grid.get_child_at(1, 4).set_text(no_pins.name)
            buttons["连接"].clicked()
            check("untrusted_host_key_rejected", "主机公钥。")
        grid.get_child_at(1, 4).set_text(target["known_hosts"])
        buttons["连接"].clicked()
        check("pinned_ssh_connected", "已连接 · SSH")
        check("ssh_runtime", "会客室 ·")
        buttons["关闭 SSH"].clicked()
        check("access_disabled", "仅允许本机管理")
        buttons["刷新"].clicked()
        until = time.monotonic() + 30
        while not buttons["连接"].get_sensitive() and time.monotonic() < until:
            Gtk.main_iteration_do(False)
            time.sleep(.02)
        assert buttons["连接"].get_sensitive()
        checks.append("active_ssh_closed")
        mode.set_active_id("local")
        buttons["连接"].clicked()
        check("local_still_available", "已连接 · 本机")
        check("independent_worker_status", "会客室 ·")
        buttons["断开"].clicked()
    finally:
        app.destroy()
    # Temporary status dialogs end when the operation succeeds, fails, or is dismissed.
    for scenario, values, cancel in (("once_local", None, False), ("once_disabled_ssh", target, False),
                                     ("once_cancelled", None, True)):
        once = {}
        one = window(Gtk, GLib, values, once)
        if cancel:
            one.destroy()
        else:
            next(w for w in children(one) if isinstance(w, Gtk.Button) and w.get_label() == "连接").clicked()
        until = time.monotonic() + 30
        while one.get_visible() and time.monotonic() < until:
            Gtk.main_iteration_do(False)
            time.sleep(.02)
        assert not one.get_visible()
        if not cancel:
            assert once["ok"] is (values is None), once
        checks.append(scenario)
    print(json.dumps({"ok": True, "checks": checks}, ensure_ascii=False))


if __name__ == "__main__":
    main()
