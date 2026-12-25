"""What players and visitors see of tournaments hosted by a verified esports organizer.

Organizers run them in hash-dashboard (hfg-dashboard /api/organizer). Room IDs and passwords leave this service only
through ``my_play``, for the confirmed team that plays in that room, after the host opened it.
"""
import os

from sqlalchemy import text

from db.extensions import db
from services import hash_mail


def rows(sql, **params):
    return db.session.execute(text(sql), params).mappings().all()


def iso(value):
    return value.isoformat() if value else None


def group_name(number):
    name = ""
    while number:
        number, rest = divmod(number - 1, 26)
        name = chr(65 + rest) + name
    return "Group " + name


def is_verified(organizer_id):
    return bool(db.session.execute(text("SELECT status = 'verified' FROM organizers WHERE id = :i"),
                                   {"i": organizer_id}).scalar())


def has_stages(event_id):
    return bool(db.session.execute(text("SELECT EXISTS(SELECT 1 FROM tournament_stages WHERE event_id = :e)"),
                                   {"e": str(event_id)}).scalar())


def names(organizer_ids):
    ids = [int(i) for i in organizer_ids if i is not None]
    return {r["id"]: r["name"] for r in rows("SELECT id, name FROM organizers WHERE id = ANY(:ids)", ids=ids)} if ids else {}


def _key(r):
    """Same order as hfg-dashboard tournament_stages: points, wins, placement points, kills, last placement."""
    return (not r["played"], -r["points"], -r["wins"], -r["placement_points"], -r["kills"], r["last_placement"] or 999)


def stages(event_id):
    """Groups with their table and match times. No room details."""
    event_id = str(event_id)
    found = rows("SELECT id, name, group_count FROM tournament_stages WHERE event_id = :e ORDER BY position", e=event_id)
    if not found:
        return []
    tables, lobbies = {}, {}
    for r in rows("""
        SELECT se.stage_id, se.group_number, se.slot_number, t.id AS team_id, t.team_name,
               COUNT(lr.lobby_id)::int AS played, COUNT(*) FILTER (WHERE lr.placement = 1)::int AS wins,
               COALESCE(SUM(lr.placement_points), 0)::float AS placement_points, COALESCE(SUM(lr.kills), 0)::int AS kills,
               COALESCE(SUM(lr.penalty), 0)::float AS penalty, COALESCE(SUM(lr.points), 0)::float AS points,
               (array_agg(lr.placement ORDER BY l.match_number DESC) FILTER (WHERE lr.placement IS NOT NULL))[1] AS last_placement
        FROM tournament_stage_entries se
        JOIN tournament_stages s ON s.id = se.stage_id
        JOIN registrations r ON r.id = se.registration_id JOIN teams t ON t.id = r.team_id
        LEFT JOIN tournament_lobbies l ON l.stage_id = se.stage_id AND l.group_number = se.group_number
        LEFT JOIN tournament_lobby_results lr ON lr.lobby_id = l.id AND lr.registration_id = se.registration_id
        WHERE s.event_id = :e
        GROUP BY se.stage_id, se.group_number, se.slot_number, t.id, t.team_name
    """, e=event_id):
        tables.setdefault((r["stage_id"], r["group_number"]), []).append(dict(r))
    for r in rows("""SELECT stage_id, group_number, match_number, map_name, scheduled_at, results_at
                     FROM tournament_lobbies WHERE event_id = :e ORDER BY group_number, match_number""", e=event_id):
        lobbies.setdefault((r["stage_id"], r["group_number"]), []).append({
            "match_number": r["match_number"], "map_name": r["map_name"], "scheduled_at": iso(r["scheduled_at"]),
            "finished": bool(r["results_at"])})
    out = []
    for stage in found:
        groups = []
        for number in range(1, stage["group_count"] + 1):
            table, previous = [], None
            for index, r in enumerate(sorted(tables.get((stage["id"], number), []),
                                             key=lambda r: (_key(r), r["slot_number"])), start=1):
                rank = table[-1]["rank"] if previous and _key(previous) == _key(r) else index
                previous = r
                table.append({"rank": rank, "team_id": str(r["team_id"]), "team_name": r["team_name"],
                              **{k: r[k] for k in ("played", "wins", "placement_points", "kills", "penalty", "points")}})
            groups.append({"name": group_name(number), "standings": table, "matches": lobbies.get((stage["id"], number), [])})
        out.append({"name": stage["name"], "groups": groups})
    return out


def public_details(event_id):
    """Extra blocks of an organizer's tournament page."""
    event_id = str(event_id)
    event = rows("""
        SELECT e.venue_type, e.venue, e.stream_url, e.discord_url, e.entry_approval, e.points_system,
               o.slug, o.name, o.logo_url, o.status = 'verified' AS verified
        FROM events e JOIN organizers o ON o.id = e.organizer_id WHERE e.id = :e""", e=event_id)[0]
    return {
        "organizer": {"slug": event["slug"], "name": event["name"], "logo_url": event["logo_url"],
                      "verified": bool(event["verified"])},
        "venue_type": event["venue_type"], "venue": event["venue"], "stream_url": event["stream_url"],
        "discord_url": event["discord_url"], "entry_approval": event["entry_approval"],
        "points_system": event["points_system"],
        "announcements": [{"body": r["body"], "created_at": iso(r["created_at"])} for r in rows(
            "SELECT body, created_at FROM tournament_announcements WHERE event_id = :e ORDER BY created_at DESC LIMIT 50",
            e=event_id)],
        "stages": stages(event_id),
        "prizes_paid": [{"rank": r["rank"], "paid_at": iso(r["prize_paid_at"]), "confirmed": bool(r["prize_confirmed_at"])}
                        for r in rows("""SELECT rank, prize_paid_at, prize_confirmed_at FROM winners
                                         WHERE event_id = :e AND prize_paid_at IS NOT NULL ORDER BY rank""", e=event_id)],
    }


def _host_site():
    return os.getenv("ORGANIZER_URL", "https://hash-tournament.vercel.app").rstrip("/")


def entry_url(registration_id):
    """The captain's private page: pay the host, open the passes, dispute and claim a prize."""
    token = db.session.execute(text("SELECT entry_token FROM registrations WHERE id = :r"), {"r": str(registration_id)}).scalar()
    return f"{_host_site()}/entry/{token}"


def _pass_url(registration_id, user_id):
    """The player's own pass. hfg-dashboard makes the same rows for players without an account."""
    db.session.execute(text("""
        INSERT INTO tournament_passes (registration_id, user_id, name)
        SELECT :r, u.id, left(COALESCE(NULLIF(u.name, ''), NULLIF(u.game_username, ''), 'Player'), 120) FROM users u WHERE u.id = :u
        ON CONFLICT (registration_id, user_id) WHERE user_id IS NOT NULL DO NOTHING"""), {"r": str(registration_id), "u": user_id})
    db.session.commit()
    token = db.session.execute(text("SELECT token FROM tournament_passes WHERE registration_id = :r AND user_id = :u"),
                               {"r": str(registration_id), "u": user_id}).scalar()
    return f"{_host_site()}/pass/{token}" if token else None


def send_entry(event, team, reg):
    """The captain keeps the link to the entry, also without the app."""
    if not reg.contact_email:
        return
    key = "tournament.entry_received"
    paid, waiting = reg.payment_status == "paid" or not event.registration_fee, reg.status == "pending"
    template = {
        "name": "Entry received (tournament)", "category": "transactional", "subject": "{{team}} entered {{tournament}}",
        "preheader": "{{next}}",
        "blocks": [{"type": "heading", "text": "{{team}} entered {{tournament}}", "level": 1},
                   {"type": "text", "text": "{{next}}\n\nKeep this link to yourself. It opens the entry of your team."},
                   {"type": "button", "label": "Open your entry", "url": "{{url}}"},
                   {"type": "text", "text": "{{host}} runs this tournament. Hash only provides the platform."}]}
    hash_mail.send_template(key, [reg.contact_email], {
        "team": team.team_name, "tournament": event.title, "url": entry_url(reg.id), "host": names([event.organizer_id])[event.organizer_id],
        "next": ("Pay the entry fee to the host to confirm your place." if not paid else
                 "The host checks your entry first." if waiting else "Your place is confirmed. Open the passes of your players.")},
        override=None if hash_mail.load_template(key) else template, background=True)


def my_play(event, team, reg, role, user_id):
    """The part of the entry only this team may see: its links, its rooms, its next knockout match and its prize."""
    out = {"waiting_approval": bool(event.entry_approval and reg.status == "pending"
                                    and not (event.registration_fee and reg.payment_status != "paid")),
           "payment_qr_url": event.qr_code_url if reg.payment_status != "paid" and event.registration_fee else None,
           "entry_url": entry_url(reg.id) if role == "captain" and reg.status != "canceled" else None, "pass_url": None,
           "rooms": [], "match": None, "prize": None}
    if reg.status != "confirmed":
        return out
    ids = {"e": str(event.id), "t": str(team.id), "r": str(reg.id)}
    playing = event.status not in {"canceled", "completed"}
    if playing:
        out["pass_url"] = _pass_url(reg.id, int(user_id))
    for r in rows("""
        SELECT s.name AS stage, s.group_count, l.group_number, l.match_number, l.map_name, l.scheduled_at, se.slot_number,
               l.room_released_at, l.results_at, l.room_id, l.room_password, lr.placement, lr.kills, lr.points
        FROM tournament_stage_entries se JOIN tournament_stages s ON s.id = se.stage_id
        JOIN tournament_lobbies l ON l.stage_id = se.stage_id AND l.group_number = se.group_number
        LEFT JOIN tournament_lobby_results lr ON lr.lobby_id = l.id AND lr.registration_id = se.registration_id
        WHERE se.registration_id = :r ORDER BY s.position, l.match_number""", r=ids["r"]):
        open_now = playing and r["room_released_at"] and not r["results_at"]
        out["rooms"].append({
            "stage": r["stage"], "group": group_name(r["group_number"]) if r["group_count"] > 1 else None,
            "match_number": r["match_number"], "map_name": r["map_name"], "scheduled_at": iso(r["scheduled_at"]),
            "slot": r["slot_number"], "finished": bool(r["results_at"]),
            "room_id": r["room_id"] if open_now else None, "room_password": r["room_password"] if open_now else None,
            "placement": r["placement"], "kills": r["kills"], "points": float(r["points"]) if r["points"] is not None else None})
    match = rows("""
        SELECT m.*, a.team_name AS a_name, b.team_name AS b_name FROM tournament_matches m
        LEFT JOIN teams a ON a.id = m.team_a_id LEFT JOIN teams b ON b.id = m.team_b_id
        WHERE m.event_id = :e AND :t IN (m.team_a_id::text, m.team_b_id::text) AND m.winner_team_id IS NULL
        ORDER BY m.round_number DESC LIMIT 1""", e=ids["e"], t=ids["t"])
    if match and playing:
        m = match[0]
        mine_is_a = str(m["team_a_id"]) == ids["t"]
        reports = {str(r["team_id"]): r for r in rows("""
            SELECT DISTINCT ON (team_id) team_id, winner_team_id, team_a_score, team_b_score FROM match_result_submissions
            WHERE match_id = :m AND submitted_by_user IS NOT NULL ORDER BY team_id, created_at DESC""", m=str(m["id"]))}
        opponent_id = m["team_b_id"] if mine_is_a else m["team_a_id"]
        mine = reports.get(ids["t"])
        out["match"] = {
            "id": str(m["id"]), "round_number": m["round_number"], "match_number": m["match_number"], "status": m["status"],
            "opponent_id": str(opponent_id) if opponent_id else None, "opponent": m["b_name"] if mine_is_a else m["a_name"],
            "side": "a" if mine_is_a else "b", "scheduled_at": iso(m["scheduled_at"]), "map_name": m["map_name"],
            "server_region": m["server_region"], "stream_url": m["stream_url"],
            "room_id": m["room_id"] if m["room_released_at"] else None,
            "room_password": m["room_password"] if m["room_released_at"] else None,
            "can_report": role == "captain" and bool(opponent_id),
            "my_report": {"won": str(mine["winner_team_id"]) == ids["t"], "team_a_score": mine["team_a_score"],
                          "team_b_score": mine["team_b_score"]} if mine else None,
            "opponent_reported": bool(opponent_id and str(opponent_id) in reports)}
    won = rows("SELECT rank, prize_paid_at, prize_confirmed_at FROM winners WHERE event_id = :e AND team_id = :t",
               e=ids["e"], t=ids["t"])
    prize = next((p for p in event.prize_breakdown or [] if won and p.get("rank") == won[0]["rank"]), None)
    if prize:
        out["prize"] = {"rank": won[0]["rank"], "amount": prize.get("amount"), "label": prize.get("label"),
                        "paid_at": iso(won[0]["prize_paid_at"]), "confirmed_at": iso(won[0]["prize_confirmed_at"]),
                        "can_confirm": role == "captain" and bool(won[0]["prize_paid_at"]) and not won[0]["prize_confirmed_at"]}
    return out


def confirm_prize(event_id, team_id):
    """The winning captain says the prize arrived. Returns False when the host has not marked it as paid."""
    return db.session.execute(text("""
        UPDATE winners SET prize_confirmed_at = COALESCE(prize_confirmed_at, now())
        WHERE event_id = :e AND team_id = :t AND prize_paid_at IS NOT NULL"""), {"e": str(event_id), "t": str(team_id)}).rowcount == 1


_PROFILE = """
    SELECT o.id, o.slug, o.name, o.kind, o.city, o.about, o.logo_url, o.website_url, o.instagram_url, o.discord_url,
           o.youtube_url, o.games, o.verified_at,
           COUNT(DISTINCT e.id) FILTER (WHERE e.status = 'completed' AND w.id IS NOT NULL)::int AS finished,
           COUNT(DISTINCT e.id) FILTER (WHERE e.status IN ('published', 'ongoing'))::int AS running,
           COUNT(DISTINCT w.id) FILTER (WHERE p.rank IS NOT NULL)::int AS prizes_won,
           COUNT(DISTINCT w.id) FILTER (WHERE p.rank IS NOT NULL AND w.prize_paid_at IS NOT NULL)::int AS prizes_paid,
           COUNT(DISTINCT w.id) FILTER (WHERE p.rank IS NOT NULL AND w.prize_confirmed_at IS NOT NULL)::int AS prizes_confirmed
    FROM organizers o
    LEFT JOIN events e ON e.organizer_id = o.id AND e.visibility AND e.status <> 'draft'
    LEFT JOIN winners w ON w.event_id = e.id
    LEFT JOIN LATERAL (SELECT (x->>'rank')::int AS rank FROM jsonb_array_elements(e.prize_breakdown) x
                       WHERE (x->>'rank')::int = w.rank LIMIT 1) p ON true
    WHERE o.status = 'verified' AND (CAST(:slug AS text) IS NULL OR o.slug = :slug)
    GROUP BY o.id ORDER BY finished DESC, o.verified_at LIMIT 200"""


def profiles(slug=None):
    """Verified organizers with their track record. Contact details stay private."""
    return [{
        "slug": r["slug"], "name": r["name"], "kind": r["kind"], "city": r["city"], "about": r["about"],
        "logo_url": r["logo_url"], "links": {k: r[f"{k}_url"] for k in ("website", "instagram", "discord", "youtube") if r[f"{k}_url"]},
        "games": r["games"] or [], "verified_at": iso(r["verified_at"]),
        "record": {k: r[k] for k in ("finished", "running", "prizes_won", "prizes_paid", "prizes_confirmed")},
    } for r in rows(_PROFILE, slug=slug)]
