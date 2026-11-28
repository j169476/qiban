"""Recipient-scoped display of the author of an attributed passage."""
import re

from . import events, privacy
from .contracts import Event, stable_key
from .errors import AssistantError
from .role_matters import contact_id

# Old reviewed ordinary facts sometimes contain a complete self-introduction
# instead of a separately typed name. Never mine incidental mentions for an alias.
INTROS = ("大家平时叫我", "我的昵称是", "我的网名是")
ENDINGS = ("", "。", ".", "！", "!")
LABEL = re.compile(r"[\w·-]{1,24}")
INTRO = re.compile("(?:" + "|".join(INTROS) + ")(" + LABEL.pattern + r")[。.!！]?")


def _attestation(store, row, target):
    body = privacy.unpack(store, row)
    if body.get("address_explicit"):
        # Scoped preferences (including historical ones) have their own current view.
        return None
    if not body["actor"] or body["actor"] != row["author"]:
        return None
    if row["category"] == "name":
        if body["subject"] != body["actor"] or body["evidence"] != "self":
            return None
        label = body["value"]
    else:
        if body["evidence"] != "general" or body["subject"] not in ("", body["actor"]):
            return None
        matched = INTRO.fullmatch(body["text"])
        if not matched:
            return None
        label = matched[1]
    if not LABEL.fullmatch(label) or privacy.mask(label) != label or not privacy.visible_slice(store, row, body, target):
        return None
    source = Event.from_dict(events.get(store, row["resource"][6:])["event"])
    from .address_names import local_passage
    if local_passage(store, source, target, label):
        return None
    original = source.text.strip()
    if row["category"] == "ordinary":
        if original != body["text"] or body["value"] not in ("", label, original):
            return None
    elif label not in body["text"] or body["text"] not in original or any(c in original for c in "“”‘’「」『』\""):
        return None
    return label


_ROWS = ("SELECT s.*,e.actor AS author FROM privacy_slices s JOIN core_events e "
         "ON e.id=substr(s.resource,7) AND s.source_version=e.version AND s.resource LIKE 'event/%' "
         "WHERE e.deleted=0 AND s.category IN ('ordinary','name') ")


def resolve(store, target, speakers, *, known=None, governed=None):
    """Only attach an unambiguous, currently visible, versioned self-attestation."""
    labels, pins = {}, []
    if not speakers or target.visibility not in {"private", "group"}:
        return labels, pins
    from .context_workspace import revision
    disabled = revision(store)["config"].get("disabled", ())
    if "relations" in disabled:
        return labels, pins
    with store.db() as db:
        key = store.state("privacy-index-key", None, db)
        for speaker in sorted(speakers):
            author = (known or {}).get(speaker)
            if author is None:
                anchor = db.execute("SELECT anchor FROM matter_contacts WHERE id=?", (speaker,)).fetchone()
                if not anchor:
                    continue
                try:
                    author = Event.from_dict(events.get(store, anchor[0])["event"])
                except AssistantError:
                    continue
            if contact_id(author) != speaker:
                continue
            people = privacy.same_people(store, author)
            names = {}
            from .address_profile import fact_address, group_address
            group = group_address(store, db, target, author, people)
            own = target.visibility == "private" and target.actor.key in people
            profile = None
            if (own or group is None) and "memory_records" not in disabled:
                profile = fact_address(store, db, target, author, people, governed)
            if group is not None and not (own and profile is not None):
                available = {name: evidence for name, evidence in group.items()
                             if not _ambiguous(store, db, target, people, name, key)}
                if available:
                    labels[speaker] = next(iter(available)) if len(available) == 1 else {
                        "address_options": [{"name": name, "usage": evidence.usage}
                                            for name, evidence in available.items()]}
                    for evidence in available.values():
                        pins.extend(evidence.pins)
                continue
            if profile is not None:
                if len(profile) != 1:
                    continue
                label, proof = next(iter(profile.items()))
                if not own and _ambiguous(store, db, target, people, label, key):
                    continue
                labels[speaker] = label
                pins.extend(proof)
                continue
            # A typed self-name is authoritative independently of ordinary chat volume.
            # Legacy whole-utterance attestations are a separate bounded fallback.
            if not key:
                continue
            for category in ("name", "ordinary"):
                candidates = db.execute(_ROWS + "AND s.category=? AND s.resource IN (SELECT resource FROM record_owners "
                                        "WHERE actor=ANY(?) AND resource LIKE 'event/%') AND e.actor=ANY(?) LIMIT 65",
                                        (category, sorted(people), sorted(people))).fetchall()
                if len(candidates) > 64:
                    break
                for row in sorted(candidates, key=lambda r: r["id"]):
                    label = _attestation(store, row, target)
                    if label:
                        names.setdefault(label, (row["id"], row["version"]))
                    if len(names) > 1:
                        break
                if names:
                    break
            if len(names) != 1:
                continue
            label, pin = next(iter(names.items()))
            if _ambiguous(store, db, target, people, label, key):
                continue
            labels[speaker] = label
            pins.append(pin)
    return labels, pins


def _ambiguous(store, db, target, people, label, key):
    if not key:
        return True
    spellings = [label, *(start + label + end for start in INTROS for end in ENDINGS)]
    rows = db.execute(_ROWS + "AND s.fingerprint=ANY(?) AND (NOT(e.actor=ANY(?)) OR EXISTS ("
                      "SELECT 1 FROM privacy_dependencies d WHERE d.fragment=s.id AND d.derived LIKE 'address-profile-%' "
                      "AND NOT(d.derived=ANY(?)))) LIMIT 65",
                      ([privacy.value_fingerprint(key, s) for s in spellings], sorted(people),
                       [stable_key("address-profile", person) for person in people])).fetchall()
    if len(rows) > 64:
        return True
    for row in rows:
        body = privacy.unpack(store, row)
        subject = body.get("address_subject")
        if subject and subject not in people:
            if (target.visibility == "group" and target.thread == body.get("thread")
                    and row["status"] != "corrected" and not body.get("address_pins")
                    and privacy.live_source(store,row,body)):
                return True
            if privacy.visible_slice(store, row, body, target):
                return True
        if row["author"] not in people:
            other = _attestation(store, row, target)
            if other and other.casefold() == label.casefold():
                return True
    return False


def projection(store, target, records, *, known=None, governed=None):
    speakers = {r["speaker"] for r in records if r.get("speaker")}

    def revision():
        with store.db() as db:
            return db.execute("SELECT revision FROM maintenance_revision WHERE singleton").fetchone()[0]

    checked = revision() if speakers else None
    labels, pins = resolve(store, target, speakers, known=known, governed=governed)

    def check():
        nonlocal checked
        if labels:
            # Time-limited authority can expire even without a write. Only repeat
            # candidate and homonym discovery when durable evidence may have changed.
            privacy.check_projection(store, target, pins)
            current = revision()
            if checked != current:
                if resolve(store, target, labels, known=known) != (labels, pins):
                    raise AssistantError("context_changed", "此收件会话可见的发言者称呼已变化")
                checked = current

    return labels, pins, check


def display(records, labels):
    return [{**r, "speaker": labels[r["speaker"]]} if r.get("speaker") in labels else r for r in records]


def signature(labels, pins):
    return stable_key("matter-speaker-labels", labels, pins)
