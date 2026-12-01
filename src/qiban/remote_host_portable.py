"""Portable backup handoff for the Linux user's existing PostgreSQL database."""
import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timezone

from companion_core import portable_validation as fields
from companion_core import postgres_transfer
from companion_core.cipher import ContentCipher
from companion_core.contracts import ActorRef
from companion_core.errors import AssistantError
from companion_core.governance import GovernanceRepository
from companion_core.runtime_keys import DESKTOP_PLATFORMS
from companion_core.storage import utcnow

from . import desktop_identity
from .desktop_backups import RESTORE, finish_pending
from .desktop_management import LOCK
from .desktop_portable import MAX_BACKUP, PRESERVATION, DesktopPortable
from .desktop_runtime import HOLD, PREFERENCES


class Preserved:
    """List only preservation copies made in this installation's private store."""

    def __init__(self, manager, key):
        self.root = manager.store.root / "history" / PRESERVATION
        self.installation, self.key = manager.installation, key
        self.secret = secrets.token_bytes(32)

    def entries(self):
        if self.root.is_symlink() or self.root.parent.is_symlink():
            raise AssistantError("portable_path", "保全目录不能是链接。")
        items = []
        for path in self.root.glob("*.ccbackup"):
            if (not re.fullmatch(r"[0-9a-f]{32}\.ccbackup", path.name)
                    or path.is_symlink() or not path.is_file()):
                continue
            info = path.stat()
            token = hmac.new(self.secret, path.name.encode("ascii"), hashlib.sha256).hexdigest()
            items.append({"handle": token, "name": path.name, "usable": 0 < info.st_size <= MAX_BACKUP,
                          "bytes": info.st_size, "taken_at": datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat()})
        return sorted(items, key=lambda item: (item["taken_at"], item["name"]), reverse=True)

    def page(self, after):
        items = self.entries()
        if after:
            index = next((i for i, item in enumerate(items) if item["handle"] == after), None)
            if index is None:
                raise AssistantError("preserved_changed", "保全资料列表已改变。")
            items = items[index + 1:]
        shown = items[:20]
        return {"items": shown, "next": shown[-1]["handle"] if len(items) > 20 else ""}

    def open(self, handle):
        for item in self.entries():
            if item["handle"] == handle and item["usable"]:
                return {**self.reopen(self.installation, item["name"]), "taken_at": item["taken_at"]}
        raise AssistantError("preserved_changed", "保全资料不存在，请重新预览。")

    def reopen(self, keyref, name):
        if keyref != self.installation or not any(i["name"] == name and i["usable"] for i in self.entries()):
            raise AssistantError("preserved_changed", "保全资料不存在，请重新预览。")
        _, blob = DesktopPortable._read(str(self.root / name), MAX_BACKUP, "保全资料")
        return {"name": name, "keyref": keyref, "key": self.key(), "blob": blob}


def rekey(snapshot, source_key, dest_key, profile):
    """Keep the installed encryption key, database and Unix permissions unchanged.

    Use the same registered AEAD column / associated-data definitions as portable
    validation. No plaintext is persisted while moving the payload to its new key.
    """
    fields.validate_snapshot(snapshot, source_key, profile)
    if hmac.compare_digest(source_key, dest_key):
        return
    source, target = ContentCipher(source_key), ContentCipher(dest_key)
    for field in (*fields.CIPHER_PAYLOADS, *fields.LEDGER_PAYLOADS, *fields.LEGACY_LEDGER_PAYLOADS):
        block = snapshot["tables"][field.table]
        if not block["rows"]:
            continue
        index = {k: i for i, k in enumerate(block["columns"])}
        column = index[field.column]
        for row in block["rows"]:
            value = row[column]
            if value is None:
                continue
            if isinstance(field, fields.CipherPayload):
                kind = row[index[field.kind_column]] if field.kind_column else field.kind
                aad = (kind, row[index[field.id_column]], row[index[field.version_column]])
                raw = base64.b64decode(value["$bytes"], validate=True)
            else:
                domain = field.prefix + row[index[field.key_column]] if field.key_column else field.domain
                aad = ("ledger", domain, "v1")
                raw = base64.b64decode(value[len(fields.LEDGER_PREFIX):], validate=True)
            encoded = base64.b64encode(target.encrypt(source.decrypt(raw, *aad), *aad)).decode("ascii")
            row[column] = {"$bytes": encoded} if isinstance(field, fields.CipherPayload) else fields.LEDGER_PREFIX + encoded
    fields.validate_snapshot(snapshot, dest_key, profile)


def portable_host(manager):
    store = manager.store

    def key():
        return (store.root / "ledger.key").read_bytes()

    def stage(*, source_blob, source_key, expected_current_fingerprint, preservation, source_name,
              source_mode="portable"):
        snapshot = postgres_transfer.unpack(source_blob, DesktopPortable._backup_key(source_key))
        rekey(snapshot, source_key, key(), store.profile)
        with store.lock:
            owner, lock = manager._owner(), manager._lock()
            prefs = store.state(PREFERENCES)
            generation = secrets.token_hex(16)

            def finalize(db):
                old_owner = desktop_identity.current_owner(store, db)
                installation = old_owner["installation"]
                actor = ActorRef(**old_owner["actor"])
                if actor.platform != "local" or actor.scope != installation:
                    raise AssistantError("portable_source_identity", "备份的安装使用者身份无效。")
                role = desktop_identity.verify_role(store, store.state(desktop_identity.ROLE, None, db),
                                                    installation=installation, owner=actor)
                logical_owner = desktop_identity.resolve(store, installation=installation, owner=actor, db=db) or actor
                previous = desktop_identity.binding(store, db)
                store.set_state(desktop_identity.OWNER, owner, db)
                store.set_state(LOCK, {**lock, "revision": lock["revision"] + 1}, db)
                store.set_state(PREFERENCES, prefs, db)
                if source_mode == "preserved":
                    if old_owner != owner:
                        raise AssistantError("preserved_source", "保全资料不属于本机。")
                    desktop_identity.restore_local(store, role=role.as_dict(), existing=previous, db=db)
                else:
                    desktop_identity.bind(store, installation=manager.installation, owner=manager.actor,
                                          room=logical_owner, logical_role=role,
                                          source={"installation": installation, "at": utcnow()}, db=db)
                # The source cannot pair a Linux client's live windows or resume a CLI watcher.
                db.execute("DELETE FROM state WHERE key LIKE 'linux-%' OR key LIKE 'desktop-request:%'")
                # Native login is a property of this host, not of a portable
                # role. In particular a foreign project id must never select a
                # matching account from an existing Secret Service keyring.
                if source_mode == "portable":
                    doc = store.read("manifest")
                    values = {**doc["data"], "credential_ref": "main", "account_uid": ""}
                    if values != doc["data"]:
                        store.write("manifest", values, doc["version"], "linux_portable_restore", allow_locked=True)
                manager.runtime.preserve_after_restore(db)
                store.set_state(HOLD, {"format": 1, "generation": generation, "platforms": list(DESKTOP_PLATFORMS),
                                       "at": utcnow()}, db)
                store.set_state(RESTORE, {"id": generation, "status": "assets_pending", "role_started": False,
                                          "source": source_mode, "source_name": source_name,
                                          "preservation_name": preservation["name"], "completed_at": utcnow()}, db)
                GovernanceRepository(store).audit(manager.actor.key, "linux_portable_restore", generation, db=db)

            postgres_transfer.restore_snapshot(store, snapshot, expected=expected_current_fingerprint, finalize=finalize)
            finish_pending(store)
        return {"switched": True, "restored": True, "restart_required": True}

    return DesktopPortable(manager, key, stage, preserved=Preserved(manager, key))
