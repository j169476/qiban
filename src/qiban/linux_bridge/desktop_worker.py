"""Keep native display libraries and credentials in the official clients' private session."""
import json
import select
import subprocess
import sys
from dataclasses import asdict, dataclass

from filelock import FileLock, Timeout

from companion_core.errors import AssistantError

from .atspi import SELF_TITLES
from .desktop import Message, Route
from .managed_clients import desktop_environment

LIMIT = 16 * 1024 * 1024


def line(value):
    return json.dumps(value, ensure_ascii=False).encode() + b"\n"


def failure():
    return AssistantError("desktop_unavailable", "未能在托管的官方客户端中核对此操作。")


@dataclass
class Snapshot:
    messages: list


class ManagedDesktop:
    def __init__(self, lock_path):
        self.lock = FileLock(str(lock_path), timeout=3)

    def writer(self):
        return self.lock

    @staticmethod
    def is_self_title(platform, title):
        return title in SELF_TITLES[platform]

    def _call(self, payload, submit=None):
        with subprocess.Popen(["/usr/bin/qiban-clients", "io"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=desktop_environment(), bufsize=0) as proc:
            try:
                proc.stdin.write(line(payload))
                if submit is not None:
                    if not select.select([proc.stdout], [], [], 18)[0]:
                        raise failure()
                    ack = proc.stdout.readline(1024)
                    if ack != b'{"authorize": true}\n':
                        raise failure()

                    def click():
                        proc.stdin.write(b"confirm\n")
                        if not select.select([proc.stdout], [], [], 8)[0] or proc.stdout.readline(16) != b"clicked\n":
                            raise failure()

                    # Keep the parent's normal authorization transaction around the actual click.
                    submit(click)
                data, _ = proc.communicate(timeout=22)
                if proc.returncode or len(data) > LIMIT:
                    raise failure()
                result = json.loads(data)
                if "error" in result:
                    raise AssistantError(result["error"], "托管客户端暂时无法核对会话或输入。")
                return result
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                raise failure() from exc
            finally:
                if proc.poll() is None:
                    proc.kill()

    def snapshot(self, route):
        return Snapshot([Message(**msg) for msg in self._call({"route": asdict(route)})["messages"]])

    def open_route(self, route):
        return Snapshot([Message(**msg) for msg in self._call({"route": asdict(route), "open": True})["messages"]])

    def send(self, route, text, last, submit):
        self._call({"route": asdict(route), "text": text, "last": last}, submit)


def worker():
    from .atspi import NativeDesktop
    from .managed_clients import paths

    def authorize(click):
        sys.stdout.buffer.write(line({"authorize": True}))
        sys.stdout.buffer.flush()
        if sys.stdin.buffer.readline(16) != b"confirm\n":
            raise failure()
        click()
        sys.stdout.buffer.write(b"clicked\n")
        sys.stdout.buffer.flush()

    try:
        raw = sys.stdin.buffer.readline(128 * 1024)
        request = json.loads(raw)
        route = Route(**request["route"])
        if route.platform not in SELF_TITLES:
            raise failure()
        ui = NativeDesktop(paths() / "native-ui.lock")
        with ui.writer():
            if "text" in request:
                ui.send(route, request["text"], request["last"], authorize)
                result = {"sent": True}
            else:
                view = ui.open_route(route) if request.get("open") is True else ui.snapshot(route)
                result = {"messages": [asdict(msg) for msg in view.messages]}
        encoded = line(result)
        if len(encoded) > LIMIT:
            raise failure()
    except AssistantError as exc:
        encoded = line({"error": exc.code})
    except Timeout:
        encoded = line({"error": "desktop_busy"})
    sys.stdout.buffer.write(encoded)
    return 0
