"""Machine-local transport preference, deliberately outside role backups."""
import contextlib
import json
import os
import socket
import stat
import threading

from companion_core.errors import AssistantError
from companion_core.storage import atomic_write


class TransportAccess:
    def __init__(self, root):
        self.path = root / "management-access.json"
        self.valid = True
        self.enabled = False
        try:
            info = self.path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or not 0 < info.st_size <= 256):
                raise ValueError("permissions")
            value = json.loads(self.path.read_bytes())
            if (not isinstance(value, dict) or set(value) != {"version", "enabled"}
                    or type(value["version"]) is not int or value["version"] != 1 or type(value["enabled"]) is not bool):
                raise ValueError("settings")
            self.enabled = value["enabled"]
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self.valid = False

    def command(self, operation):
        if operation not in ("status", "enable-ssh", "disable-ssh"):
            raise AssistantError("access_operation", "未知的本机连接设置。")
        if operation != "status":
            setting = operation == "enable-ssh"
            # os.replace publishes a new private regular file even if a broken
            # older configuration was a link; never follow it when writing.
            atomic_write(self.path, json.dumps({"version": 1, "enabled": setting}).encode())
            self.enabled, self.valid = setting, True
        return {"local_available": True, "remote_enabled": self.enabled, "settings_valid": self.valid,
                "connection_mode": "ssh" if self.enabled else "local"}


class ConnectionLease:
    """Revocation closes an idle connection. An admitted write can return its real receipt."""
    def __init__(self, conn):
        self.conn = conn
        self.lock = threading.Lock()
        self.revoked = self.pending = False

    def revoke(self):
        with self.lock:
            self.revoked = True
            if not self.pending:
                self._shutdown()

    def _shutdown(self):
        with contextlib.suppress(OSError):
            self.conn.shutdown(socket.SHUT_RDWR)

    def admit(self):
        with self.lock:
            if self.revoked:
                return False
            self.pending = True
            return True

    def finish(self):
        with self.lock:
            self.pending = False
            if self.revoked:
                self._shutdown()
            return self.revoked
