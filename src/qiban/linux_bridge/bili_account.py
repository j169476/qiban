"""Use the desktop Bilibili login workflow with the Linux user's existing Secret Service entry."""
from filelock import FileLock

from bili_assistant import credentials
from companion_core.errors import AssistantError
from qiban.desktop_bili import DesktopBili
from qiban.desktop_bili_connector import BoundCredentials


class LinuxCredentials(BoundCredentials):
    def save_refresh(self, credential, expected):
        # The shared Bilibili maintenance path already holds credential.lock here.
        credentials.validate_credential(credential)
        with self.broker.lock:
            self._current(expected)
            if str(credential.dedeuserid) != self.uid:
                raise AssistantError("account_changed", "续期返回了不同的 B 站账号。")
            credentials._save(self.broker.manager.store, credential)


class LinuxBili(DesktopBili):
    def _account(self):
        store = self.manager.store
        manifest = store.read("manifest")
        uid = manifest["data"]["account_uid"]
        if not uid:
            return None
        cookies = {}
        try:
            credential = credentials.load(store)
            cookies = {key: getattr(credential, key, None) for key in credentials.FIELDS}
        except AssistantError as exc:
            if exc.code not in ("login_required", "credential_invalid"):
                raise
        if cookies and str(credential.dedeuserid) != uid:
            raise AssistantError("account_changed", "Linux 密钥环中的 B 站身份与当前绑定不一致。")
        return {"uid": uid, "name": store.state("linux-bili-name:" + uid, uid),
                "revision": manifest["version"],
                "cookies": cookies}

    def _view(self, account):
        value = super()._view(account)
        if account and not account["cookies"] and self.state in ("idle", "checked", "saved"):
            value["message"] = "服务器保留了此 B 站账号的绑定，请重新登录以更新密钥环凭据。"
        return value

    def require_run_account(self, accounts):
        super().require_run_account(accounts)
        self.credential_provider(accounts[0][1]).load()

    def save_account(self, saved):
        from bilibili_api import Credential

        store = self.manager.store
        with FileLock(str(store.runtime / "credential.lock"), timeout=0):
            manifest = store.read("manifest")
            revision = manifest["version"] if manifest["data"]["account_uid"] else None
            if revision != self.original:
                raise AssistantError("account_changed", "登录期间 B 站绑定已更新，请重新核对。")
            credentials._save(store, Credential(**saved["cookies"]))
            store.write("manifest", {**manifest["data"], "account_uid": saved["uid"]},
                        manifest["version"], "desktop-login", allow_locked=True)
            store.set_state("linux-bili-name:" + saved["uid"], saved["name"])

    def credential_provider(self, uid):
        return LinuxCredentials(self, uid)
