from flask import Blueprint, current_app, request, jsonify
from sqlalchemy import text
from datetime import datetime
from zoneinfo import ZoneInfo
from db.extensions import db
from models.event import Event
from services.cafe_tournaments import FLAG_SQL
from services.demo_mode import not_demo_sql
from services.organizer_tournaments import public_details
from services.security import decode_user, extract_bearer_token
import jwt
import time


event_public_bp = Blueprint("event_public", __name__, url_prefix="/api")

IST = ZoneInfo("Asia/Kolkata")
_EVENT_PUBLIC_CACHE = {}
_EVENT_PUBLIC_CACHE_MAX_SIZE = 5000


def _optional_request_user_id():
    """Return the authenticated app user when a valid Bearer token is supplied."""
    token = extract_bearer_token()
    if not token:
        return None

    try:
        claims = jwt.decode(
            token,
            current_app.config["JWT_SECRET_KEY"],
            algorithms=["HS256"],
            options={"require": ["exp", "iat", "uuid"]},
        )
        user_id = decode_user(claims["uuid"], current_app.config["ENCRYPT_PRIVATE_KEY"])
        return int(user_id)
    except (KeyError, TypeError, ValueError, jwt.InvalidTokenError):
        return None
    except Exception:
        current_app.logger.warning("Could not resolve optional public-event authentication")
        return None


def forget_event(event_id):
    """Entries changed: the next read of this tournament and of the lists is fresh (in this process)."""
    marks = (f"event:{event_id}:", f"leaderboard:{event_id}:", "public:")
    for key in list(_EVENT_PUBLIC_CACHE):
        if key.startswith(marks):
            _EVENT_PUBLIC_CACHE.pop(key, None)


def cafe_names(vendor_ids):
    """{vendor_id: name shown to gamers}"""
    ids = [int(v) for v in vendor_ids if v is not None]
    if not ids:
        return {}
    rows = db.session.execute(
        text("SELECT id, COALESCE(NULLIF(trim(display_name), ''), cafe_name) AS name FROM vendors WHERE id = ANY(:ids)"),
        {"ids": ids}).all()
    return {int(r[0]): r[1] for r in rows}


def _entry_fields(r):
    """Extra fields for cafe tournaments. max_players, players_count, team_mode and hosted_by are the
    names the Hash app already reads."""
    taken, team_size = int(r["entries"] or 0), int(r["max_team_size"] or r["team_size"] or 1)
    teams = r["capacity_team"]
    left = max(0, int(teams) - taken) if teams else None
    return {
        "hosted_by": r["hosted_by"],
        "team_mode": "Solo" if team_size == 1 else "Team",
        "max_players": int(teams) * team_size if teams else r["capacity_player"],
        "players_count": min(int(r["players"] or 0), int(teams) * team_size) if teams else int(r["players"] or 0),
        "registration_deadline": r["registration_deadline"].isoformat() if r["registration_deadline"] else None,
        "capacity_team": teams,
        "entries_count": taken,
        "spots_left": left,
        "registration_open": bool(r["entries_open"]) and left != 0,
        "payment_mode": r["payment_mode"],
        "prize_source": r["prize_source"],
        "sponsor_name": r["sponsor_name"],
        "sponsors": r["sponsors"] or [],
        "prize_breakdown": r["prize_breakdown"] or [],
    }


_CAFE_COLUMNS = """
            COALESCE(NULLIF(trim(v.display_name), ''), v.cafe_name, o.name) AS hosted_by,
            e.capacity_team, e.capacity_player, e.max_team_size, e.registration_deadline,
            e.payment_mode, e.prize_source, e.sponsor_name, e.sponsors, e.prize_breakdown,
            (SELECT COUNT(*) FROM registrations r WHERE r.event_id = e.id AND r.status <> 'canceled')::int AS entries,
            (SELECT COALESCE(SUM(GREATEST(1, (SELECT COUNT(*) FROM team_members tm WHERE tm.team_id = t.id)
                                            + jsonb_array_length(t.guest_players))), 0)
             FROM registrations r JOIN teams t ON t.id = r.team_id
             WHERE r.event_id = e.id AND r.status <> 'canceled')::int AS players,
            (e.status = 'published' AND now() < LEAST(e.start_at, COALESCE(e.registration_deadline, e.start_at))
             AND NOT EXISTS (SELECT 1 FROM tournament_matches m WHERE m.event_id = e.id)
             AND NOT EXISTS (SELECT 1 FROM tournament_stages s WHERE s.event_id = e.id)
             AND (e.organizer_id IS NULL OR o.status = 'verified')) AS entries_open"""
_HOSTS = """
        LEFT JOIN vendors v ON v.id = e.vendor_id
        LEFT JOIN organizers o ON o.id = e.organizer_id"""
_CAFE_KEYS = ("hosted_by", "capacity_team", "capacity_player", "max_team_size", "registration_deadline", "payment_mode",
              "prize_source", "sponsor_name", "sponsors", "prize_breakdown", "entries", "players", "entries_open")
_CAFE_TYPES = {"capacity_team": "integer", "capacity_player": "integer", "max_team_size": "integer",
               "registration_deadline": "timestamptz", "prize_breakdown": "jsonb", "sponsors": "jsonb", "entries": "integer",
               "players": "integer", "entries_open": "boolean"}


def _event_flag(start_at, end_at):
    """
    Compute display flag in IST — not UTC, not server time.
      now < start              → 'upcoming'
      start <= now <= end      → 'live'
      now > end                → 'completed'
    """
    now = datetime.now(IST)

    # Normalize — if DB stored naive datetime, treat it as IST
    start = start_at.astimezone(IST) if start_at.tzinfo else start_at.replace(tzinfo=IST)
    end   = end_at.astimezone(IST)   if end_at.tzinfo   else end_at.replace(tzinfo=IST)

    if now < start:
        return "upcoming"
    elif start <= now <= end:
        return "live"
    else:
        return "completed"


@event_public_bp.get("/events/public")
def list_public_events():
    """
    Public event listing — no auth required.
    Query params:
      ?vendor_id=14   (optional — filter by vendor)
      ?flag=live      (optional — filter by flag: live | upcoming | completed)
      ?source=cafe    (optional — only tournaments hosted by cafes)
      ?source=cafe,organizer  (also those of verified esports organizers. They are left out unless asked for,
                       because the released app only knows cafe and community tournaments)
      ?organizer=slug (optional, with source=organizer — one organizer)
    """
    vendor_id = request.args.get("vendor_id", type=int)
    flag_filter = (request.args.get("flag") or "").strip().lower()
    source_filter = (request.args.get("source") or "").strip().lower()  # source=cafe leaves out player-hosted ones
    sources = {s for s in source_filter.split(",") if s in {"cafe", "organizer", "community"}} or {"cafe", "community"}
    organizer = (request.args.get("organizer") or "").strip().lower()[:80]
    limit = request.args.get("limit", default=30, type=int)
    if limit <= 0 or limit > 100:
        return jsonify({"error": "limit must be between 1 and 100"}), 400
    if flag_filter and flag_filter not in {"live", "upcoming", "completed"}:
        return jsonify({"error": "invalid flag. use live|upcoming|completed"}), 400

    viewer_user_id = _optional_request_user_id()
    cache_ttl_sec = 60
    cache_key = f"public:{vendor_id}:{flag_filter}:{','.join(sorted(sources))}:{organizer}:{limit}:viewer:{viewer_user_id or 'anonymous'}"
    now_ts = time.time()
    cached = _EVENT_PUBLIC_CACHE.get(cache_key)
    if cached and cached["expires_at"] > now_ts:
        return jsonify(cached["payload"]), 200

    cafe_sql = f"""
        SELECT
            CASE WHEN e.organizer_id IS NULL THEN 'cafe' ELSE 'organizer' END AS source,
            e.id,
            e.vendor_id,
            NULL::bigint AS host_user_id,
            e.title,
            e.description,
            e.start_at,
            e.end_at,
            e.registration_fee,
            e.currency,
            e.game,
            e.format,
            e.prize_pool,
            e.team_size,
            e.match_rules,
            e.region,
            e.server,
            e.map_pool,
            e.veto_mode,
            e.banner_image_url,
            {FLAG_SQL} AS flag,
            {_CAFE_COLUMNS}
        FROM events e
        {_HOSTS}
        WHERE e.visibility = true
          AND ((:cafes AND e.organizer_id IS NULL AND v.id IS NOT NULL) OR (:organizers AND o.status = 'verified'))
          AND (CAST(:organizer AS text) IS NULL OR o.slug = :organizer)
          -- finished ones stay visible for a while, so players can see the results
          AND (e.status IN ('published', 'ongoing') OR (e.status = 'completed' AND e.end_at > now() - interval '90 days'))
          AND (:vendor_id IS NULL OR e.vendor_id = :vendor_id)
          AND {not_demo_sql('e.vendor_id')}
    """
    if flag_filter:
        cafe_sql += f"""
          AND ({FLAG_SQL}) = :flag_filter
        """

    community_blanks = ", ".join(f"NULL::{_CAFE_TYPES.get(key, 'text')} AS {key}" for key in _CAFE_KEYS)
    community_sql = f"""
        SELECT
            'community' AS source,
            ct.id,
            NULL::bigint AS vendor_id,
            ct.host_user_id,
            ct.title,
            ct.description,
            ct.tournament_start_at AS start_at,
            COALESCE(ct.tournament_end_at, ct.tournament_start_at) AS end_at,
            ct.entry_fee AS registration_fee,
            ct.currency,
            ct.game,
            ct.tournament_type AS format,
            ct.prize_pool,
            CASE
                WHEN ct.team_mode = 'solo' THEN 1
                ELSE NULL
            END AS team_size,
            ct.rules AS match_rules,
            NULL::varchar AS region,
            NULL::varchar AS server,
            '[]'::jsonb AS map_pool,
            'none'::varchar AS veto_mode,
            COALESCE(cfa.file_url, ct.banner_url) AS banner_image_url,
            CASE
                WHEN ct.status = 'completed' THEN 'completed'
                WHEN now() < ct.tournament_start_at THEN 'upcoming'
                WHEN now() BETWEEN ct.tournament_start_at AND COALESCE(ct.tournament_end_at, ct.tournament_start_at) THEN 'live'
                ELSE 'completed'
            END AS flag,
            {community_blanks}
        FROM community_tournaments ct
        LEFT JOIN community_file_assets cfa ON cfa.id = ct.banner_asset_id
        WHERE ct.visibility = true
          AND ct.status IN ('published', 'registration_open', 'registration_closed', 'live', 'completed')
          AND :vendor_id IS NULL
          AND :community AND CAST(:organizer AS text) IS NULL
    """
    if flag_filter:
        community_sql += """
          AND (
            CASE
                WHEN ct.status = 'completed' THEN 'completed'
                WHEN now() < ct.tournament_start_at THEN 'upcoming'
                WHEN now() BETWEEN ct.tournament_start_at AND COALESCE(ct.tournament_end_at, ct.tournament_start_at) THEN 'live'
                ELSE 'completed'
            END = :flag_filter
          )
        """

    sql = f"""
        SELECT *
        FROM (
            {cafe_sql}
            UNION ALL
            {community_sql}
        ) public_events
        -- live, then the next ones, then the latest finished ones, so old results never push out new entries
        ORDER BY CASE flag WHEN 'live' THEN 0 WHEN 'upcoming' THEN 1 ELSE 2 END,
                 CASE WHEN flag <> 'completed' THEN start_at END ASC, start_at DESC
        LIMIT :limit
    """

    rows = db.session.execute(
        text(sql),
        {"vendor_id": vendor_id, "flag_filter": flag_filter or None, "limit": limit, "organizer": organizer or None,
         "cafes": "cafe" in sources, "organizers": "organizer" in sources, "community": "community" in sources}
    ).mappings().all()

    payload = [
        {
            "id": str(r["id"]),
            "source": r["source"],
            "vendor_id": r["vendor_id"],
            "host_user_id": r["host_user_id"],
            "can_manage": bool(
                viewer_user_id
                and r["source"] == "community"
                and r["host_user_id"] is not None
                and int(r["host_user_id"]) == viewer_user_id
            ),
            "title": r["title"],
            "description": r["description"],
            "start_at": r["start_at"].isoformat() if r["start_at"] else None,
            "end_at": r["end_at"].isoformat() if r["end_at"] else None,
            "registration_fee": float(r["registration_fee"] or 0),
            "currency": r["currency"],
            "game": r["game"],
            "format": r["format"],
            "prize_pool": float(r["prize_pool"] or 0),
            "team_size": r["team_size"],
            "match_rules": r["match_rules"],
            "region": r["region"],
            "server": r["server"],
            "map_pool": r["map_pool"] or [],
            "veto_mode": r["veto_mode"],
            "banner_image_url": r["banner_image_url"],
            "flag": r["flag"],
            **(_entry_fields(r) if r["source"] != "community" else {}),
        }
        for r in rows
    ]

    if len(_EVENT_PUBLIC_CACHE) >= _EVENT_PUBLIC_CACHE_MAX_SIZE:
        _EVENT_PUBLIC_CACHE.pop(next(iter(_EVENT_PUBLIC_CACHE)))
    _EVENT_PUBLIC_CACHE[cache_key] = {"payload": payload, "expires_at": now_ts + cache_ttl_sec}

    return jsonify(payload), 200


@event_public_bp.get("/gamers/<int:user_id>/profile")
def get_public_gamer_profile(user_id):
    """Public, display-safe gamer profile for tournament screens."""
    row = db.session.execute(text("""
        SELECT
            u.id,
            u.name AS display_name,
            u.game_username,
            u.avatar_path AS avatar_url,
            u.created_at AS member_since,
            COALESCE(registrations.tournaments_joined, 0)::int AS tournaments_joined,
            COALESCE(hosted.tournaments_hosted, 0)::int AS tournaments_hosted,
            COALESCE(hosted.tournaments_completed, 0)::int AS tournaments_completed,
            COALESCE(results.wins, 0)::int AS wins,
            COALESCE(results.podium_finishes, 0)::int AS podium_finishes,
            CASE WHEN hv.verification_status = 'verified' THEN true ELSE false END AS is_verified_host,
            CASE WHEN hv.verification_status = 'verified' THEN hv.host_tier ELSE NULL END AS host_tier,
            CASE WHEN hv.verification_status = 'verified' THEN hv.average_rating ELSE NULL END AS average_rating,
            CASE WHEN hv.verification_status = 'verified' THEN hv.completion_rate ELSE NULL END AS completion_rate,
            CASE WHEN hv.verification_status = 'verified' THEN hv.on_time_payout_rate ELSE NULL END AS on_time_payout_rate
        FROM users u
        LEFT JOIN community_host_verifications hv ON hv.user_id = u.id
        LEFT JOIN LATERAL (
            SELECT COUNT(*) AS tournaments_joined
            FROM community_tournament_registrations ctr
            WHERE ctr.user_id = u.id
              AND ctr.status = 'confirmed'
        ) registrations ON true
        LEFT JOIN LATERAL (
            SELECT
                COUNT(*) AS tournaments_hosted,
                COUNT(*) FILTER (WHERE ct.status = 'completed') AS tournaments_completed
            FROM community_tournaments ct
            WHERE ct.host_user_id = u.id
        ) hosted ON true
        LEFT JOIN LATERAL (
            SELECT
                COUNT(*) FILTER (WHERE ctp.rank = 1) AS wins,
                COUNT(*) FILTER (WHERE ctp.rank BETWEEN 1 AND 3) AS podium_finishes
            FROM community_tournament_payouts ctp
            WHERE ctp.user_id = u.id
              AND ctp.status NOT IN ('cancelled', 'failed')
        ) results ON true
        WHERE u.id = :user_id
          AND u.parent_type = 'user'
          AND u.deleted_at IS NULL
        LIMIT 1
    """), {"user_id": user_id}).mappings().first()

    if not row:
        return jsonify({"message": "Gamer not found"}), 404

    return jsonify({
        "id": int(row["id"]),
        "display_name": row["display_name"] or "",
        "game_username": row["game_username"] or "",
        "avatar_url": row["avatar_url"] or None,
        "member_since": row["member_since"].isoformat() if row["member_since"] else None,
        "tournament_stats": {
            "tournaments_joined": int(row["tournaments_joined"]),
            "tournaments_hosted": int(row["tournaments_hosted"]),
            "tournaments_completed": int(row["tournaments_completed"]),
            "wins": int(row["wins"]),
            "podium_finishes": int(row["podium_finishes"]),
        },
        "host": {
            "is_verified": bool(row["is_verified_host"]),
            "tier": row["host_tier"],
            "average_rating": float(row["average_rating"]) if row["average_rating"] is not None else None,
            "completion_rate": float(row["completion_rate"]) if row["completion_rate"] is not None else None,
            "on_time_payout_rate": float(row["on_time_payout_rate"]) if row["on_time_payout_rate"] is not None else None,
        },
    }), 200


def _public_teams(event_id):
    """Entered teams: names only, never contact details."""
    rows = db.session.execute(text("""
        SELECT t.id, t.team_name, r.seed_number, r.points, r.status, w.rank
        FROM registrations r JOIN teams t ON t.id = r.team_id
        LEFT JOIN winners w ON w.event_id = r.event_id AND w.team_id = r.team_id
        WHERE r.event_id = :event_id AND r.status <> 'canceled'
        ORDER BY w.rank NULLS LAST, r.points DESC NULLS LAST, r.seed_number NULLS LAST, r.created_at
    """), {"event_id": str(event_id)}).mappings().all()
    return [{"id": str(r["id"]), "name": r["team_name"], "seed": r["seed_number"], "rank": r["rank"] or index,
             "final_rank": r["rank"], "points": float(r["points"]) if r["points"] is not None else 0,
             "confirmed": r["status"] == "confirmed"}
            for index, r in enumerate(rows, start=1)]


@event_public_bp.get("/events/<uuid:event_id>")
def get_event(event_id):
    """
    Single event detail — no auth required.
    Returns full event info including team count and flag.
    """
    viewer_user_id = _optional_request_user_id()
    cache_ttl_sec = 15
    cache_key = f"event:{event_id}:viewer:{viewer_user_id or 'anonymous'}"
    now_ts = time.time()
    cached = _EVENT_PUBLIC_CACHE.get(cache_key)
    if cached and cached["expires_at"] > now_ts:
        return jsonify(cached["payload"]), 200

    row = db.session.execute(text(f"""
        SELECT
            e.id,
            e.vendor_id,
            e.title,
            e.description,
            e.start_at,
            e.end_at,
            e.registration_fee,
            e.currency,
            e.game,
            e.format,
            e.prize_pool,
            e.team_size,
            e.match_rules,
            e.region,
            e.server,
            e.check_in_starts_at,
            e.check_in_ends_at,
            e.map_pool,
            e.veto_mode,
            e.min_team_size,
            e.allow_solo,
            e.allow_individual,
            e.banner_image_url,
            e.status, e.cancel_reason, e.organizer_id,
            {FLAG_SQL} AS flag,
            {_CAFE_COLUMNS}
        FROM events e
        {_HOSTS}
        WHERE e.id = :event_id AND e.visibility = true AND e.status <> 'draft'
        LIMIT 1
    """), {"event_id": str(event_id)}).mappings().first()
    if not row:
        community_row = db.session.execute(text("""
            SELECT
                ct.id,
                NULL::bigint AS vendor_id,
                ct.host_user_id,
                ct.title,
                ct.description,
                ct.tournament_start_at AS start_at,
                COALESCE(ct.tournament_end_at, ct.tournament_start_at) AS end_at,
                ct.entry_fee AS registration_fee,
                ct.currency,
                ct.game,
                ct.tournament_type AS format,
                ct.prize_pool,
                CASE
                    WHEN ct.team_mode = 'solo' THEN 1
                    ELSE NULL
                END AS team_size,
                ct.rules AS match_rules,
                NULL::varchar AS region,
                NULL::varchar AS server,
                NULL::timestamptz AS check_in_starts_at,
                NULL::timestamptz AS check_in_ends_at,
                '[]'::jsonb AS map_pool,
                'none'::varchar AS veto_mode,
                NULL::integer AS capacity_team,
                ct.max_players AS capacity_player,
                1 AS min_team_size,
                CASE
                    WHEN ct.team_mode = 'solo' THEN 1
                    ELSE NULL
                END AS max_team_size,
                ct.team_mode = 'solo' AS allow_solo,
                ct.team_mode = 'solo' AS allow_individual,
                ct.registration_end_at AS registration_deadline,
                COALESCE(cfa.file_url, ct.banner_url) AS banner_image_url,
                ct.registered_players_count AS team_count,
                CASE
                    WHEN ct.status = 'completed' THEN 'completed'
                    WHEN now() < ct.tournament_start_at THEN 'upcoming'
                    WHEN now() BETWEEN ct.tournament_start_at AND COALESCE(ct.tournament_end_at, ct.tournament_start_at) THEN 'live'
                    ELSE 'completed'
                END AS flag
            FROM community_tournaments ct
            LEFT JOIN community_file_assets cfa ON cfa.id = ct.banner_asset_id
            WHERE ct.id = :event_id
              AND ct.visibility = true
              AND ct.status IN ('published', 'registration_open', 'registration_closed', 'live', 'completed')
            LIMIT 1
        """), {"event_id": str(event_id)}).mappings().first()
        if not community_row:
            return jsonify({"message": "Not Found"}), 404
        row = community_row
        source = "community"
    else:
        source = "organizer" if row["organizer_id"] else "cafe"

    payload = {
        "id": str(row["id"]),
        "source": source,
        "vendor_id": row["vendor_id"],
        "host_user_id": row.get("host_user_id"),
        "can_manage": bool(
            viewer_user_id
            and source == "community"
            and row.get("host_user_id") is not None
            and int(row["host_user_id"]) == viewer_user_id
        ),
        "title": row["title"],
        "description": row["description"],
        "start_at": row["start_at"].isoformat() if row["start_at"] else None,
        "end_at": row["end_at"].isoformat() if row["end_at"] else None,
        "registration_fee": float(row["registration_fee"] or 0),
        "currency": row["currency"],
        "game": row["game"],
        "format": row["format"],
        "prize_pool": float(row["prize_pool"] or 0),
        "team_size": row["team_size"],
        "match_rules": row["match_rules"],
        "region": row["region"],
        "server": row["server"],
        "check_in_starts_at": row["check_in_starts_at"].isoformat() if row["check_in_starts_at"] else None,
        "check_in_ends_at": row["check_in_ends_at"].isoformat() if row["check_in_ends_at"] else None,
        "map_pool": row["map_pool"] or [],
        "veto_mode": row["veto_mode"],
        "capacity_team": row["capacity_team"],
        "capacity_player": row["capacity_player"],
        "min_team_size": row["min_team_size"],
        "max_team_size": row["max_team_size"],
        "allow_solo": row["allow_solo"],
        "allow_individual": row["allow_individual"],
        "registration_deadline": row["registration_deadline"].isoformat() if row["registration_deadline"] else None,
        "team_count": int((row["entries"] if source != "community" else row["team_count"]) or 0),
        "banner_image_url": row["banner_image_url"],
        "flag": row["flag"],
    }
    if source != "community":
        # Entries, the bracket and a cancel change on the day; other workers and the cafe dashboard cannot clear this copy.
        cache_ttl_sec = 2
        payload.update(_entry_fields(row))
        payload.update(canceled=row["status"] == "canceled", cancel_reason=row["cancel_reason"], teams=_public_teams(event_id))
    if source == "organizer":
        payload.update(public_details(event_id))
    if len(_EVENT_PUBLIC_CACHE) >= _EVENT_PUBLIC_CACHE_MAX_SIZE:
        _EVENT_PUBLIC_CACHE.pop(next(iter(_EVENT_PUBLIC_CACHE)))
    _EVENT_PUBLIC_CACHE[cache_key] = {"payload": payload, "expires_at": now_ts + cache_ttl_sec}
    return jsonify(payload), 200


@event_public_bp.get("/events/<uuid:event_id>/leaderboard")
def get_event_leaderboard(event_id):
    """
    Specific event leaderboard.
    Query params:
      ?stage=auto|winners|provisional
        auto        -> winners if available, else provisional
        winners     -> final published winners leaderboard
        provisional -> provisional leaderboard
    """
    stage = (request.args.get("stage") or "auto").strip().lower()
    if stage not in {"auto", "winners", "provisional"}:
        return jsonify({"error": "invalid stage. use auto|winners|provisional"}), 400

    cache_ttl_sec = 60
    cache_key = f"leaderboard:{event_id}:{stage}"
    now_ts = time.time()
    cached = _EVENT_PUBLIC_CACHE.get(cache_key)
    if cached and cached["expires_at"] > now_ts:
        return jsonify(cached["payload"]), 200

    e = Event.query.filter(Event.id == event_id, Event.visibility.is_(True), Event.status != "draft").first()
    if not e:
        community_tournament = db.session.execute(
            text("""
                SELECT id, title
                FROM community_tournaments
                WHERE id = :event_id
                  AND visibility = true
                  AND status IN ('published', 'registration_open', 'registration_closed', 'live', 'completed')
                LIMIT 1
            """),
            {"event_id": str(event_id)},
        ).mappings().first()
        if not community_tournament:
            payload = {
                "event_id": str(event_id),
                "event_title": None,
                "source": None,
                "stage": "provisional" if stage == "auto" else stage,
                "availability": "not_available_yet",
                "leaderboard": [],
            }
            if len(_EVENT_PUBLIC_CACHE) >= _EVENT_PUBLIC_CACHE_MAX_SIZE:
                _EVENT_PUBLIC_CACHE.pop(next(iter(_EVENT_PUBLIC_CACHE)))
            _EVENT_PUBLIC_CACHE[cache_key] = {"payload": payload, "expires_at": now_ts + cache_ttl_sec}
            return jsonify(payload), 200

        def _fetch_community_winners():
            return db.session.execute(
                text("""
                    SELECT
                        p.user_id,
                        u.name AS user_name,
                        u.game_username,
                        p.rank,
                        p.amount,
                        p.currency,
                        p.status,
                        p.created_at
                    FROM community_tournament_payouts p
                    LEFT JOIN users u ON u.id = p.user_id
                    WHERE p.tournament_id = :event_id
                      AND p.status NOT IN ('cancelled', 'failed')
                    ORDER BY p.rank ASC NULLS LAST, p.amount DESC, u.name ASC
                """),
                {"event_id": str(event_id)},
            ).mappings().all()

        def _fetch_community_provisional():
            return db.session.execute(
                text("""
                    SELECT DISTINCT ON (COALESCE(r.rank, 2147483647), r.winner_user_id, r.id)
                        r.id AS result_id,
                        r.winner_user_id AS user_id,
                        u.name AS user_name,
                        u.game_username,
                        r.rank,
                        r.score,
                        r.status,
                        r.verified_at,
                        r.created_at
                    FROM community_match_results r
                    LEFT JOIN users u ON u.id = r.winner_user_id
                    WHERE r.tournament_id = :event_id
                      AND r.status IN ('verified', 'admin_overridden')
                      AND (r.rank IS NOT NULL OR r.winner_user_id IS NOT NULL)
                    ORDER BY COALESCE(r.rank, 2147483647), r.winner_user_id, r.id, r.verified_at DESC NULLS LAST
                """),
                {"event_id": str(event_id)},
            ).mappings().all()

        selected_stage = stage
        rows = []
        if stage == "auto":
            rows = _fetch_community_winners()
            if rows:
                selected_stage = "winners"
            else:
                rows = _fetch_community_provisional()
                selected_stage = "provisional"
        elif stage == "winners":
            rows = _fetch_community_winners()
        else:
            rows = _fetch_community_provisional()

        if selected_stage == "winners":
            leaderboard = [
                {
                    "team_id": None,
                    "team_name": r["game_username"] or r["user_name"] or f"User {r['user_id']}",
                    "user_id": int(r["user_id"]),
                    "user_name": r["user_name"],
                    "game_username": r["game_username"],
                    "rank": int(r["rank"]) if r["rank"] is not None else None,
                    "amount": float(r["amount"] or 0),
                    "currency": r["currency"],
                    "payout_status": r["status"],
                }
                for r in rows
            ]
        else:
            leaderboard = [
                {
                    "team_id": None,
                    "team_name": r["game_username"] or r["user_name"] or (f"User {r['user_id']}" if r["user_id"] else "Unassigned"),
                    "user_id": int(r["user_id"]) if r["user_id"] else None,
                    "user_name": r["user_name"],
                    "game_username": r["game_username"],
                    "rank": int(r["rank"]) if r["rank"] is not None else None,
                    "score": r["score"],
                    "result_id": str(r["result_id"]),
                    "result_status": r["status"],
                }
                for r in rows
            ]

        payload = {
            "event_id": str(community_tournament["id"]),
            "event_title": community_tournament["title"],
            "source": "community",
            "stage": selected_stage,
            "availability": "available" if leaderboard else "not_available_yet",
            "leaderboard": leaderboard,
        }
        if len(_EVENT_PUBLIC_CACHE) >= _EVENT_PUBLIC_CACHE_MAX_SIZE:
            _EVENT_PUBLIC_CACHE.pop(next(iter(_EVENT_PUBLIC_CACHE)))
        _EVENT_PUBLIC_CACHE[cache_key] = {"payload": payload, "expires_at": now_ts + cache_ttl_sec}
        return jsonify(payload), 200

    def _fetch_rows(table_name, rank_column):
        sql = text(f"""
            SELECT
                t.id AS team_id,
                t.team_name AS team_name,
                lb.{rank_column} AS rank
            FROM {table_name} lb
            JOIN teams t ON t.id = lb.team_id
            WHERE lb.event_id = :event_id
            ORDER BY lb.{rank_column} ASC, t.team_name ASC
        """)
        return db.session.execute(sql, {"event_id": str(e.id)}).mappings().all()

    selected_stage = stage
    rows = []

    if stage == "auto":
        rows = _fetch_rows("winners", "rank")
        if rows:
            selected_stage = "winners"
        else:
            rows = _fetch_rows("provisional_results", "proposed_rank")
            selected_stage = "provisional"
    elif stage == "winners":
        rows = _fetch_rows("winners", "rank")
    else:
        rows = _fetch_rows("provisional_results", "proposed_rank")

    payload = {
        "event_id": str(e.id),
        "event_title": e.title,
        "source": "organizer" if e.organizer_id else "cafe",
        "stage": selected_stage,
        "availability": "available" if rows else "not_available_yet",
        "leaderboard": [
            {
                "team_id": str(r["team_id"]),
                "team_name": r["team_name"],
                "user_id": None,
                "rank": int(r["rank"])
            }
            for r in rows
        ]
    }
    if len(_EVENT_PUBLIC_CACHE) >= _EVENT_PUBLIC_CACHE_MAX_SIZE:
        _EVENT_PUBLIC_CACHE.pop(next(iter(_EVENT_PUBLIC_CACHE)))
    _EVENT_PUBLIC_CACHE[cache_key] = {"payload": payload, "expires_at": now_ts + cache_ttl_sec}
    return jsonify(payload), 200


@event_public_bp.get("/events/<uuid:event_id>/results/provisional")
def get_event_provisional_results(event_id):
    """
    Specific event provisional results.
    Public endpoint.
    """
    cache_ttl_sec = 60
    cache_key = f"provisional:{event_id}"
    now_ts = time.time()
    cached = _EVENT_PUBLIC_CACHE.get(cache_key)
    if cached and cached["expires_at"] > now_ts:
        return jsonify(cached["payload"]), 200

    e = Event.query.filter(Event.id == event_id, Event.visibility.is_(True), Event.status != "draft").first()
    if not e:
        community_tournament = db.session.execute(
            text("""
                SELECT id, title
                FROM community_tournaments
                WHERE id = :event_id
                  AND visibility = true
                  AND status IN ('published', 'registration_open', 'registration_closed', 'live', 'completed')
                LIMIT 1
            """),
            {"event_id": str(event_id)},
        ).mappings().first()
        if not community_tournament:
            return jsonify({"message": "Not Found"}), 404

        rows = db.session.execute(
            text("""
                SELECT
                    r.id,
                    r.tournament_id AS event_id,
                    r.winner_user_id AS user_id,
                    u.name AS user_name,
                    u.game_username,
                    r.rank AS proposed_rank,
                    r.submitted_by_user_id,
                    r.score,
                    r.status,
                    COALESCE(r.verified_at, r.created_at) AS published_at
                FROM community_match_results r
                LEFT JOIN users u ON u.id = r.winner_user_id
                WHERE r.tournament_id = :event_id
                  AND r.status IN ('verified', 'admin_overridden')
                  AND (r.rank IS NOT NULL OR r.winner_user_id IS NOT NULL)
                ORDER BY COALESCE(r.rank, 2147483647), u.name ASC, r.created_at ASC
            """),
            {"event_id": str(event_id)}
        ).mappings().all()

        payload = {
            "event_id": str(community_tournament["id"]),
            "event_title": community_tournament["title"],
            "source": "community",
            "result_type": "provisional",
            "results": [
                {
                    "id": str(r["id"]),
                    "event_id": str(r["event_id"]),
                    "team_id": None,
                    "team_name": r["game_username"] or r["user_name"] or (f"User {r['user_id']}" if r["user_id"] else "Unassigned"),
                    "user_id": int(r["user_id"]) if r["user_id"] else None,
                    "user_name": r["user_name"],
                    "game_username": r["game_username"],
                    "proposed_rank": int(r["proposed_rank"]) if r["proposed_rank"] is not None else None,
                    "submitted_by_vendor": None,
                    "submitted_by_user_id": int(r["submitted_by_user_id"]) if r["submitted_by_user_id"] else None,
                    "score": r["score"],
                    "status": r["status"],
                    "published_at": r["published_at"].isoformat() if r["published_at"] else None
                }
                for r in rows
            ]
        }
        if len(_EVENT_PUBLIC_CACHE) >= _EVENT_PUBLIC_CACHE_MAX_SIZE:
            _EVENT_PUBLIC_CACHE.pop(next(iter(_EVENT_PUBLIC_CACHE)))
        _EVENT_PUBLIC_CACHE[cache_key] = {"payload": payload, "expires_at": now_ts + cache_ttl_sec}
        return jsonify(payload), 200

    rows = db.session.execute(
        text("""
            SELECT
                pr.id,
                pr.event_id,
                pr.team_id,
                t.team_name,
                pr.proposed_rank,
                pr.submitted_by_vendor,
                -- hfg-dashboard calls this column submitted_at; older databases have published_at
                COALESCE(to_jsonb(pr)->>'published_at', to_jsonb(pr)->>'submitted_at') AS published_at
            FROM provisional_results pr
            JOIN teams t ON t.id = pr.team_id
            WHERE pr.event_id = :event_id
            ORDER BY pr.proposed_rank ASC, t.team_name ASC
        """),
        {"event_id": str(e.id)}
    ).mappings().all()

    payload = {
        "event_id": str(e.id),
        "event_title": e.title,
        "source": "organizer" if e.organizer_id else "cafe",
        "result_type": "provisional",
        "results": [
            {
                "id": str(r["id"]),
                "event_id": str(r["event_id"]),
                "team_id": str(r["team_id"]),
                "team_name": r["team_name"],
                "proposed_rank": int(r["proposed_rank"]),
                "submitted_by_vendor": int(r["submitted_by_vendor"]) if r["submitted_by_vendor"] is not None else None,
                "published_at": r["published_at"]
            }
            for r in rows
        ]
    }
    if len(_EVENT_PUBLIC_CACHE) >= _EVENT_PUBLIC_CACHE_MAX_SIZE:
        _EVENT_PUBLIC_CACHE.pop(next(iter(_EVENT_PUBLIC_CACHE)))
    _EVENT_PUBLIC_CACHE[cache_key] = {"payload": payload, "expires_at": now_ts + cache_ttl_sec}
    return jsonify(payload), 200
