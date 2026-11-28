"""Durable reconsideration of events whose proposed action was certainly not sent."""
import json
from datetime import datetime, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo

TEMPORARY = {
    "interval", "quota_exhausted", "reply_loop_limit", "model_quota", "outside_hours",
    "before_send_cancelled", "core_before_send_cancelled", "policy_changed", "context_changed",
    "run_suspended", "not_running", "stale_generation", "chat_archived", "duration_complete",
    "desktop_window_obscured", "desktop_focus_changed", "desktop_editor_not_focused",
    "desktop_existing_draft", "desktop_draft_changed", "desktop_busy", "desktop_clipboard_busy",
    "bridge_chat_not_identified",
}
MAX_AGE = timedelta(days=3)
MAX_DEFERRALS = 5


def key(event):
    return "core-delivery:" + event.id


def config_token(store):
    values = {kind: store.read(kind)["version"]
              for kind in ("manifest", "policy", "preferences", "persona", "companion")}
    # Wake pre-0.9.1 waits in the indexed inbox query when scheduling rules change.
    values["delivery_rules"] = 2
    return sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def finish(core, event, version, run, reason="completed"):
    with core.store.lock, core.store.db() as db:
        source = db.execute("SELECT version,deleted FROM core_events WHERE id=?", (event.id,)).fetchone()
        if not source or source["deleted"] or source["version"] != version:
            return {"status": "superseded"}
        old = core.store.state(key(event), {}, db)
        core.store.set_state(key(event), {**old, "owner": run["owner"], "version": version,
                             "status": "completed", "reason": reason,
                             "updated_at": core.clock().isoformat()}, db)
        core.store.set_state("core-processed:" + event.id, version, db)


def eligible(core, event, version, run, *, keep_pending=False):
    record = core.store.state(key(event))
    if not record or record.get("version") != version:
        return True
    if record["status"] != "deferred" or record["owner"] != run["owner"]:
        return False
    if not keep_pending and core.clock() - datetime.fromisoformat(event.occurred_at) > MAX_AGE:
        finish(core, event, version, run, "expired")
        return False
    if record.get("attempts", 0) >= MAX_DEFERRALS:
        finish(core, event, version, run, "retry_limit")
        return False
    return (record.get("reason") == "outside_hours"  # Old unsent waits no longer depend on wall-clock hours.
            or core.clock() >= datetime.fromisoformat(record["due_at"])
            or record.get("config_token") != config_token(core.store))


def retry_at(now, policy, reason):
    if reason in {"quota_exhausted", "reply_loop_limit", "model_quota"}:
        local = now.astimezone(ZoneInfo(policy["timezone"]))
        due = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    elif reason == "interval":
        due = now + timedelta(seconds=max(1, policy["min_action_interval_seconds"]))
    elif reason == "outside_hours":
        due = now  # Compatibility only; new scheduling never emits this reason.
    else:
        due = now + timedelta(seconds=30)
    return due


def defer(core, event, version, run, reason):
    now = core.clock()
    due = retry_at(now, core.store.read("policy")["data"], reason)
    with core.store.lock, core.store.db() as db:
        source = db.execute("SELECT version,deleted FROM core_events WHERE id=?", (event.id,)).fetchone()
        if not source or source["deleted"] or source["version"] != version:
            return {"status": "superseded"}
        old = core.store.state(key(event), {}, db)
        attempts = old.get("attempts", 0) if old.get("version") == version else 0
        record = {"owner": run["owner"], "version": version, "status": "deferred", "reason": reason,
                  "attempts": attempts + 1, "due_at": due.isoformat(), "updated_at": now.isoformat(),
                  "config_token": config_token(core.store)}
        core.store.set_state(key(event), record, db)
    return record


def retryable(row, store=None):
    """A receipt with an explicit pre-send cancellation can release its dedupe key."""
    result = (store.ledger_decode("core_actions.result", row["result"]) if store and row["result"]
              else json.loads(row["result"] or "{}"))
    return row["status"] == "cancelled" and result.get("error") in TEMPORARY
