"""Tournaments of esports organizers from the player's side. Set COMMUNITY_FLOW_TEST_DATABASE_URL like the cafe tests."""
import uuid

import pytest

from test_cafe_tournaments_pg import URL, Player, bracket, event, fresh, sql, world  # noqa: F401 (fixtures)

pytestmark = pytest.mark.skipif(not URL, reason="needs COMMUNITY_FLOW_TEST_DATABASE_URL")


def organizer(app, status="verified", name="Night Owls"):
    slug = "owls-" + uuid.uuid4().hex[:8]
    oid = sql(app, "INSERT INTO organizers(name,slug,status,contact_name,phone,verified_at,games)"
                   " VALUES (:n,:s,:t,'Asha','9000000001',now(),'[\"bgmi\"]') RETURNING id", n=name, s=slug, t=status)[0][0]
    return oid, slug


def cup(app, oid, **extra):
    return event(app, vendor_id=None, organizer_id=oid, venue_type="online", payment_mode="organizer",
                 prize_source="organizer", team_size=4, max_team_size=4, **extra)


def draw(app, ev, entries, released=True):
    stage, lobby = str(uuid.uuid4()), str(uuid.uuid4())
    sql(app, "INSERT INTO tournament_stages(id,event_id,position,name,group_count) VALUES (:s,:e,1,'Quals',1)", s=stage, e=ev)
    for slot, e in enumerate(entries, start=1):
        sql(app, "INSERT INTO tournament_stage_entries VALUES (:s,:r,1,:n)", s=stage, r=e["registration_id"], n=slot)
    sql(app, "INSERT INTO tournament_lobbies(id,event_id,stage_id,group_number,match_number,map_name,room_id,room_password,"
             f"room_released_at) VALUES (:l,:e,:s,1,1,'Erangel','R-77','secret',{'now()' if released else 'NULL'})",
        l=lobby, e=ev, s=stage)
    return lobby


def test_only_clients_that_ask_see_organizer_tournaments(world):
    oid, slug = organizer(world)
    ev, cafe = cup(world, oid), event(world)
    anyone = Player(world, 1, signed_in=False)
    ids = lambda query: {e["id"] for e in anyone("GET", "/events/public?limit=100" + query)}
    assert ev not in ids("") and ev not in ids("&source=cafe") and cafe in ids("&source=cafe")
    assert {ev, cafe} <= ids("&source=cafe,organizer")
    assert ids(f"&source=organizer&organizer={slug}") == {ev}
    row = next(e for e in anyone("GET", "/events/public?source=organizer&limit=100") if e["id"] == ev)
    assert row["source"] == "organizer" and row["hosted_by"] == "Night Owls" and row["registration_open"]
    player = Player(world, 2)
    player.enter(ev, "Two")
    assert player("GET", "/me/tournaments") == []
    mine = player("GET", "/me/tournaments?include=organizer")
    assert mine[0]["hosted_by"] == "Night Owls" and mine[0]["source"] == "organizer"
    assert ev not in str(player("GET", "/users/2/tournaments/joined"))


def test_unverified_organizers_are_hidden_and_closed(world):
    oid, slug = organizer(world, "suspended")
    ev = cup(world, oid)
    anyone = Player(world, 1, signed_in=False)
    assert ev not in {e["id"] for e in anyone("GET", "/events/public?source=organizer&limit=100")}
    detail = anyone("GET", f"/events/{ev}")
    assert detail["registration_open"] is False and detail["organizer"]["verified"] is False
    Player(world, 3).enter(ev, "Three", 409)
    anyone("GET", f"/organizers/{slug}", status=404)


def test_detail_page_shows_the_host_and_never_private_data(world):
    oid, slug = organizer(world)
    ev = cup(world, oid, discord_url="https://discord.gg/x", qr_code_url="https://pay.example/qr.png")
    sql(world, "INSERT INTO tournament_announcements(event_id,body) VALUES (:e,'Rooms at six')", e=ev)
    a, b = Player(world, 4).enter(ev, "Four")["entry"], Player(world, 5).enter(ev, "Five")["entry"]
    draw(world, ev, [a, b])
    r = Player(world, 1, signed_in=False)
    raw = str(r("GET", f"/events/{ev}"))
    detail = r("GET", f"/events/{ev}")
    assert detail["source"] == "organizer" and detail["organizer"]["slug"] == slug and detail["organizer"]["verified"]
    assert detail["announcements"][0]["body"] == "Rooms at six" and detail["registration_open"] is False
    assert detail["stages"][0]["groups"][0]["matches"][0]["map_name"] == "Erangel"
    for secret in ("R-77", "secret", "9876543210", "9000000001", "qr.png"):
        assert secret not in raw
    assert r("GET", f"/events/{ev}/results/provisional", status=200)
    Player(world, 6).enter(ev, "Late", 409)


def test_room_is_only_for_confirmed_teams_of_the_group_and_only_once_open(world):
    oid, _ = organizer(world)
    ev = cup(world, oid)
    one, two, other = Player(world, 7), Player(world, 8), Player(world, 9)
    a, b = one.enter(ev, "A")["entry"], two.enter(ev, "B")["entry"]
    other.enter(ev, "C")
    lobby = draw(world, ev, [a, b], released=False)
    room = lambda p: p("GET", f"/events/{ev}/entry")["entry"]["rooms"]
    assert room(one)[0]["room_id"] is None and room(other) == []
    sql(world, "UPDATE tournament_lobbies SET room_released_at=now() WHERE id=:l", l=lobby)
    assert room(one)[0]["room_id"] == "R-77" and room(one)[0]["room_password"] == "secret" and room(two)[0]["slot"] == 2
    sql(world, "INSERT INTO tournament_lobby_results VALUES (:l,:a,1,3,0,10,13),(:l,:b,2,4,1,6,9)", l=lobby,
        a=a["registration_id"], b=b["registration_id"])
    sql(world, "UPDATE tournament_lobbies SET results_at=now() WHERE id=:l", l=lobby)
    assert room(one)[0]["room_id"] is None and room(one)[0]["points"] == 13
    table = Player(world, 1, signed_in=False)("GET", f"/events/{ev}")["stages"][0]["groups"][0]["standings"]
    assert [(t["team_name"], t["rank"], t["points"], t["wins"]) for t in table] == [("A", 1, 13, 1), ("B", 2, 9, 0)]


def test_approval_and_direct_payment(world):
    oid, _ = organizer(world)
    ev = cup(world, oid, entry_approval=True)
    player = Player(world, 10)
    entry = player.enter(ev, "Waiting")["entry"]
    assert entry["status"] == "pending" and entry["waiting_approval"] and entry["payment_due"] == 0
    sql(world, "UPDATE events SET check_in_starts_at=now() - interval '1 hour' WHERE id=:e", e=ev)
    assert player("POST", f"/events/{ev}/entry/check-in", status=409)["error"] == "not_confirmed"
    sql(world, "UPDATE registrations SET status='canceled' WHERE id=:r", r=entry["registration_id"])
    assert "cafe" not in player.enter(ev, "Again", 409)["message"]
    paid = cup(world, oid, registration_fee=50, qr_code_url="https://pay.example/qr.png")
    entry = player.enter(paid, "Payer")["entry"]
    assert entry["payment_due"] == 50 and entry["payment_qr_url"].endswith("qr.png") and not entry["waiting_approval"]
    assert player("POST", "/payments/intent", {"registration_id": entry["registration_id"]}, 409)["error"] == "pay_to_organizer"


def test_captains_report_and_settle_a_knockout_match(world):
    oid, _ = organizer(world)
    ev = cup(world, oid)
    one, two = Player(world, 11), Player(world, 12)
    a, b = one.enter(ev, "A")["entry"]["team_id"], two.enter(ev, "B")["entry"]["team_id"]
    mid = bracket(world, ev, a, b)
    sql(world, "UPDATE tournament_matches SET room_id='LOBBY9' WHERE id=:m", m=mid)
    match = one("GET", f"/events/{ev}/entry")["entry"]["match"]
    assert match["opponent"] == "B" and match["can_report"] and match["room_id"] is None
    assert "LOBBY9" not in str(one("GET", f"/events/{ev}/matches"))
    sql(world, "UPDATE tournament_matches SET room_released_at=now() WHERE id=:m", m=mid)
    assert two("GET", f"/events/{ev}/entry")["entry"]["match"]["room_id"] == "LOBBY9"
    path = f"/events/{ev}/matches/{mid}/result-submissions"
    for bad in ({"screenshot_url": "javascript:alert(1)"}, {"team_a_score": "x"}, {"team_a_score": -1}):
        one("POST", path, {"team_id": a, "winner_team_id": a, **bad}, 400)
    one("POST", path, {"team_id": a, "winner_team_id": a, "team_a_score": 2, "team_b_score": 0}, 201)
    two("POST", path, {"team_id": b, "winner_team_id": b}, 201)
    match = one("GET", f"/events/{ev}/entry")["entry"]["match"]
    assert match["status"] == "disputed" and match["my_report"]["won"] and match["opponent_reported"]
    two("POST", path, {"team_id": b, "winner_team_id": a}, 201)
    assert sql(world, "SELECT status FROM match_disputes WHERE match_id=:m", m=mid) == [("resolved",)]
    assert one("GET", f"/events/{ev}/entry")["entry"]["match"] is None


def test_prize_record_and_public_profile(world):
    oid, slug = organizer(world, name="Paid Up")
    ev = cup(world, oid, prize_breakdown='[{"rank":1,"amount":5000,"label":""},{"rank":2,"amount":0,"label":"Mouse"}]')
    one, two = Player(world, 13), Player(world, 14)
    a, b = one.enter(ev, "A")["entry"]["team_id"], two.enter(ev, "B")["entry"]["team_id"]
    sql(world, "INSERT INTO winners(id,event_id,team_id,rank) VALUES (gen_random_uuid(),:e,:a,1),(gen_random_uuid(),:e,:b,2)", e=ev, a=a, b=b)
    sql(world, "UPDATE events SET status='completed' WHERE id=:e", e=ev)
    prize = one("GET", f"/events/{ev}/entry")["entry"]["prize"]
    assert prize["amount"] == 5000 and not prize["can_confirm"]
    one("POST", f"/events/{ev}/entry/prize-received", status=409)
    sql(world, "UPDATE winners SET prize_paid_at=now() WHERE team_id=:a", a=a)
    assert one("POST", f"/events/{ev}/entry/prize-received")["entry"]["prize"]["confirmed_at"]
    two("POST", f"/events/{ev}/entry/prize-received", status=409)
    page = two("GET", f"/organizers/{slug}")
    assert page["record"] == {"finished": 1, "running": 0, "prizes_won": 2, "prizes_paid": 1, "prizes_confirmed": 1}
    assert "phone" not in page and "9000000001" not in str(page)
    assert slug in {o["slug"] for o in two("GET", "/organizers")}
    assert two("GET", f"/events/{ev}")["prizes_paid"] == [{**two("GET", f"/events/{ev}")["prizes_paid"][0], "rank": 1, "confirmed": True}]


def test_captain_gets_the_entry_link_and_each_player_a_pass(world, monkeypatch):
    from services import hash_mail
    sent = []
    monkeypatch.setattr(hash_mail, "send_template", lambda key, to, context, **k: sent.append((to, context)))
    oid, _ = organizer(world)
    ev = cup(world, oid)
    sql(world, "INSERT INTO contact_info(email,phone,parent_id,parent_type) VALUES ('cap@team.test','9876543210',30,'user')")
    captain, mate = Player(world, 30), Player(world, 31)
    entry = captain.enter(ev, "Passers")["entry"]
    token = sql(world, "SELECT entry_token FROM registrations WHERE id=:r", r=entry["registration_id"])[0][0]
    assert entry["entry_url"].endswith(f"/entry/{token}") and sent[0][0] == ["cap@team.test"]
    joined = mate("POST", f"/events/{ev}/entry/join", {"team_id": entry["team_id"]}, 201)["entry"]
    assert joined["entry_url"] is None and "/pass/" in joined["pass_url"] and joined["pass_url"] != entry["pass_url"]
    assert mate("GET", f"/events/{ev}/entry")["entry"]["pass_url"] == joined["pass_url"]
    assert len(sql(world, "SELECT 1 FROM tournament_passes WHERE registration_id=:r", r=entry["registration_id"])) == 2
    paid = cup(world, oid, registration_fee=50)
    entry = Player(world, 32).enter(paid, "Payers")["entry"]
    assert entry["pass_url"] is None and entry["entry_url"] and len(sent) == 1
