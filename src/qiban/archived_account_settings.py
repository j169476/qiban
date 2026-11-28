"""State keys retained when restoring a pre-1.2 Windows personal profile."""
from companion_core.contracts import stable_key

SETUP = "desktop-wechat-source-v1"


def enrollment_key(installation):
    account = stable_key("wechat-collector-v1", installation)
    return "wechat-db-enrollment:" + stable_key("logical-account", account)


def legacy_login(store, installation, db=None):
    setup = store.state(SETUP, db=db)
    snapshot = store.state(enrollment_key(installation), db=db) if setup else None
    if snapshot and snapshot["enrollment"]["account_id"] == setup["identity"]:
        return snapshot["enrollment"]["self_username"]


def selection(store, installation, db=None):
    value = store.state(stable_key("desktop-wechat-selection", installation), db=db)
    if value is not None:
        return value
    old = legacy_login(store, installation, db)
    return {"revision": 0, "selected": old, "accounts": [old] if old else []}


def profile(store, installation, login, db=None):
    if login == legacy_login(store, installation, db):
        return installation, SETUP
    scoped = stable_key("desktop-wechat-profile", installation, login)
    return scoped, scoped
