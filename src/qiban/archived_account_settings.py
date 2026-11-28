"""Read settings from a pre-1.2 personal profile without loading platform drivers."""
from importlib.util import find_spec

from companion_core.contracts import stable_key

SETUP = "desktop-wechat-source-v1"


def has_local_connector():
    return find_spec("qiban.desktop_wechat") is not None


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
