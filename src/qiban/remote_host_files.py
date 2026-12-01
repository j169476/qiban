"""Translate authenticated, session-scoped file handles into temporary server paths."""
import base64
import binascii
import hashlib
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from companion_core.errors import AssistantError
from companion_core.file_library import MAX_BYTES
from companion_core.input_images import MAX_BYTES as MAX_IMAGE
from companion_core.postgres_transfer import MAX_BACKUP

CHUNK = 256 * 1024
PREFIX = "qiban-file:"
UPLOAD = {"files.import_file": MAX_BYTES, "stickers.import_file": MAX_BYTES,
          "library.replace": MAX_BYTES, "room.post_files": MAX_IMAGE, "portable.preview": MAX_BACKUP}


def invalid():
    return AssistantError("remote_file", "文件句柄、文件大小或传输位置无效，请重新选择文件。")


def filename(value):
    if (not isinstance(value, str) or value in ("", ".", "..") or len(value.encode("utf8")) > 240
            or any(c in value for c in "/\\:") or any(ord(c) < 32 for c in value)):
        raise invalid()
    return value


@dataclass
class Item:
    path: Path
    purpose: str
    size: int
    position: int = 0
    ready: bool = False
    output: bool = False


class Transfers:
    def __init__(self, folder):
        self.tmp = TemporaryDirectory(prefix="files-", dir=folder)
        self.items = {}
        self.preview_inputs = None

    def close(self):
        self.clear_preview()
        self.items.clear()
        self.tmp.cleanup()

    def clear_preview(self):
        if self.preview_inputs is not None:
            self.preview_inputs.cleanup()
            self.preview_inputs = None

    def make(self, purpose, name, size, *, output=False):
        name = filename(name)
        if len(self.items) >= 16 or sum(i.size for i in self.items.values()) + size > MAX_BACKUP * 2 + MAX_BYTES:
            raise invalid()
        handle = secrets.token_hex(16)
        directory = Path(self.tmp.name) / handle
        directory.mkdir(mode=0o700)
        item = Item(directory / name, purpose, size, output=output)
        self.items[handle] = item
        return handle, item

    def fetch(self, handle):
        if not isinstance(handle, str) or handle not in self.items:
            raise invalid()
        return self.items[handle]

    def command(self, op, args):
        fields = {"begin": {"purpose", "name", "size"}, "write": {"handle", "offset", "data"},
                  "finish": {"handle", "sha256"}, "read": {"handle", "offset"}, "discard": {"handle"}}
        if not isinstance(op, str) or op not in fields or not isinstance(args, dict) or set(args) != fields[op]:
            raise invalid()
        if op == "begin":
            purpose, size, name = args["purpose"], args["size"], filename(args["name"])
            if not isinstance(purpose, str) or purpose not in UPLOAD:
                raise invalid()
            limit = UPLOAD[purpose]
            if purpose == "portable.preview":
                limit = {".cckey": 300, ".ccbackup": MAX_BACKUP}.get(Path(name).suffix.lower(), 0)
            if type(size) is not int or not 0 < size <= limit:
                raise invalid()
            handle, item = self.make(purpose, name, size)
            item.path.touch(mode=0o600, exist_ok=False)
            return {"handle": handle}
        handle = args["handle"]
        item = self.fetch(handle)
        if op == "discard":
            item.path.unlink(missing_ok=True)
            item.path.parent.rmdir()
            del self.items[handle]
            return {"discarded": True}
        if op == "finish":
            if item.output or item.position != item.size or not isinstance(args["sha256"], str):
                raise invalid()
            with item.path.open("rb") as source:
                digest = hashlib.file_digest(source, "sha256").hexdigest()
            if digest != args["sha256"]:
                raise invalid()
            item.ready = True
            return {"path": PREFIX + handle}
        offset = args["offset"]
        if type(offset) is not int or not 0 <= offset <= item.size:
            raise invalid()
        if op == "read":
            if not item.output or not item.ready:
                raise invalid()
            with item.path.open("rb") as source:
                source.seek(offset)
                chunk = source.read(CHUNK)
            end = offset + len(chunk)
            return {"data": base64.b64encode(chunk).decode("ascii"), "offset": end, "eof": end == item.size}
        encoded = args["data"]
        if (item.ready or item.output or offset != item.position or not isinstance(encoded, str)
                or len(encoded) > ((CHUNK + 2) // 3) * 4):
            raise invalid()
        try:
            chunk = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            raise invalid() from None
        if not 0 < len(chunk) <= min(CHUNK, item.size - offset):
            raise invalid()
        with item.path.open("ab") as sink:
            sink.write(chunk)
        item.position += len(chunk)
        return {"offset": item.position}

    def path(self, value, purpose):
        if not isinstance(value, str) or not value.startswith(PREFIX):
            raise invalid()
        item = self.fetch(value[len(PREFIX):])
        if not item.ready or item.output or item.purpose != purpose:
            raise invalid()
        return str(item.path)

    def exchange(self, message, dispatch):
        action, op, args = message.get("action"), message.get("operation"), message.get("arguments")
        if not isinstance(op, str) or not isinstance(args, dict):
            raise invalid()
        args = dict(args)
        export = (action, op) in {("management", "library.export"), ("desktop-portable", "export")}
        portable = action == "desktop-portable"
        if action == "management" and op in ("files.import_file", "stickers.import_file", "library.replace"):
            args["path"] = self.path(args.get("path"), op)
        elif action == "management" and op == "room.post_files":
            files = args.get("files")
            if not isinstance(files, list) or not 1 <= len(files) <= 3:
                raise invalid()
            if any(not isinstance(f, dict) or set(f) != {"path", "sha256"} for f in files):
                raise invalid()
            args["files"] = [{**f, "path": self.path(f["path"], op)} for f in files]
        elif portable and op == "preview":
            # The client discards each upload handle as soon as preview returns.
            # Pin the two completed immutable inputs until the separate restore
            # confirmation reopens and authenticates them (or this SSH session ends).
            self.clear_preview()
            self.preview_inputs = TemporaryDirectory(prefix="preview-", dir=self.tmp.name)
            for key in ("backup", "key_file"):
                source = Path(self.path(args.get(key), "portable.preview"))
                directory = Path(self.preview_inputs.name) / key
                directory.mkdir(mode=0o700)
                pinned = directory / source.name
                os.link(source, pinned)
                args[key] = str(pinned)
        elif export:
            handle, item = self.make(op, args.get("path"), 0, output=True)
            args["path"] = str(item.path)
        result = dispatch({**message, "arguments": args})
        if portable and (op in ("cancel", "complete", "preserved-preview") or op == "preview" and not result.get("ok")):
            self.clear_preview()
        if not export:
            return result
        if result.get("ok") is not True:
            self.command("discard", {"handle": handle})
            return result
        item.size, item.ready = item.path.stat().st_size, True
        detail = dict(result["result"], download=PREFIX + handle)
        if portable:
            original = item.path.with_suffix(".cckey")
            key_handle, key = self.make(op, original.name, original.stat().st_size, output=True)
            original.rename(key.path)
            key.ready = True
            detail["key_download"] = PREFIX + key_handle
        return {**result, "result": detail}
