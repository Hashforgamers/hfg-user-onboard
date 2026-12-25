"""Cafe tournaments from the player's side, on the real app. Set COMMUNITY_FLOW_TEST_DATABASE_URL to a
disposable PostgreSQL instance."""
import hashlib
import hmac
import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import create_engine, text

URL = os.getenv("COMMUNITY_FLOW_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="needs COMMUNITY_FLOW_TEST_DATABASE_URL")
SECRET = "k" * 48


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pems = {"PRIVATE": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
            "PUBLIC": key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)}
    patch = pytest.MonkeyPatch()
    folder = tmp_path_factory.mktemp("keys")
    for kind, pem in pems.items():
        (folder / kind).write_bytes(pem)
        patch.setenv(f"ENCRYPT_{kind}_KEY_PATH", str(folder / kind))
    import app as app_package
    from app import create_app
    patch.setattr(app_package, "init_firebase", lambda: None)
    from app.config import Config
    from db.extensions import db
    schema = "cafe_events_" + uuid.uuid4().hex
    base = URL.replace("postgresql://", "postgresql+psycopg2://")
    admin = create_engine(base)
    with admin.begin() as c:
        c.execute(text(f"CREATE SCHEMA {schema}"))
    patch.setattr(Config, "SQLALCHEMY_DATABASE_URI", base + ("&" if "?" in base else "?") + f"options=-csearch_path%3D{schema}")
    patch.setattr(Config, "JWT_SECRET_KEY", SECRET)
    patch.setattr(Config, "ENCRYPT_PRIVATE_KEY", pems["PRIVATE"].decode())
    patch.setattr(Config, "ENCRYPT_PUBLIC_KEY", pems["PUBLIC"].decode())
    app = create_app()
    from models.vendor import Vendor  # noqa: F401
    with app.app_context():
        engine = db.engine
        wanted = [t for n, t in db.metadata.tables.items() if n.startswith("community_") or n in {
            "users", "contact_info", "vendors", "events", "teams", "team_members", "team_invites", "registrations", "notifications", "fcm_tokens",
            "tournament_matches", "match_result_submissions", "match_disputes", "map_veto_actions", "winners", "provisional_results"}]
        db.metadata.create_all(engine, tables=wanted)
        with engine.begin() as c:
            for stmt in ("CREATE TABLE IF NOT EXISTS winners(id uuid DEFAULT gen_random_uuid(), event_id uuid, team_id uuid, rank int)",
                         "CREATE TABLE IF NOT EXISTS provisional_results(id uuid DEFAULT gen_random_uuid(), event_id uuid, team_id uuid,"
                         " proposed_rank int, submitted_by_vendor bigint NOT NULL, submitted_at timestamptz DEFAULT now())",
                         "INSERT INTO vendors(id,cafe_name,display_name,owner_name) VALUES (1,'Registered Pvt Ltd','One Cafe','o'),(41,'Demo',NULL,'o')"):
                c.execute(text(stmt))
        with engine.connect() as c:
            for name in ("20261227_esports_organizers", "20261228_host_platform"):  # copies of hfg-dashboard/sql
                c.exec_driver_sql((Path(__file__).parent / f"fixtures/{name}.sql").read_text().replace("%", "%%"))
            c.commit()
        from models.user import User
        for n in range(1, 40):
            db.session.add(User(id=n, fid=f"f{n}", name=f"Player {n}", game_username=f"gamer{n}"))
        db.session.commit()
    yield app
    patch.undo()
    with app.app_context():
        db.session.remove()
        db.engine.dispose()
    with admin.begin() as c:
        c.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    admin.dispose()


@pytest.fixture(autouse=True)
def fresh(request):
    if URL:
        request.getfixturevalue("world")
        from controllers import event_participation_controller, event_public_controller
        event_public_controller._EVENT_PUBLIC_CACHE.clear()
        event_participation_controller._EVENT_PARTICIPATION_CACHE.clear()


def sql(app, statement, **params):
    from db.extensions import db
    with app.app_context():
        with db.engine.begin() as c:
            result = c.execute(text(statement), params)
            return result.fetchall() if result.returns_rows else None


def event(app, start=3, end=8, **extra):
    now = datetime.now(timezone.utc)
    row = {"id": str(uuid.uuid4()), "vendor_id": 1, "title": "Friday Cup", "start_at": now + timedelta(hours=start),
           "end_at": now + timedelta(hours=end), "status": "published", "team_size": 1, "min_team_size": 1, "max_team_size": 1,
           "capacity_team": 8, "registration_fee": 0, "currency": "INR", "game": "valorant", "format": "single_elimination",
           "prize_pool": 0, "veto_mode": "none", "allow_solo": False, "allow_individual": False, "visibility": True,
           "payment_mode": "at_cafe", **extra}
    sql(app, f"INSERT INTO events({','.join(row)}) VALUES ({','.join(':' + k for k in row)})", **row)
    return row["id"]


class Player:
    def __init__(self, app, uid, signed_in=True):
        self.app, self.id, self.client = app, uid, app.test_client()
        self.headers = {}
        if signed_in:
            from services.security import encode_user
            with app.app_context():
                sub = encode_user(str(uid), app.config["ENCRYPT_PUBLIC_KEY"])
            now = int(time.time())
            self.headers["Authorization"] = "Bearer " + jwt.encode({"uuid": sub, "iat": now, "exp": now + 600}, SECRET, algorithm="HS256")

    def __call__(self, method, path, body=None, status=200):
        r = self.client.open("/api" + path, method=method, json=body, headers=self.headers)
        assert r.status_code == status, (method, path, r.status_code, r.get_data(as_text=True))
        return r.get_json()

    def enter(self, ev, name, status=201, **extra):
        return self("POST", f"/events/{ev}/entry", {"team_name": name, "contact_phone": "9876543210", **extra}, status)


def bracket(app, ev, a, b):
    mid = str(uuid.uuid4())
    sql(app, "INSERT INTO tournament_matches(id,event_id,round_number,match_number,status,team_a_id,team_b_id,admin_notes,veto_mode)"
             " VALUES (:i,:e,1,1,'ready',:a,:b,'private note','none')", i=mid, e=ev, a=a, b=b)
    return mid


def test_enter_in_one_step(world):
    ev = event(world, capacity_team=2)
    one = Player(world, 1)
    assert one("GET", f"/events/{ev}/entry") == {"entered": False, "entry": None}
    assert one.enter(ev, "Ace", 400, contact_phone="12")["field"] == "contact_phone"
    entry = one.enter(ev, " Ace  One ")["entry"]
    assert (entry["team_name"], entry["status"], entry["role"], entry["payment_due"]) == ("Ace One", "confirmed", "captain", 0)
    assert one.enter(ev, "Other", 200)["entry"]["registration_id"] == entry["registration_id"]
    assert Player(world, 2).enter(ev, "ACE ONE", 409)["field"] == "team_name"
    Player(world, 2).enter(ev, "Two")
    assert Player(world, 3).enter(ev, "Three", 409)["error"] == "team capacity reached"
    got = Player(world, 9, False)("GET", f"/events/{ev}")
    assert got["entries_count"] == 2 and got["spots_left"] == 0 and got["registration_open"] is False
    assert [t["name"] for t in got["teams"]] == ["Ace One", "Two"] and "9876543210" not in json.dumps(got)
    mine = one("GET", "/me/tournaments")
    assert mine[0]["id"] == ev and mine[0]["hosted_by"] == "One Cafe"
    one("DELETE", f"/events/{ev}/entry")
    Player(world, 3).enter(ev, "Three")


def test_everything_needs_the_players_own_token(world):
    ev = event(world, team_size=3, max_team_size=3)
    guest = Player(world, 1, False)
    for method, path in (("GET", "/entry"), ("POST", "/entry"), ("DELETE", "/entry"), ("POST", "/entry/check-in"), ("POST", "/entry/join")):
        guest(method, f"/events/{ev}{path}", {}, 401)
    guest("POST", f"/events/{ev}/teams", {"user_id": 1, "name": "x"}, 401)
    team = Player(world, 1).enter(ev, "Mine")["entry"]["team_id"]
    thief = Player(world, 2)
    for method, path, body in (("POST", f"/teams/{team}/join", {"user_id": 3}), ("DELETE", f"/teams/{team}/leave", {"user_id": 1}),
                               ("DELETE", f"/teams/{team}/members/3/force-remove", {"user_id": 1}), ("POST", "/register", {"user_id": 1, "team_id": team}),
                               ("POST", f"/teams/{team}/invite", {"inviter_user_id": 1, "invited_user_id": 2}),
                               ("POST", f"/teams/{team}/check-in", {"user_id": 1})):
        assert thief(method, f"/events/{ev}{path}", body, 403)["error"] == "user_mismatch"
    thief("PATCH", f"/events/{ev}/teams/{team}", {"name": "Stolen"}, 403)


def test_old_client_switch(world, monkeypatch):
    monkeypatch.setenv("EVENTS_REQUIRE_AUTH", "false")
    ev = event(world)
    Player(world, 1, False)("POST", f"/events/{ev}/teams", {"user_id": 5, "name": "Old app"}, 201)


def test_app_flow_create_then_register(world):
    ev = event(world, capacity_team=2, team_size=2, max_team_size=2)
    a, b = Player(world, 1), Player(world, 2)
    team = a("POST", f"/events/{ev}/teams", {"user_id": 1, "name": "Alpha", "is_individual": False}, 201)
    assert a("POST", f"/events/{ev}/teams", {"user_id": 1, "name": "Alpha"})["team_id"] == team["team_id"]  # retry
    assert a("POST", f"/events/{ev}/teams", {"user_id": 1, "name": "Beta"}, 409)["error"] == "already_in_team"
    reg = a("POST", f"/events/{ev}/register", {"user_id": 1, "team_id": team["team_id"]}, 201)
    assert reg["payment_required"] is False and reg["status"] == "confirmed"
    again = a("POST", f"/events/{ev}/register", {"user_id": 1, "team_id": team["team_id"]})
    assert again["registration_id"] == reg["registration_id"] and again["already_registered"]
    b("POST", f"/events/{ev}/teams/{team['team_id']}/join", {"user_id": 2}, 201)
    assert len(a("GET", f"/events/{ev}/teams/{team['team_id']}/members")["members"]) == 2
    c = Player(world, 3)
    assert "max team size" in c("POST", f"/events/{ev}/teams/{team['team_id']}/join", {"user_id": 3}, 400)["error"]
    # the last place really is available
    other = c("POST", f"/events/{ev}/teams", {"user_id": 3, "name": "Gamma"}, 201)
    c("POST", f"/events/{ev}/register", {"user_id": 3, "team_id": other["team_id"]}, 201)
    d = Player(world, 4)
    assert d("POST", f"/events/{ev}/teams", {"user_id": 4, "name": "Late"}, 409)["error"] == "team capacity reached"
    assert a("PATCH", f"/events/{ev}/teams/{team['team_id']}", {"name": "Alpha 2"})["name"] == "Alpha 2"
    joined = a("GET", "/users/1/tournaments/joined")
    assert any(t["id"] == ev and t["hosted_by"] == "One Cafe" for t in joined["upcoming"])


def test_invites(world):
    ev = event(world, team_size=2, max_team_size=2)
    team = Player(world, 1).enter(ev, "Duo")["entry"]["team_id"]
    inv = Player(world, 1)("POST", f"/events/{ev}/teams/{team}/invite", {"inviter_user_id": 1, "invited_user_id": 2}, 201)["invite"]
    Player(world, 2)("POST", f"/events/{ev}/teams/{team}/invites/{inv['id']}/respond", {"user_id": 2, "action": "accept"})
    assert len(Player(world, 2)("GET", f"/events/{ev}/entry")["entry"]["players"]) == 2


def test_same_team_name_in_two_tournaments(world):
    Player(world, 1).enter(event(world), "Repeat")
    Player(world, 1).enter(event(world), "Repeat")


def test_team_link_and_leaving(world):
    ev = event(world, team_size=3, max_team_size=3)
    cap, mate = Player(world, 1), Player(world, 2)
    entry = cap.enter(ev, "Trio", players=["player 2", "Ravi"])["entry"]
    assert entry["guest_players"] == ["player 2", "Ravi"] and entry["open_seats"] == 2
    joined = mate("POST", f"/events/{ev}/entry/join", {"team_id": entry["team_id"]}, 201)["entry"]
    assert joined["guest_players"] == ["Ravi"] and joined["role"] == "member"
    mate("POST", f"/events/{ev}/entry/join", {"team_id": entry["team_id"]}, 409)
    for bad in (None, "nope", str(uuid.uuid4())):
        Player(world, 3)("POST", f"/events/{ev}/entry/join", {"team_id": bad}, 404)
    assert cap("DELETE", f"/events/{ev}/entry")["withdrawn"] is False
    assert mate("GET", f"/events/{ev}/entry")["entry"]["role"] == "captain"
    assert mate("DELETE", f"/events/{ev}/entry")["withdrawn"] is True
    assert sql(world, "SELECT count(*) FROM registrations WHERE event_id=:e", e=ev)[0][0] == 0


@pytest.mark.parametrize("extra", [{"start": -1}, {"registration_deadline": datetime(2020, 1, 1, tzinfo=timezone.utc)}, {"status": "draft"},
                                   {"status": "canceled"}, {"status": "completed"}, {"visibility": False}])
def test_closed_tournaments_take_no_entries(world, extra):
    ev = event(world, **extra)
    Player(world, 1).enter(ev, "Late", 404 if extra.get("status") == "draft" or "visibility" in extra else 409)
    if extra.get("status") == "draft" or "visibility" in extra:
        for path in ("", "/matches"):
            Player(world, 1)("GET", f"/events/{ev}{path}", status=404)


def test_check_in_window(world):
    ev = event(world)
    p = Player(world, 1)
    p.enter(ev, "Ace")
    assert p("POST", f"/events/{ev}/entry/check-in", {}, 409)["error"] == "check_in_not_open"
    sql(world, "UPDATE events SET check_in_starts_at=now()-interval '1 minute' WHERE id=:e", e=ev)
    assert p("GET", f"/events/{ev}/entry")["entry"]["can_check_in"]
    assert p("POST", f"/events/{ev}/entry/check-in", {})["entry"]["checked_in_at"]
    sql(world, "UPDATE events SET check_in_ends_at=now() WHERE id=:e", e=ev)
    q = Player(world, 2)
    q.enter(ev, "Two")
    assert q("POST", f"/events/{ev}/entry/check-in", {}, 409)["error"] == "check_in_closed"


def test_removed_by_the_cafe(world):
    ev = event(world)
    p = Player(world, 1)
    p.enter(ev, "Ace")
    sql(world, "UPDATE registrations SET status='canceled' WHERE event_id=:e", e=ev)
    assert p.enter(ev, "Again", 409)["error"] == "entry_canceled"
    assert p("DELETE", f"/events/{ev}/entry", status=409)["error"] == "entry_canceled"
    assert p("GET", f"/events/{ev}/entry")["entry"]["status"] == "canceled"


def test_last_place_race(world):
    ev = event(world, capacity_team=1)
    players = [Player(world, n) for n in range(10, 18)]
    with ThreadPoolExecutor(8) as pool:
        codes = sorted(pool.map(lambda p: p.client.post(f"/api/events/{ev}/entry", headers=p.headers, json={
            "team_name": f"r{p.id}", "contact_phone": "9876543210"}).status_code, players))
    assert codes == [201] + [409] * 7


def test_double_tap_makes_one_entry(world):
    ev = event(world)
    taps = [Player(world, 20) for _ in range(5)]
    with ThreadPoolExecutor(5) as pool:
        codes = sorted(pool.map(lambda p: p.client.post(f"/api/events/{ev}/entry", headers=p.headers, json={
            "team_name": "Tap", "contact_phone": "9876543210"}).status_code, taps))
    assert codes == [200] * 4 + [201]


def test_public_list(world):
    sql(world, "DELETE FROM events")
    done = event(world, start=-60, end=-55, status="completed")
    old = event(world, start=-24 * 200, end=-24 * 199, status="completed")
    late = event(world, start=-6, end=-1, status="ongoing")
    soon, hidden, demo = event(world, team_size=5, max_team_size=5), event(world, status="draft"), event(world, vendor_id=41)
    canceled = event(world, status="canceled", cancel_reason="Power cut")
    guest = Player(world, 0, False)
    rows = guest("GET", "/events/public")
    assert [r["id"] for r in rows] == [late, soon, done] and [r["flag"] for r in rows] == ["live", "upcoming", "completed"]
    assert {old, hidden, demo, canceled}.isdisjoint(r["id"] for r in rows)
    row = rows[1]
    assert (row["hosted_by"], row["team_mode"], row["max_players"], row["players_count"], row["source"]) == ("One Cafe", "Team", 40, 0, "cafe")
    assert "status" not in row  # the app reads status before flag
    assert [r["id"] for r in guest("GET", "/events/public?flag=completed&source=cafe&vendor_id=1")] == [done]
    got = guest("GET", f"/events/{canceled}")
    assert got["canceled"] and got["flag"] == "completed" and got["cancel_reason"] == "Power cut"


def test_matches_are_public_without_staff_notes_and_decided_ones_are_closed(world):
    ev = event(world, start=-1)
    sql(world, "UPDATE events SET start_at=now()+interval '1 hour' WHERE id=:e", e=ev)
    a, b = (Player(world, n).enter(ev, f"T{n}")["entry"]["team_id"] for n in (1, 2))
    match = bracket(world, ev, a, b)
    got = Player(world, 0, False)("GET", f"/events/{ev}/matches")
    assert got[0]["team_a_name"] == "T1" and got[0]["admin_notes"] is None
    assert Player(world, 3).enter(ev, "Late", 409)["error"] == "registration_closed"
    assert Player(world, 1)("DELETE", f"/events/{ev}/entry", status=409)["error"] == "bracket_made"
    path = f"/events/{ev}/matches/{match}/result-submissions"
    Player(world, 1)("POST", path, {"user_id": 1, "team_id": a, "winner_team_id": a}, 201)
    assert Player(world, 2)("POST", path, {"user_id": 2, "team_id": b, "winner_team_id": a}, 201)["status"] == "completed"
    assert Player(world, 2)("POST", path, {"user_id": 2, "team_id": b, "winner_team_id": b}, 409)["error"] == "match_closed"


def hook(app, monkeypatch, body, secret="whsec"):
    from services import payment_service
    monkeypatch.setattr(payment_service, "PROVIDER", "razorpay")
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "whsec")
    raw = json.dumps(body).encode()
    r = app.test_client().post("/api/payments/webhook", data=raw, headers={
        "X-Razorpay-Signature": hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest(), "Content-Type": "application/json"})
    return r.status_code


def test_fee_paid_at_the_cafe(world):
    ev = event(world, registration_fee=200)
    p = Player(world, 1)
    entry = p.enter(ev, "Ace")["entry"]
    assert (entry["status"], entry["payment_due"], entry["payment_mode"]) == ("pending", 200, "at_cafe")
    assert p("POST", "/payments/intent", {"registration_id": entry["registration_id"]}, 409)["error"] == "pay_at_cafe"
    reg = p("POST", f"/events/{ev}/register", {"user_id": 1, "team_id": entry["team_id"]})
    assert reg["payment_required"] is False and reg["pay_at_cafe"] and reg["amount_due"] == 200


def test_webhook_only_moves_forward(world, monkeypatch):
    ev = event(world, registration_fee=200, payment_mode="online")
    rid = Player(world, 1).enter(ev, "Ace")["entry"]["registration_id"]

    def send(kind, amount=20000, pid="pay_1", secret="whsec"):
        return hook(world, monkeypatch, {"event": kind, "payload": {"payment": {"entity": {
            "id": pid, "order_id": "order_1", "amount": amount, "currency": "INR", "notes": {"registration_id": rid}}}}}, secret)

    def state():
        return tuple(sql(world, "SELECT payment_status, status FROM registrations WHERE id=:r", r=rid)[0])
    assert send("payment.captured", secret="wrong") == 400 and state() == ("pending", "pending")
    send("payment.authorized")
    assert state() == ("pending", "pending")
    send("payment.captured", amount=100)
    assert state() == ("pending", "pending")
    send("payment.failed")
    assert state() == ("failed", "pending")
    send("payment.captured")
    assert state() == ("paid", "confirmed")
    for late in ("payment.failed", "refund.created", "payment.authorized", "payment.captured"):
        send(late)
        assert state() == ("paid", "confirmed")


def test_verify_accepts_the_team_id_the_app_sends_and_one_payment_counts_once(world, monkeypatch):
    from controllers import event_participation_controller as controller
    seen = []

    def provider(body, amount, currency, **kw):
        seen.append((float(amount), kw["expected_user_id"]))
        if body["razorpay_payment_id"] == "bad":
            raise ValueError("signature")
        return {"payment_id": body["razorpay_payment_id"], "amount": amount, "currency": currency}
    monkeypatch.setattr(controller, "verify_tournament_payment", provider)
    ev = event(world, registration_fee=200, payment_mode="online")
    one, two = (Player(world, n).enter(ev, f"T{n}")["entry"] for n in (1, 2))
    p = Player(world, 1)
    p("POST", "/payments/verify", {"registration_id": one["team_id"], "razorpay_payment_id": "bad"}, 400)
    got = p("POST", "/payments/verify", {"registration_id": one["team_id"], "team_id": one["team_id"], "razorpay_payment_id": "pay_9"})
    assert got["payment_status"] == "paid" and got["status"] == "confirmed" and seen[-1] == (200.0, 1)
    assert p("POST", "/payments/verify", {"registration_id": one["team_id"], "razorpay_payment_id": "pay_9"})["ok"]
    assert "another entry" in p("POST", "/payments/verify", {"registration_id": two["registration_id"], "razorpay_payment_id": "pay_9"}, 400)["message"]


def test_mock_provider_cannot_confirm_without_opt_in(world, monkeypatch):
    from services import payment_service
    monkeypatch.setattr(payment_service, "PROVIDER", "mock")
    monkeypatch.delenv("PAYMENT_ALLOW_MOCK", raising=False)
    entry = Player(world, 1).enter(event(world, registration_fee=200, payment_mode="online"), "Ace")["entry"]
    Player(world, 1)("POST", "/payments/verify", {"registration_id": entry["registration_id"]}, 400)
