"""Hash Live moderation. The rule tests need the Firestore emulator (FIRESTORE_EMULATOR_HOST)."""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from flask import Flask

from controllers.live_admin_controller import live_admin_bp
from services import live_admin as live

needs_emulator = pytest.mark.skipif(not os.getenv("FIRESTORE_EMULATOR_HOST"), reason="needs the Firestore emulator")
NOW = datetime.now(timezone.utc)
KEY = {"X-Admin-Key": "k" * 20}


@pytest.fixture
def fs():
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import firestore
    return firestore.Client(project=f"t{uuid.uuid4().hex[:12]}", credentials=AnonymousCredentials())


@pytest.fixture
def http(monkeypatch):
    monkeypatch.setenv("SUPER_ADMIN_API_KEY", "k" * 20)
    monkeypatch.setenv("CRON_JOB_API_KEY", "c" * 20)
    app = Flask(__name__)
    app.register_blueprint(live_admin_bp, url_prefix="/api")
    return app.test_client()


def go_live(fs, stream="s1", host="h1", **extra):
    fs.document(f"live_streams/{stream}").set({
        "title": "Ranked grind", "game": "Valorant", "youtube_url": "https://www.youtube.com/watch?v=abc", "host_uid": host,
        "host_name": "Asha", "is_live": True, "viewer_count": 5, "created_at": NOW, "live_started_at": NOW, "updated_at": NOW, **extra})
    fs.document(f"live_hosts/{host}").set({"name": "Asha", "is_live": True, "active_stream_id": stream, "followers_count": 9, "updated_at": NOW})


def test_only_the_admin_key_gets_in(http):
    for headers in ({}, {"X-Admin-Key": "wrong"}, {"Authorization": "Bearer " + "k" * 20}):
        assert http.get("/api/admin/live", headers=headers).status_code == 401
        assert http.post("/api/admin/live/streams/x/end", headers=headers, json={}).status_code == 401
    assert http.post("/api/cron/live/sweep", headers=KEY).status_code == 401


def test_bad_input_is_refused_before_firestore_is_read(http, monkeypatch):
    monkeypatch.setattr(live, "_client", lambda client=None: None)
    r = http.post("/api/admin/live/streams/s1/end", headers=KEY, json={"reason": ""})
    assert r.status_code == 400 and "reason" in r.json["message"]
    assert http.post("/api/admin/live/streams/s1/visibility", headers=KEY, json={"hidden": "yes"}).status_code == 400
    for bad in ({}, {"max_hours": 0}, {"max_hours": 49}, {"max_hours": True}, {"go_live_enabled": "no"}, {"blocked_words": ["a"]}):
        with pytest.raises(live.LiveAdminError):
            live.save_settings(bad, "Bo")


def test_blocked_words_match_whole_words():
    pattern = live._word_pattern(["ass", "bad word"])
    assert pattern.search("what an ASS!") and pattern.search("a bad word here")
    assert not pattern.search("first class assist")
    assert live._word_pattern([]) is None


@needs_emulator
def test_ending_a_stream_frees_the_host_and_keeps_the_team_member_private(fs):
    go_live(fs)
    assert live.end_stream("s1", "Not gaming", "Bo", fs)["is_live"] is False
    host, stream = fs.document("live_hosts/h1").get().to_dict(), fs.document("live_streams/s1").get().to_dict()
    assert host["is_live"] is False and host["active_stream_id"] is None and host["followers_count"] == 9
    assert "Bo" not in str(stream) and "Not gaming" not in str(stream)
    with pytest.raises(live.LiveAdminError):
        live.end_stream("s1", "Again", "Bo", fs)
    assert live.overview(fs)["log"][0]["actor"] == "Bo"


@needs_emulator
def test_ending_an_old_stream_leaves_the_hosts_new_one_alone(fs):
    go_live(fs)
    fs.document("live_hosts/h1").update({"active_stream_id": "s2"})
    live.end_stream("s1", "Duplicate", "Bo", fs)
    assert fs.document("live_hosts/h1").get().to_dict()["active_stream_id"] == "s2"


@needs_emulator
def test_replay_can_be_hidden_and_put_back(fs):
    go_live(fs)
    with pytest.raises(live.LiveAdminError):
        live.set_hidden("s1", True, "Bo", fs)
    live.end_stream("s1", "Done", "Bo", fs)
    assert live.set_hidden("s1", True, "Bo", fs)["youtube_url"] == ""
    live.set_hidden("s1", True, "Bo", fs)  # pressing it twice must not lose the link
    assert live.set_hidden("s1", False, "Bo", fs)["youtube_url"].endswith("abc")


@needs_emulator
def test_blocking_ends_the_stream_cancels_scheduled_and_stops_the_next_one(fs):
    go_live(fs)
    go_live(fs, "other", "h2")
    fs.document("upcoming_streams/u1").set({"title": "Tomorrow", "host_uid": "h1", "start_at": NOW + timedelta(days=1)})
    assert live.block_host("h1", "Abusive", "Bo", fs) == {"ended": 1}
    assert not fs.document("upcoming_streams/u1").get().exists and fs.document("live_removed/upcoming_u1").get().exists
    go_live(fs, "s2")  # the app lets them start again
    seen = live.overview(fs)
    assert [s["id"] for s in seen["live"]] == ["other"] and seen["blocks"][0]["reason"] == "Abusive" and seen["swept"]["ended"] == 1
    live.unblock_host("h1", "Bo", fs)
    go_live(fs, "s3")
    assert len(live.overview(fs)["live"]) == 2


@needs_emulator
def test_rules_are_enforced(fs):
    go_live(fs, "long", "h1", live_started_at=NOW - timedelta(hours=5))
    go_live(fs, "ok", "h2")
    assert live.sweep(fs)["ended"] == 0
    live.save_settings({"max_hours": 4, "blocked_words": [" Spam ", "spam"]}, "Bo", fs)
    assert live.settings(fs)["blocked_words"] == ["spam"]
    chat = fs.collection("live_streams/ok/messages")
    chat.document("m1").set({"text": "buy SPAM now", "sender_name": "X", "created_at": NOW})
    chat.document("m2").set({"text": "gg", "sender_name": "Y", "created_at": NOW})
    assert live.sweep(fs) == {"ended": 1, "messages_deleted": 1}
    assert [m["id"] for m in live.get_stream("ok", fs)["messages"]] == ["m2"]
    live.delete_message("ok", "m2", "Bo", fs)
    live.save_settings({"go_live_enabled": False}, "Bo", fs)
    assert live.sweep(fs)["ended"] == 1 and live.stats(fs)["live_now"] == 0 and live.stats(fs)["streams_7d"] == 2


@needs_emulator
def test_cancel_scheduled(fs):
    fs.document("upcoming_streams/u1").set({"title": "Tomorrow", "host_uid": "h1", "start_at": NOW + timedelta(days=1), "joined_user_ids": ["a", "b"]})
    assert live.overview(fs)["upcoming"][0]["reminders"] == 2
    live.cancel_scheduled("u1", "Not allowed", "Bo", fs)
    assert live.overview(fs)["upcoming"] == []
    with pytest.raises(live.LiveAdminError):
        live.cancel_scheduled("u1", "Not allowed", "Bo", fs)
