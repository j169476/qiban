"""Remote workbench protocol using real encrypted PostgreSQL stores, without network accounts."""
import base64
import hashlib
import os
import secrets
from contextlib import ExitStack
from uuid import uuid4

import pytest

from companion_core.errors import AssistantError
from companion_core.postgres import PostgresStore
from qiban.desktop_profile import desktop_profile
from qiban.desktop_runtime import DesktopRuntime
from qiban.remote_host import Session, owner
from qiban.remote_host_files import CHUNK
from qiban.remote_host_profile import linux_profile


@pytest.fixture
def installations(pg_store, tmp_path, monkeypatch):
    monkeypatch.setattr(os, "getuid", lambda: 1709, raising=False)
    with ExitStack() as resources:
        def create(*, desktop=False):
            schema = "remote_test_" + uuid4().hex
            with pg_store.db() as db:
                db.execute("CREATE SCHEMA " + schema)
            def drop():
                with pg_store.db() as db:
                    db.execute("DROP SCHEMA " + schema + " CASCADE")
            resources.callback(drop)
            key = secrets.token_bytes(32)
            options = {**pg_store.database._options, "options": "-c search_path=" + schema}
            store = PostgresStore(tmp_path / schema, options, key, desktop_profile() if desktop else linux_profile())
            resources.callback(store.database.close)
            (store.root / "ledger.key").write_bytes(key)
            store.migrate()
            assert store.initialize()["ok"]
            manager = owner(store)
            runtime = DesktopRuntime(manager, schema, adapters=(manager.room,))
            resources.callback(runtime.close)
            return manager
        yield create


def exchange(session, op, args=None, action="management"):
    value = {"action": action, "operation": op, "arguments": args or {}}
    if action == "management":
        value["request_id"] = uuid4().hex
    return session.dispatch(value)


def ok(*arg, **kwargs):
    result = exchange(*arg, **kwargs)
    assert result["ok"], result
    return result["result"]


def upload(session, name, body, purpose):
    def transfer(op, args):
        return ok(session, op, args, "remote-files")
    handle = transfer("begin", {"purpose": purpose, "name": name, "size": len(body)})["handle"]
    for offset in range(0, len(body), CHUNK):
        chunk = body[offset:offset + CHUNK]
        assert transfer("write", {"handle": handle, "offset": offset,
                                  "data": base64.b64encode(chunk).decode()})["offset"] == offset + len(chunk)
    return transfer("finish", {"handle": handle, "sha256": hashlib.sha256(body).hexdigest()})["path"]


def download(session, path):
    data = bytearray()
    while True:
        item = ok(session, "read", {"handle": path.split(":")[1], "offset": len(data)}, "remote-files")
        data.extend(base64.b64decode(item["data"], validate=True))
        assert len(data) == item["offset"]
        if item["eof"]:
            return bytes(data)


def test_connection_bound_lock_handles_and_stale_confirmation(installations, tmp_path):
    manager = installations()
    first = Session(manager, tmp_path)
    ok(first, "lock.enable", {"password": "synthetic-password"})
    room = ok(first, "session.status")["room_session"]
    backup = ok(first, "backups.create")
    token = ok(first, "backups.preview", {"name": backup["name"]})["token"]
    body = b"a" * (CHUNK + 5)
    path = upload(first, "note.txt", body, "files.import_file")
    assert ok(first, "files.import_file", {"path": path, "tags": []})["item"]["bytes"] == len(body)
    first.close()
    second = Session(manager, tmp_path)
    try:
        assert ok(second, "session.status")["locked"]
        assert exchange(second, "config.read", {"kind": "persona"})["error"] == "desktop_locked"
        assert not exchange(second, "begin", {"password": "replacement-password"}, "desktop-recovery")["ok"]
        ok(second, "session.unlock", {"password": "synthetic-password"})
        assert exchange(second, "room.queue", {"session": room})["error"] == "remote_session_expired"
        assert exchange(second, "begin", {"token": token}, "desktop-restore")["error"] == "remote_session_expired"
        with pytest.raises(AssistantError, match="句柄"):
            exchange(second, "files.import_file", {"path": path, "tags": []})
        with pytest.raises(AssistantError, match="句柄"):
            exchange(second, "files.import_file", {"path": "/etc/hostname", "tags": []})
        assert ok(second, "files.list", {"after": "", "limit": 5})["items"][0]["name"] == "note.txt"
    finally:
        second.close()


def test_portable_desktop_to_linux_preserves_physical_owner_and_files(installations, tmp_path):
    source, destination = installations(desktop=True), installations()
    original_owner = destination.owner
    with ExitStack() as stack:
        def session(manager):
            s = Session(manager, tmp_path)
            stack.callback(s.close)
            return s
        a, b = session(source), session(destination)
        payload = b"written in the source workbench"
        path = upload(a, "evidence.txt", payload, "files.import_file")
        file = ok(a, "files.import_file", {"path": path, "tags": []})["item"]
        pair = ok(a, "export", {"path": "transfer.ccbackup", "password": "test-recovery-password"},
                  "desktop-portable")
        backup = upload(b, pair["backup"], download(a, pair["download"]), "portable.preview")
        key = upload(b, pair["key_file"], download(a, pair["key_download"]), "portable.preview")
        preview = ok(b, "preview", {"backup": backup, "key_file": key, "password": "test-recovery-password"},
                     "desktop-portable")
        for path in (backup, key):
            ok(b, "discard", {"handle": path.split(":")[1]}, "remote-files")
        challenge = ok(b, "begin", {"token": preview["token"]}, "desktop-portable")
        restored = ok(b, "complete", {"challenge": challenge["challenge"]}, "desktop-portable")
        assert restored["restored"] and b.restart_required
        assert destination._owner() == original_owner and destination.room_actor() == source.actor
        assert destination.store.state("desktop-last-restore")["status"] == "complete"
        assert destination.runtime.held_platforms()
        assert destination.store.cipher.decrypt(
            bytes(_file(destination.store, file["id"])), "file-library", file["id"], file["sha256"]) == payload
        # The socket closes after completing the switch. The replacement runtime
        # reloads its authenticated identity and previous preservation catalogue.
        destination.runtime.close()
        reopened = owner(destination.store)
        new_runtime = DesktopRuntime(reopened, uuid4().hex, adapters=(reopened.room,))
        stack.callback(new_runtime.close)
        after = session(reopened)
        saved = ok(after, "preserved-list", {"after": ""}, "desktop-portable")["items"]
        assert len(saved) == 1 and saved[0]["usable"]
        assert new_runtime.role.scope == source.installation
        assert reopened.room_actor() == source.actor and new_runtime.held_platforms()
        preview = ok(after, "preserved-preview", {"handle": saved[0]["handle"]}, "desktop-portable")
        confirm = ok(after, "begin", {"token": preview["token"]}, "desktop-portable")
        assert ok(after, "complete", {"challenge": confirm["challenge"]}, "desktop-portable")["restored"]
        assert reopened.room_actor() == reopened.actor


def _file(store, identifier):
    with store.db() as db:
        return db.execute("SELECT body FROM file_library WHERE id=?", (identifier,)).fetchone()[0]


def test_linux_portable_pair_accepted_by_windows_desktop_validator(installations, tmp_path):
    from qiban.desktop_portable import DesktopPortable

    linux, windows = installations(), installations(desktop=True)
    key = (windows.store.root / "ledger.key").read_bytes()
    pair = DesktopPortable(linux, lambda: (linux.store.root / "ledger.key").read_bytes(), lambda **_: None)
    backup = tmp_path / "linux.ccbackup"
    password = "cross-platform-source-password"
    exported = pair.export(str(backup), password)
    restored = {}
    def staging(**args):
        restored.update(args)
        return {"switched": True, "restored": True, "restart_required": True}
    portable = DesktopPortable(windows, lambda: key, staging)
    preview = portable.preview(str(backup), str(tmp_path / exported["key_file"]), password)
    challenge = portable.begin(preview["token"])
    assert portable.complete(challenge["challenge"])["restored"]
    assert restored["source_blob"] == backup.read_bytes()
    assert restored["source_key"] != key
    legacy = windows.store.read("manifest")["data"]
    assert "credential_ref" not in legacy
    assert "credential_ref" in linux.store.read("manifest")["data"]
