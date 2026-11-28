"""Match a native group reply to a previously admitted message in that exact conversation."""

import re
from datetime import datetime

from companion_core.address_names import vocative
from companion_core.contracts import ActorRef, stable_key
from companion_core.events import utc_time


def bind(store, db, raw, identity, event, version):
    if not vocative(event):
        return
    references = [p.get("replyElement") for p in raw.get("elements", ()) if p.get("elementType") == 7]
    if not references:
        return
    # An unresolved explicit reply must never fall through to the bare-vocative lookup.
    store.set_state("address-quoted:" + event.id, version, db)
    if len(references) != 1 or not isinstance(references[0], dict):
        return
    reply = references[0]
    uin, uid, seq = (reply.get(k) for k in ("senderUid", "senderUidStr", "replayMsgSeq"))
    if (
        not isinstance(uin, str)
        or not isinstance(uid, str)
        or not re.fullmatch(r"[1-9][0-9]{0,19}", str(seq))
        or identity["friends"].get(uin) != uid
        or uin in (event.account, event.actor.user_id)
    ):
        return
    actor = ActorRef("qq", uin, event.account)
    room = event.metadata["qq"]["target_id"]
    rows = db.execute(
        "SELECT id,version,occurred FROM core_events WHERE conversation=? AND actor=? AND deleted=0 "
        "AND occurred<=? ORDER BY occurred DESC,id LIMIT 128",
        (event.thread, actor.key, utc_time(event.occurred_at)),
    ).fetchall()
    for row in rows:
        stamp = int(datetime.fromisoformat(row["occurred"]).timestamp())
        native = stable_key(
            "qq-native-message", event.account, identity["uid"], "group", room, uin, uid, stamp, str(seq)
        )
        if row["id"] == stable_key("event", "qq", event.account, native):
            store.set_state(
                "address-reply:" + event.id,
                {"id": row["id"], "revision": row["version"], "version": version},
                db,
            )
            return
