"""Read a verified open chat and operate its actual composer on X11."""
import re
import subprocess
import time
from dataclasses import dataclass

from filelock import FileLock

from companion_core.errors import AssistantError

from .desktop import Message, digest, timeline

SELF_TITLES = {
    "qq": {"我的手机", "我的电脑", "我的iPhone", "我的 iPhone", "我的Android手机", "My Phone", "My Computer"},
    "wechat": {"文件传输助手", "檔案傳輸助手", "File Transfer", "File Transfer Assistant", "File Transfer Helper"},
}
TIME_ROW = re.compile(r"(?:(?:昨天|今天|星期[一二三四五六日]|Yesterday|Today)\s*)?\d{1,2}:\d{2}(?:\s*[AP]M)?", re.I)


def problem(code):
    raise AssistantError(code, "当前桌面未能核实所需的会话或控件")


def children(node):
    count = node.get_child_count()
    if count < 0 or count > 2000:
        problem("bridge_tree_incomplete")
    return (node.get_child_at_index(i) for i in range(count))


def walk(node):
    stack = [node]
    for _ in range(4500):
        if not stack:
            return
        current = stack.pop()
        if current is not None:
            yield current
            stack.extend(reversed(list(children(current))))
    if stack:
        problem("bridge_tree_incomplete")


def role(node):
    return node.get_role().value_nick


def classes(node):
    return (node.get_attributes() or {}).get("class", "").split()


def qq_rows(history):
    result = []
    for row in walk(history):
        if "msg-content-container" not in classes(row):
            continue
        flags = classes(row)
        direction = "in" if "container--others" in flags else "out" if "container--self" in flags else "skip"
        bodies = [n for n in walk(row) if "message-content" in classes(n)]
        if len(bodies) != 1:
            continue
        contents = list(walk(bodies[0]))
        if any(role(n) in ("image", "link", "push-button") for n in contents):
            continue
        text = "".join(n.get_name() or "" for n in contents if role(n) == "static" and not n.get_child_count())
        if text.strip() and len(text) <= 64000:
            result.append(Message(direction, text))
    return result


def wechat_rows(history):
    result = []
    for row in children(history):
        if row is not None and role(row) == "list-item" and not row.get_child_count():
            text = row.get_name() or ""
            if text.strip() and len(text) <= 64000 and not TIME_ROW.fullmatch(text.strip()):
                result.append(Message("unknown", text))
    return result


@dataclass
class View:
    messages: list
    pid: int
    editor: object
    button: object
    frame_geometry: tuple


class NativeDesktop:
    def __init__(self, lock_path):
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi, GLib

        self.api, self.bus_error = Atspi, GLib.Error
        Atspi.set_timeout(450, 900)
        self.lock = FileLock(str(lock_path), timeout=3)

    def writer(self):
        return self.lock

    @staticmethod
    def is_self_title(platform, title):
        return title in SELF_TITLES[platform]

    def _showing(self, node):
        return node.get_state_set().contains(self.api.StateType.SHOWING)

    def _rect(self, node):
        return node.get_component_iface().get_extents(self.api.CoordType.SCREEN)

    @staticmethod
    def _owner(app, platform):
        pid = app.get_process_id()
        from .managed_clients import owned_process
        return pid if owned_process(pid, platform) else None

    def snapshot(self, route):
        found = []
        missing_witness = False
        try:
            for app in children(self.api.get_desktop(0)):
                if not app or not (pid := self._owner(app, route.platform)):
                    continue
                for frame in children(app):
                    # Electron can omit SHOWING on the application frame even when
                    # the native window and all three chat controls are visible.
                    if frame:
                        try:
                            view = self._frame(frame, pid, route)
                        except AssistantError as error:
                            if error.code != "bridge_witness_missing":
                                raise
                            missing_witness = True
                            continue
                        if view:
                            found.append(view)
        except self.bus_error:
            problem("desktop_unavailable")
        if not found and missing_witness:
            problem("bridge_witness_missing")
        if len(found) != 1:
            problem("bridge_chat_not_identified" if not found else "bridge_ambiguous_chat")
        return found[0]

    def open_route(self, route):
        """Only pairing and authorized polling may switch a visible recent conversation."""
        try:
            return self.snapshot(route)
        except AssistantError as error:
            if error.code != "bridge_chat_not_identified":
                raise
        try:
            candidates = []
            for app in children(self.api.get_desktop(0)):
                if not app or not (pid := self._owner(app, route.platform)):
                    continue
                for frame in children(app):
                    if frame is None:
                        continue
                    nodes = list(walk(frame))
                    current = self._recent_rows(nodes, route)
                    for n in nodes:
                        if self._showing(n) and (role(n) == "password-text" or
                                n.get_state_set().contains(self.api.StateType.EDITABLE) and self._editor_text(n) != ""):
                            problem("desktop_existing_draft")
                    for row in current:
                        candidates.append((pid, frame, row))
            if len(candidates) != 1:
                problem("bridge_ambiguous_chat" if candidates else "bridge_chat_not_identified")
            pid, frame, row = candidates[0]
            if not self._showing(row):
                problem("bridge_chat_not_identified")
            box = self._rect(frame)
            selected = View([], pid, None, None, (box.x, box.y, box.width, box.height))
            _, x, y = self._focus(selected, row)
            if not self.api.generate_mouse_event(x, y, "b1d" if route.platform == "qq" else "b1c"):
                problem("desktop_click_unconfirmed")
            for delay in (.15, .3, .5, .7):
                time.sleep(delay)
                try:
                    return self.snapshot(route)
                except AssistantError as error:
                    if error.code != "bridge_chat_not_identified":
                        raise
        except self.bus_error:
            problem("desktop_unavailable")
        problem("bridge_chat_not_identified")

    def _recent_rows(self, nodes, route):
        matched = []
        for listing in nodes:
            if not self._showing(listing):
                continue
            if route.platform == "wechat":
                if role(listing) != "list" or listing.get_name() not in ("Chats", "聊天", "会话列表"):
                    continue
                for row in children(listing):
                    if row is None or role(row) != "list-item":
                        continue
                    first = (row.get_name() or "").splitlines()
                    if first and first[0].strip() == route.title:
                        matched.append(row)
            elif role(listing) == "embedded" and listing.get_name() == "会话列表":
                # The observed Electron row has a container with two sections:
                # avatar, then title followed by time and preview. A preview
                # containing the title cannot itself identify the conversation.
                for item in children(listing):
                    if item is None or item.get_child_count() != 1:
                        continue
                    line = item.get_child_at_index(0)
                    if not line or role(line) != "section" or line.get_child_count() != 2:
                        continue
                    details = line.get_child_at_index(1)
                    if not details or role(details) != "section" or details.get_child_count() < 1:
                        continue
                    name = details.get_child_at_index(0)
                    if name and role(name) == "static" and name.get_name() == route.title:
                        matched.append(name)
        return matched

    def _frame(self, frame, pid, route):
        nodes = list(walk(frame))
        histories, headers, editors, buttons = [], [], [], []
        for n in nodes:
            r = role(n)
            if r == "password-text" or not self._showing(n):
                continue
            name = n.get_name() or ""
            if (r == "list" and name in ("Messages", "消息", "消息列表") if route.platform == "wechat"
                    else "chat-msg-area__vlist" in classes(n)):
                histories.append(n)
            if r in ("label", "push-button", "heading") and name == route.title:
                headers.append(n)
            if (r in ("text", "section", "entry") and n.get_state_set().contains(self.api.StateType.EDITABLE)
                    and name not in ("Search", "搜索", "搜尋")):
                editors.append(n)
            if r == "push-button" and name in ("Send", "发送", "發送"):
                buttons.append(n)
        if len(histories) != 1 or not headers or len(buttons) != 1:
            return None
        h = self._rect(histories[0])
        # Conversation-list search hits, draft text and messages cannot supply the chat heading.
        if not any(h.x - 8 <= box.x + box.width / 2 <= h.x + h.width + 8 and
                   h.y - 145 <= box.y + box.height / 2 <= h.y + 6
                   for box in map(self._rect, headers)):
            return None
        editors = [e for e in editors if self._rect(e).y >= h.y and self._rect(e).x >= h.x - 12]
        if len(editors) != 1:
            return None
        messages = (qq_rows if route.platform == "qq" else wechat_rows)(histories[0])
        if sum(digest(m.text) == route.witness for m in messages) != 1:
            problem("bridge_witness_missing")
        box = self._rect(frame)
        return View(messages, pid, editors[0], buttons[0], (box.x, box.y, box.width, box.height))

    def _editor_text(self, editor):
        leaf = editor.get_text_iface()
        if not leaf or not 0 <= (size := leaf.get_character_count()) <= 4000:
            return None
        value = self.api.Text.get_text(leaf, 0, size)
        if value is None:
            return None
        if "\ufffc" in value:
            if "ProseMirror" not in classes(editor):
                return None
            pieces = []
            for child in list(walk(editor))[1:]:
                if role(child) == "image":
                    return None
                if not child.get_child_count() and role(child) in ("static", "text", "paragraph"):
                    item = child.get_text_iface()
                    pieces.append(self.api.Text.get_text(item, 0, item.get_character_count()) if item else child.get_name())
            value = "".join(p or "" for p in pieces)
        return value.strip("\u200b\ufeff\r\n\u2028\u2029")

    @staticmethod
    def _x(args):
        process = subprocess.run(["xdotool", *args], capture_output=True, text=True, timeout=4)
        if process.returncode:
            problem("desktop_window_unavailable")
        return process.stdout.strip()

    def _focus(self, view, node):
        # Only choose a window already belonging to this process and containing this control.
        box = self._rect(node)
        if box.width < 2 or box.height < 2:
            problem("desktop_control_unavailable")
        x, y = box.x + box.width // 2, box.y + box.height // 2
        from .x11 import containing_window, frame_window
        wid = frame_window(view.pid, view.frame_geometry)
        if not wid:
            problem("desktop_window_obscured")
        if self._x(["getactivewindow"]) != str(wid):
            self._x(["windowactivate", "--sync", str(wid)])
        if containing_window(view.pid, x, y) != wid or self._x(["getactivewindow"]) != str(wid):
            problem("desktop_focus_changed")
        return wid, x, y

    def _click(self, view, node):
        _, x, y = self._focus(view, node)
        if not self.api.generate_mouse_event(x, y, "b1c"):
            problem("desktop_click_unconfirmed")

    def _paste(self, view, text):
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("GdkX11", "3.0")
        from gi.repository import Gdk, GdkX11, Gtk

        from .x11 import selection_owner

        for name in ("CLIPBOARD", "PRIMARY"):
            if selection_owner(name) != 0:
                continue
            atom = Gdk.Atom.intern(name, False)
            selection = Gtk.Clipboard.get(atom)
            wid, x, y = self._focus(view, view.editor)
            if self._editor_text(view.editor) != "" or selection_owner(name) != 0:
                continue
            selection.set_text(text, -1)
            Gdk.flush()
            native = Gdk.selection_owner_get(atom)
            xid = GdkX11.X11Window.get_xid(native) if native else None
            try:
                if not xid or selection_owner(name) != xid:
                    problem("desktop_clipboard_busy")
                if self._focus(view, view.editor)[0] != wid:
                    problem("desktop_focus_changed")
                if name == "CLIPBOARD":
                    self._x(["key", "--window", str(wid), "--clearmodifiers", "ctrl+v"])
                elif not self.api.generate_mouse_event(x, y, "b2c"):
                    problem("desktop_click_unconfirmed")
                deadline = time.monotonic() + 3
                inspect_at = time.monotonic() + .35
                while time.monotonic() < deadline:
                    while Gtk.events_pending():
                        Gtk.main_iteration_do(False)
                    # Chromium may wait for our selection conversion while servicing
                    # AT-SPI on the same thread. Serve paste requests before querying it.
                    if time.monotonic() >= inspect_at:
                        try:
                            if self._editor_text(view.editor) == text:
                                return
                        except self.bus_error:
                            pass
                        inspect_at = time.monotonic() + .12
                    time.sleep(.01)
                problem("desktop_draft_changed")
            finally:
                if xid and selection_owner(name) == xid:
                    selection.clear()
                    Gdk.flush()
        problem("desktop_clipboard_busy")

    def send(self, route, text, last, submit):
        view = self.snapshot(route)
        if self._editor_text(view.editor) != "":
            problem("desktop_existing_draft")
        wid, _, _ = self._focus(view, view.editor)
        self._click(view, view.editor)
        if not any(n.get_state_set().contains(self.api.StateType.FOCUSED) for n in walk(view.editor)):
            problem("desktop_editor_not_focused")
        editable = view.editor.get_editable_text_iface()
        if editable:
            self.api.EditableText.set_text_contents(editable, text)
        if self._editor_text(view.editor) == "":
            if any(not 32 <= ord(c) < 127 for c in text):
                # Electron's text field omits EditableText. X11 keyboard remapping
                # can turn different Chinese characters into identical key events.
                self._paste(view, text)
            else:
                subprocess.run(["xdotool", "type", "--window", str(wid), "--clearmodifiers", "--file", "-"],
                               input=text, text=True, capture_output=True, timeout=15, check=True)
        time.sleep(.15)
        view = self.snapshot(route)
        if (timeline(route, view.messages)[0][-1] != last or self._editor_text(view.editor) != text
                or not view.button.get_state_set().contains(self.api.StateType.ENABLED)):
            problem("desktop_draft_changed")
        self._focus(view, view.button)
        submit(lambda: self._click(view, view.button))
        for _ in range(6):
            time.sleep(.2)
            if timeline(route, self.snapshot(route).messages)[0][-1] != last:
                break
