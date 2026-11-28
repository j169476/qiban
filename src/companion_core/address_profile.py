"""Read an address for one subject and one audience. All index hits are untrusted hints."""

import json
from datetime import datetime, timezone
from typing import NamedTuple

from . import events, fact_index, privacy
from .address_names import LABEL, SOLE_NAME, local_passage, self_names, usage
from .contracts import Event, stable_key
from .governance import GovernedContext


def fact_address(store, db, target, author, people, governed):
    """The private dossier can guide its own conversation. Other readers need an independent visible slice."""
    threads = {
        (r["actor"], r["account"], r["thread"])
        for r in db.execute(
            "SELECT actor,account,thread FROM matter_contacts WHERE actor=ANY(?)", (sorted(people),)
        )
    }
    threads.add((author.actor.key, author.account, author.thread))
    scopes = [fact_index.scope(store, *key) for key in threads]
    rows = db.execute(
        "SELECT i.*,c.source_ref,p.valid,p.classification,p.expires_at FROM personal_fact_index i "
        "JOIN content_records c USING(kind,id) LEFT JOIN governance_policies p ON p.resource='memories/'||i.id "
        "WHERE i.scope=ANY(?) AND i.version=c.version AND i.attribute='preferred_name'",
        (scopes,),
    ).fetchall()
    if not rows:
        return None
    headers = [{**dict(row), "supersedes": json.loads(row["supersedes"])} for row in rows]
    now = datetime.now(timezone.utc)
    active = {h["id"] for h in headers if datetime.fromisoformat(h["valid_from"]) <= now}
    superseded = {old for h in headers if h["id"] in active for old in h["supersedes"]}
    active.difference_update(superseded)
    local = target.visibility == "private" and target.actor.key in people
    here = fact_index.scope(store, target.actor.key, target.account, target.thread)
    access = governed or GovernedContext(store, target)
    found = {}
    applicable = False
    for h in headers:
        local_fact = local and h["scope"] == here
        group_key, _, _ = h["value_key"].partition(":")
        if not local_fact and group_key in {fact_index.key(store, "private"), fact_index.key(store, "group")}:
            continue
        applicable = True
        if (
            h["id"] not in active
            or not h["valid"]
            or h["classification"] in {"restricted", "unclassified", "secret"}
            or h["expires_at"] is not None
            and h["expires_at"] <= now.timestamp()
        ):
            continue
        if local_fact:
            record = access.read("memories", h["id"])
            if record is None:
                continue
            data = record["data"]["fact"]
            if (data["actor"], data["account"], data["conversation"]) != (
                target.actor.key,
                target.account,
                target.thread,
            ):
                continue
            rank = 0 if (data.get("name_usage") or usage(data["quote"], "private")) != "general" else 1
            label = data["value"]
            if LABEL.fullmatch(label) and privacy.mask(label) == label:
                found.setdefault(rank, {})[label] = []
            continue
        # Never read another person's raw fact. Only independently authorized event
        # fragments may supply the display text. An index digest is not permission.
        for row in db.execute(
            "SELECT s.*,e.actor AS author FROM privacy_slices s JOIN core_events e ON s.resource='event/'||e.id "
            "AND e.version=s.source_version WHERE e.deleted=0 AND e.id=? AND e.actor=ANY(?) "
            "AND s.category IN ('name','ordinary')",
            (h["source_ref"], sorted(people)),
        ):
            body = privacy.unpack(store, row)
            if not privacy.visible_slice(store, row, body, target):
                continue
            from .matter_speakers import _attestation

            source = Event.from_dict(events.get(store, h["source_ref"])["event"])
            label = _attestation(store, row, target)
            options = [label] if label else []
            if (
                row["category"] == "ordinary"
                and body["evidence"] == "general"
                and body["actor"] == source.actor.key
            ):
                options.extend(
                    n for n, clause in self_names(source.text, source.visibility) if clause in body["text"]
                )
            for label in options:
                if h["value_key"] in {
                    fact_index.value_key(store, "preferred_name", label),
                    fact_index.value_key(store, "preferred_name", label, "general"),
                } and not local_passage(store, source, target, label):
                    found.setdefault(2, {})[label] = [(row["id"], row["version"])]
    return found[min(found)] if found else {} if applicable else None


class GroupAddress(NamedTuple):
    usage: str
    pins: list[tuple[str, str]]


def _replaced_self_name(store, db, room, people, label):
    """A peer vote must not restore the subject's explicitly replaced name."""
    key = store.state("privacy-index-key", None, db)
    if not key:
        return True
    query = (
        "SELECT s.*,e.occurred FROM privacy_slices s JOIN core_events e ON s.resource='event/'||e.id "
        "AND s.source_version=e.version WHERE e.conversation=? AND e.actor=ANY(?) AND e.deleted=0 "
        "AND s.category='name' AND EXISTS (SELECT 1 FROM privacy_dependencies d "
        "WHERE d.fragment=s.id AND d.derived LIKE 'address-profile-%') ")
    rows = db.execute(query + "AND s.fingerprint=? ORDER BY e.occurred DESC LIMIT 17",
        (room, sorted(people), privacy.value_fingerprint(key, label)),
    ).fetchall()
    for row in rows:
        body = privacy.unpack(store, row)
        if body.get("address_explicit") and body.get("address_value") == label:
            previous = row["occurred"]
            break
    else:
        return len(rows) > 16
    # Later ordinary chat never enters this lookup. A subsequent neutral self-
    # introduction must not erase an earlier explicit change away from this name.
    later = db.execute(query + "AND e.occurred>=? ORDER BY e.occurred DESC LIMIT 17",
                       (room, sorted(people), previous)).fetchall()
    if len(later) > 16:
        return True
    for row in later:
        body = privacy.unpack(store, row)
        if not body.get("address_explicit") or body.get("address_value") == label:
            continue
        source = Event.from_dict(events.get(store, row["resource"][6:])["event"])
        for name, clause in self_names(source.text, "group"):
            if name == body.get("address_value"):
                prefix = clause[:clause.rindex(name)]
                if SOLE_NAME.search(prefix) or any(marker in prefix for marker in ("改", "以后", "今后", "现在")):
                    return True
    return False


def group_address(store, db, target, author, people):
    """Resolve the subject's preference and independent peer usage within one audience."""
    indexes = [stable_key("address-profile", p) for p in people]
    room = target.thread if target.visibility == "group" else author.thread if author.visibility == "group" else None
    room_filter = "AND e.conversation=? " if room else ""
    rows = db.execute(
        "SELECT * FROM (SELECT s.*,e.actor AS observer,e.conversation,e.occurred,"
        "dense_rank() OVER(PARTITION BY e.actor,e.conversation ORDER BY e.occurred DESC) AS recent "
        "FROM privacy_dependencies d JOIN privacy_slices s ON d.fragment=s.id "
        "JOIN core_events e ON s.resource='event/'||e.id AND s.source_version=e.version "
        "WHERE d.derived=ANY(?) AND e.deleted=0 AND e.platform='qq' " + room_filter + ") candidates WHERE recent=1 "
        "ORDER BY conversation,observer,id LIMIT 129",
        (indexes, room) if room else (indexes,),
    ).fetchall()
    if len(rows) > 128:
        return {}
    by_room = {}
    sole_address = set()
    for row in rows:
        body = privacy.unpack(store, row)
        if body.get("address_subject") not in people or body["visibility"] != "group":
            continue
        if body.get("address_pins"):
            continue
        if target.visibility == "private":
            # A scoped group address only follows the subject to a member of that group.
            members = sorted(privacy.same_people(store, target))
            if not db.execute(
                "SELECT 1 FROM core_events WHERE conversation=? AND actor=ANY(?) AND deleted=0 "
                "AND occurred<=? LIMIT 1",
                (row["conversation"], members, row["occurred"]),
            ).fetchone():
                continue
        if not privacy.visible_slice(store, row, body, target):
            continue
        label = body.get("address_value") or body["value"]
        if not LABEL.fullmatch(label) or privacy.mask(label) != label:
            continue
        source = Event.from_dict(events.get(store, row["resource"][6:])["event"])
        own = row["observer"] in people
        if own != bool(body.get("address_explicit")):
            continue
        if own:
            for name, clause in self_names(source.text, "group"):
                if name == label:
                    prefix = clause[:clause.rindex(label)]
                    if SOLE_NAME.search(prefix):
                        sole_address.add(row["conversation"])
        observer = min(privacy.same_people(store, source))
        evidence = by_room.setdefault(row["conversation"], {}).setdefault(own, {})
        evidence.setdefault(label, {})[observer] = (row["id"], row["version"])

    # An unscoped private target may share several groups. Only combine the two
    # usage contexts when both were independently established in the same group.
    result = None
    for room, evidence in by_room.items():
        owner = evidence.get(True, {})
        peers = evidence.get(False, {})
        if len(owner) > 1:
            return {}
        found = {}
        for name, votes in owner.items():
            found[name] = GroupAddress("本人在该群认可的称呼", list(votes.values()))
        if len(peers) == 1 and room not in sole_address:
            name, votes = next(iter(peers.items()))
            if (len(votes) >= 2 and name not in found
                    and not (owner and _replaced_self_name(store, db, room, people, name))):
                found[name] = GroupAddress("多位群友在该群实际使用的称呼", list(votes.values()))
        if not found:
            if len(peers) > 1:
                return {}
            continue
        if result is None:
            result = found
        elif {k: value.usage for k, value in result.items()} == {k: value.usage for k, value in found.items()}:
            for name, observation in found.items():
                result[name].pins.extend(observation.pins)
        else:
            return {}
    return result
