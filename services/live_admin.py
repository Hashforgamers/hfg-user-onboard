"""Hash Live moderation for the super admin console.

The Hash app reads and writes its live streams straight from Firestore, so there is no
server in the path when a gamer goes live. This module works on the same documents with
the service account:

* ending a stream sets ``is_live`` to false, which every open app picks up at once;
* blocks, rules and the moderation log live in collections the app cannot read
  (``live_blocks``, ``live_settings``, ``live_moderation``, ``live_removed``);
* the app does not know about blocks or rules, so ``sweep`` enforces them. It runs each
  time the console loads Hash Live and from a cron job.

Stream and host documents are readable by every signed-in gamer: never write a team
member's name or email on them. Those go to ``live_moderation``.
"""
import re
from datetime import datetime, timedelta, timezone

from firebase_admin import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

STREAMS, HOSTS, UPCOMING = "live_streams", "live_hosts", "upcoming_streams"
BLOCKS, SETTINGS, LOG, REMOVED = "live_blocks", "live_settings", "live_moderation", "live_removed"

APP_MAX_HOURS = 48  # the app ends a stream itself after this long
DEFAULT_SETTINGS = {"go_live_enabled": True, "max_hours": 12, "blocked_words": []}
RECENT_LIMIT, HOST_LIMIT, UPCOMING_LIMIT, MESSAGE_LIMIT, LOG_LIMIT = 40, 40, 40, 100, 20
_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}\Z")


class LiveAdminError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _client(client=None):
    return client or firestore.client()


def _now():
    return datetime.now(timezone.utc)


def _iso(value):
    return value.astimezone(timezone.utc).isoformat() if isinstance(value, datetime) else None


def _number(value):
    return max(0, int(value)) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _check_id(value, what="stream"):
    if not isinstance(value, str) or not _ID.match(value):
        raise LiveAdminError(f"This {what} was not found.", 404)
    return value


def _reason(value):
    reason = " ".join(str(value or "").split())
    if not 3 <= len(reason) <= 200:
        raise LiveAdminError("Give a reason (3 to 200 characters).")
    return reason


def _where(query, field, op, value):
    return query.where(filter=FieldFilter(field, op, value))


def _started(data):
    for key in ("live_started_at", "created_at", "updated_at"):
        if isinstance(data.get(key), datetime):
            return data[key]
    return None


def _stream(doc, blocked=()):
    data = doc.to_dict() or {}
    started = _started(data)
    return {
        "id": doc.id, "title": str(data.get("title") or "Untitled stream"), "game": str(data.get("game") or ""),
        "youtube_url": str(data.get("youtube_url") or ""), "host_uid": str(data.get("host_uid") or ""),
        "host_name": str(data.get("host_name") or "Host"), "host_photo_url": str(data.get("host_photo_url") or ""),
        "from_cafe": data.get("streaming_from_cafe") is True, "is_live": data.get("is_live") is True,
        "viewers": _number(data.get("viewer_count")), "started_at": _iso(started), "updated_at": _iso(data.get("updated_at")),
        "hidden": bool(data.get("hidden_by_hash")), "ended_by_hash": bool(data.get("ended_by_hash")),
        "host_blocked": str(data.get("host_uid") or "") in blocked,
    }


def _log(client, actor, action, target, detail=""):
    client.collection(LOG).add({"actor": str(actor)[:120], "action": action, "target": str(target)[:200],
                                "detail": str(detail)[:300], "at": firestore.SERVER_TIMESTAMP})


def _blocked(client):
    return {doc.id: doc.to_dict() or {} for doc in client.collection(BLOCKS).limit(500).stream()}


# ---------- rules ----------

def settings(client=None):
    data = _client(client).collection(SETTINGS).document("config").get().to_dict() or {}
    return {key: data.get(key, default) for key, default in DEFAULT_SETTINGS.items()}


def save_settings(raw, actor, client=None):
    client = _client(client)
    if not isinstance(raw, dict):
        raise LiveAdminError("Supply the rules to save.")
    values = {}
    if "go_live_enabled" in raw:
        if not isinstance(raw["go_live_enabled"], bool):
            raise LiveAdminError("Turn Go Live on or off.")
        values["go_live_enabled"] = raw["go_live_enabled"]
    if "max_hours" in raw:
        if type(raw["max_hours"]) is not int or not 1 <= raw["max_hours"] <= APP_MAX_HOURS:
            raise LiveAdminError(f"The longest stream must be 1 to {APP_MAX_HOURS} hours.")
        values["max_hours"] = raw["max_hours"]
    if "blocked_words" in raw:
        words = raw["blocked_words"]
        if not isinstance(words, list) or len(words) > 200 or not all(isinstance(w, str) for w in words):
            raise LiveAdminError("Enter up to 200 blocked words.")
        cleaned = list(dict.fromkeys(" ".join(w.lower().split()) for w in words if w.strip()))
        if any(not 2 <= len(w) <= 40 for w in cleaned):
            raise LiveAdminError("Each blocked word needs 2 to 40 characters.")
        values["blocked_words"] = cleaned
    if not values:
        raise LiveAdminError("Nothing to change.")
    client.collection(SETTINGS).document("config").set({**values, "updated_at": firestore.SERVER_TIMESTAMP}, merge=True)
    _log(client, actor, "rules", "Hash Live rules", ", ".join(values))
    return settings(client)


def _word_pattern(words):
    if not words:
        return None
    # Whole words only, so blocking "ass" leaves "class" alone. Works for non-Latin text too.
    return re.compile(r"(?<!\w)(?:" + "|".join(re.escape(w) for w in words) + r")(?!\w)", re.IGNORECASE)


# ---------- ending a stream ----------

def _end(client, stream_id, public_reason):
    """End one live stream and free its host. False when it was not live any more."""
    stream_ref = client.collection(STREAMS).document(stream_id)

    @firestore.transactional
    def run(transaction):
        snapshot = stream_ref.get(transaction=transaction)
        data = snapshot.to_dict() or {}
        if not snapshot.exists:
            raise LiveAdminError("This stream was not found.", 404)
        if data.get("is_live") is not True:
            return False
        host_uid = str(data.get("host_uid") or "")
        host_ref = client.collection(HOSTS).document(host_uid) if _ID.match(host_uid) else None
        host = (host_ref.get(transaction=transaction).to_dict() or {}) if host_ref else {}
        transaction.set(stream_ref, {"is_live": False, "viewer_count": 0, "ended_by_hash": True,
                                     "auto_ended_at": firestore.SERVER_TIMESTAMP, "auto_end_reason": public_reason,
                                     "updated_at": firestore.SERVER_TIMESTAMP}, merge=True)
        if host_ref and str(host.get("active_stream_id") or "") == stream_id:
            transaction.set(host_ref, {"is_live": False, "active_stream_id": None,
                                       "updated_at": firestore.SERVER_TIMESTAMP}, merge=True)
        return True

    return run(client.transaction())


def end_stream(stream_id, reason, actor, client=None):
    client, reason = _client(client), _reason(reason)
    _check_id(stream_id)
    if not _end(client, stream_id, "ended_by_hash"):
        raise LiveAdminError("This stream has already ended.", 409)
    data = client.collection(STREAMS).document(stream_id).get()
    _log(client, actor, "end", (data.to_dict() or {}).get("title") or stream_id, reason)
    return get_stream(stream_id, client)


def set_hidden(stream_id, hidden, actor, client=None):
    """Take an ended stream out of the app's replays, or put it back.

    The app lists every ended stream that has a YouTube link, so hiding moves the link away.
    """
    client = _client(client)
    ref = client.collection(STREAMS).document(_check_id(stream_id))
    data = ref.get().to_dict()
    if data is None:
        raise LiveAdminError("This stream was not found.", 404)
    if data.get("is_live") is True:
        raise LiveAdminError("End the stream before removing it from replays.", 409)
    # updated_at orders the replay list, so it stays as it is.
    if hidden and not data.get("hidden_by_hash"):
        client.collection(REMOVED).document(f"stream_{stream_id}").set(
            {"youtube_url": data.get("youtube_url") or "", "at": firestore.SERVER_TIMESTAMP})
        ref.set({"youtube_url": "", "hidden_by_hash": True}, merge=True)
        _log(client, actor, "hide", data.get("title") or stream_id)
    elif not hidden and data.get("hidden_by_hash"):
        kept = client.collection(REMOVED).document(f"stream_{stream_id}").get().to_dict() or {}
        ref.set({"youtube_url": kept.get("youtube_url") or "", "hidden_by_hash": False}, merge=True)
        _log(client, actor, "restore", data.get("title") or stream_id)
    return get_stream(stream_id, client)


def cancel_scheduled(upcoming_id, reason, actor, client=None):
    client, reason = _client(client), _reason(reason)
    ref = client.collection(UPCOMING).document(_check_id(upcoming_id, "scheduled stream"))
    data = ref.get().to_dict()
    if data is None:
        raise LiveAdminError("This scheduled stream was not found.", 404)
    _remove_scheduled(client, ref, data)
    _log(client, actor, "cancel_scheduled", data.get("title") or upcoming_id, reason)


def _remove_scheduled(client, ref, data):
    batch = client.batch()
    batch.set(client.collection(REMOVED).document(f"upcoming_{ref.id}"), {**data, "removed_at": firestore.SERVER_TIMESTAMP})
    batch.delete(ref)
    batch.commit()


def delete_message(stream_id, message_id, actor, client=None):
    client = _client(client)
    ref = client.collection(STREAMS).document(_check_id(stream_id)).collection("messages").document(_check_id(message_id, "message"))
    data = ref.get().to_dict()
    if data is None:
        raise LiveAdminError("This message was not found.", 404)
    ref.delete()
    _log(client, actor, "delete_message", data.get("sender_name") or "Player", data.get("text") or "")


# ---------- blocking a streamer ----------

def block_host(host_uid, reason, actor, client=None):
    client, reason = _client(client), _reason(reason)
    _check_id(host_uid, "streamer")
    host = client.collection(HOSTS).document(host_uid).get().to_dict() or {}
    client.collection(BLOCKS).document(host_uid).set({
        "name": str(host.get("name") or "Host"), "reason": reason, "actor": str(actor)[:120],
        "at": firestore.SERVER_TIMESTAMP})
    ended = _stop_host(client, host_uid)
    _log(client, actor, "block", host.get("name") or host_uid, reason)
    return {"ended": ended}


def _stop_host(client, host_uid):
    live = [d.id for d in _where(client.collection(STREAMS), "host_uid", "==", host_uid).stream()
            if (d.to_dict() or {}).get("is_live") is True]
    ended = sum(1 for stream_id in live if _end(client, stream_id, "host_blocked"))
    for doc in _where(client.collection(UPCOMING), "host_uid", "==", host_uid).stream():
        data = doc.to_dict() or {}
        if isinstance(data.get("start_at"), datetime) and data["start_at"] > _now():
            _remove_scheduled(client, doc.reference, data)
    return ended


def unblock_host(host_uid, actor, client=None):
    client = _client(client)
    ref = client.collection(BLOCKS).document(_check_id(host_uid, "streamer"))
    data = ref.get().to_dict()
    if data is None:
        raise LiveAdminError("This streamer is not blocked.", 409)
    ref.delete()
    _log(client, actor, "unblock", data.get("name") or host_uid)


# ---------- what the console shows ----------

def _count(query):
    return int(query.count().get()[0][0].value)


def overview(client=None):
    client = _client(client)
    swept = sweep(client)
    blocks, now = _blocked(client), _now()
    streams = client.collection(STREAMS)
    live = sorted((_stream(d, blocks) for d in _where(streams, "is_live", "==", True).limit(200).stream()),
                  key=lambda s: -s["viewers"])
    recent = [_stream(d, blocks) for d in
              streams.order_by("updated_at", direction=firestore.Query.DESCENDING).limit(RECENT_LIMIT + len(live)).stream()]
    upcoming = []
    for doc in _where(client.collection(UPCOMING), "start_at", ">", now).order_by("start_at").limit(UPCOMING_LIMIT).stream():
        data = doc.to_dict() or {}
        upcoming.append({"id": doc.id, "title": str(data.get("title") or "Untitled stream"), "game": str(data.get("game") or ""),
                         "host_uid": str(data.get("host_uid") or ""), "host_name": str(data.get("host_name") or "Host"),
                         "start_at": _iso(data.get("start_at")), "reminders": len(data.get("joined_user_ids") or []),
                         "from_cafe": data.get("streaming_from_cafe") is True})
    hosts = []
    for doc in client.collection(HOSTS).order_by("updated_at", direction=firestore.Query.DESCENDING).limit(HOST_LIMIT).stream():
        data = doc.to_dict() or {}
        hosts.append({"uid": doc.id, "name": str(data.get("name") or "Host"), "photo_url": str(data.get("photo_url") or ""),
                      "followers": _number(data.get("followers_count")), "is_live": data.get("is_live") is True,
                      "blocked": doc.id in blocks, "last_active_at": _iso(data.get("updated_at"))})
    log = [{**(d.to_dict() or {}), "id": d.id, "at": _iso((d.to_dict() or {}).get("at"))} for d in
           client.collection(LOG).order_by("at", direction=firestore.Query.DESCENDING).limit(LOG_LIMIT).stream()]
    return {
        "stats": {"live_now": len(live), "watching_now": sum(s["viewers"] for s in live), "scheduled": len(upcoming),
                  "streams_7d": _count(_where(streams, "created_at", ">=", now - timedelta(days=7))),
                  "streams_total": _count(streams), "streamers": _count(client.collection(HOSTS)), "blocked": len(blocks)},
        "live": live, "recent": [s for s in recent if not s["is_live"]][:RECENT_LIMIT], "upcoming": upcoming, "hosts": hosts,
        "blocks": sorted(({"uid": uid, "name": b.get("name") or "Host", "reason": b.get("reason") or "",
                           "actor": b.get("actor") or "", "at": _iso(b.get("at"))} for uid, b in blocks.items()),
                         key=lambda b: b["at"] or "", reverse=True),
        "settings": settings(client), "log": log, "swept": swept,
    }


def stats(client=None):
    """The few numbers the console's home page needs, without a sweep."""
    client = _client(client)
    streams = client.collection(STREAMS)
    live = [d.to_dict() or {} for d in _where(streams, "is_live", "==", True).limit(200).stream()]
    return {"live_now": len(live), "watching_now": sum(_number(d.get("viewer_count")) for d in live),
            "scheduled": _count(_where(client.collection(UPCOMING), "start_at", ">", _now())),
            "streams_7d": _count(_where(streams, "created_at", ">=", _now() - timedelta(days=7)))}


def get_stream(stream_id, client=None):
    client = _client(client)
    ref = client.collection(STREAMS).document(_check_id(stream_id))
    doc = ref.get()
    if not doc.exists:
        raise LiveAdminError("This stream was not found.", 404)
    stream = _stream(doc)
    stream["host_blocked"] = bool(stream["host_uid"]) and client.collection(BLOCKS).document(stream["host_uid"]).get().exists
    messages = []
    for message in ref.collection("messages").order_by("created_at", direction=firestore.Query.DESCENDING).limit(MESSAGE_LIMIT).stream():
        data = message.to_dict() or {}
        messages.append({"id": message.id, "sender_uid": str(data.get("sender_uid") or ""),
                         "sender_name": str(data.get("sender_name") or "Player"), "text": str(data.get("text") or ""),
                         "at": _iso(data.get("created_at"))})
    return {**stream, "messages": messages}


# ---------- enforcing the rules ----------

def sweep(client=None):
    """End streams that break the rules and delete chat messages with a blocked word."""
    client = _client(client)
    rules, blocks, now = settings(client), _blocked(client), _now()
    pattern = _word_pattern(rules["blocked_words"])
    result = {"ended": 0, "messages_deleted": 0}
    for doc in list(_where(client.collection(STREAMS), "is_live", "==", True).limit(200).stream()):
        data = doc.to_dict() or {}
        started = _started(data)
        why = None
        if not rules["go_live_enabled"]:
            why = ("go_live_off", "Go Live is turned off")
        elif str(data.get("host_uid") or "") in blocks:
            why = ("host_blocked", "Streamer is blocked")
        elif started and now - started >= timedelta(hours=rules["max_hours"]):
            why = ("max_duration", f"Longer than {rules['max_hours']} hours")
        elif pattern and pattern.search(str(data.get("title") or "")):
            why = ("title_not_allowed", "Blocked word in the title")
        if why:
            if _end(client, doc.id, why[0]):
                result["ended"] += 1
                _log(client, "Hash Live rules", "end", data.get("title") or doc.id, why[1])
            continue
        if pattern:
            chat = doc.reference.collection("messages").order_by("created_at", direction=firestore.Query.DESCENDING)
            for message in chat.limit(MESSAGE_LIMIT).stream():
                if pattern.search(str((message.to_dict() or {}).get("text") or "")):
                    message.reference.delete()
                    result["messages_deleted"] += 1
    return result
