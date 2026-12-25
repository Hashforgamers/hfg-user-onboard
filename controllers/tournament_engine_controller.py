from datetime import datetime, timezone

from flask import Blueprint, request, jsonify

from db.extensions import db
from models.event import Event
from models.team import Team
from models.teamMember import TeamMember
from models.tournamentMatch import TournamentMatch, MatchStatus
from models.matchResultSubmission import MatchResultSubmission
from models.matchDispute import MatchDispute
from models.mapVetoAction import MapVetoAction
from controllers.event_participation_controller import _acting_user
from services import cafe_tournaments as rules
from services.cafe_tournaments import EntryError


tournament_engine_bp = Blueprint("tournament_engine", __name__, url_prefix="/api")


DEFAULT_VALORANT_MAP_POOL = ["Bind", "Haven", "Split", "Ascent", "Icebox", "Lotus", "Sunset"]


def _body():
    return request.get_json(silent=True) or {}


def _now():
    return datetime.now(timezone.utc)


def _open_match(event_id, match_id):
    """Locked, and only while it can still change. A decided match is corrected by the cafe, because a
    later match may already depend on it."""
    event = rules.lock_event(event_id)
    match = TournamentMatch.query.filter_by(id=match_id, event_id=event_id).with_for_update().first_or_404()
    if event.status in {"completed", "canceled"} or match.winner_team_id:
        raise EntryError("match_closed", f"This match already has a result. Ask the {rules.host(event)} to change it.")
    return match


def _team_name_map(team_ids):
    if not team_ids:
        return {}
    teams = Team.query.filter(Team.id.in_(team_ids)).all()
    return {str(team.id): team.team_name for team in teams}


def _scores(match_ids):
    if not match_ids:
        return {}
    rows = (
        db.session.query(MatchResultSubmission.match_id, MatchResultSubmission.team_a_score, MatchResultSubmission.team_b_score)
        .filter(MatchResultSubmission.match_id.in_(match_ids), MatchResultSubmission.status == "accepted")
        .order_by(MatchResultSubmission.created_at.asc())
        .all()
    )
    return {row[0]: (row[1], row[2]) for row in rows}


def _match_payload(match, names=None, scores=None):
    if names is None:
        names = _team_name_map([tid for tid in [match.team_a_id, match.team_b_id, match.winner_team_id] if tid])
    if scores is None:
        scores = _scores([match.id])
    a_score, b_score = scores.get(match.id, (None, None)) if match.winner_team_id else (None, None)
    return {
        "id": str(match.id),
        "event_id": str(match.event_id),
        "round_number": match.round_number,
        "match_number": match.match_number,
        "status": match.status,
        "team_a_id": str(match.team_a_id) if match.team_a_id else None,
        "team_b_id": str(match.team_b_id) if match.team_b_id else None,
        "team_a_name": names.get(str(match.team_a_id)) if match.team_a_id else None,
        "team_b_name": names.get(str(match.team_b_id)) if match.team_b_id else None,
        "winner_team_id": str(match.winner_team_id) if match.winner_team_id else None,
        "winner_team_name": names.get(str(match.winner_team_id)) if match.winner_team_id else None,
        "team_a_score": a_score,
        "team_b_score": b_score,
        "is_bye": match.round_number == 1 and bool(match.team_a_id) != bool(match.team_b_id),
        "scheduled_at": match.scheduled_at.isoformat() if match.scheduled_at else None,
        "lobby_instructions": match.lobby_instructions,
        "map_name": match.map_name,
        "server_region": match.server_region,
        "admin_notes": None,  # written by cafe staff for themselves; this endpoint is public
        "map_pool": match.map_pool or [],
        "veto_mode": match.veto_mode,
        "team_a_captain_confirmed_at": match.team_a_captain_confirmed_at.isoformat() if match.team_a_captain_confirmed_at else None,
        "team_b_captain_confirmed_at": match.team_b_captain_confirmed_at.isoformat() if match.team_b_captain_confirmed_at else None,
        "observer_user_id": match.observer_user_id,
        "stream_url": match.stream_url,
        "match_timer_started_at": match.match_timer_started_at.isoformat() if match.match_timer_started_at else None,
    }


def _ensure_team_member(team_id, user_id):
    return TeamMember.query.filter_by(team_id=team_id, user_id=int(user_id)).first() is not None


def _ensure_captain(team_id, user_id):
    return TeamMember.query.filter_by(team_id=team_id, user_id=int(user_id), role="captain").first() is not None


def _score(value):
    if value in (None, ""):
        return None
    try:
        score = int(value)
    except (TypeError, ValueError):
        score = -1
    if not 0 <= score <= 9999:
        raise EntryError("invalid_score", "Scores must be whole numbers.", 400, "score")
    return score


def _proof(event, value):
    """A link the organizer will open, so only https."""
    if not event.organizer_id:
        return value
    link = str(value or "").strip()
    if link and (len(link) > 1000 or not link.startswith("https://") or any(c.isspace() or c in '<>"' for c in link)):
        raise EntryError("invalid_link", "The proof must be a link that starts with https://", 400, "screenshot_url")
    return link or None


def _build_lobby_instructions(event, match):
    if event.organizer_id and event.venue_type == "online":
        return ("The organizer posts the room ID and password on this page before the match. "
                "Afterwards both captains report the score here.")
    if event.organizer_id:
        return "Go to the match desk when your match is called."
    if (event.game or "").lower() != "valorant":
        return "Go to the front desk when your match is called. Staff will give you your stations."
    region = match.server_region or event.server or event.region or "Organizer selected"
    map_text = match.map_name or "Map veto/admin selection pending"
    return (
        f"Valorant custom lobby: Team A creates the lobby and invites Team B. "
        f"Server: {region}. Map: {map_text}. Captains must upload the final scoreboard screenshot."
    )


def _advance_winner(event, match, winner_team_id):
    match.winner_team_id = winner_team_id
    match.status = MatchStatus.COMPLETED
    next_match = TournamentMatch.query.filter_by(
        event_id=event.id,
        round_number=match.round_number + 1,
        match_number=(match.match_number + 1) // 2,
    ).first()
    if not next_match:
        return
    if match.match_number % 2 == 1:
        next_match.team_a_id = winner_team_id
    else:
        next_match.team_b_id = winner_team_id
    if next_match.team_a_id and next_match.team_b_id:
        next_match.status = MatchStatus.READY
    next_match.lobby_instructions = _build_lobby_instructions(event, next_match)


@tournament_engine_bp.get("/events/<uuid:event_id>/matches")
def list_event_matches(event_id):
    Event.query.filter(Event.id == event_id, Event.visibility.is_(True), Event.status != "draft").first_or_404()
    matches = (
        TournamentMatch.query
        .filter_by(event_id=event_id)
        .order_by(TournamentMatch.round_number.asc(), TournamentMatch.match_number.asc())
        .all()
    )
    names = _team_name_map({tid for m in matches for tid in (m.team_a_id, m.team_b_id) if tid})
    scores = _scores([m.id for m in matches])
    return jsonify([_match_payload(match, names, scores) for match in matches]), 200


@tournament_engine_bp.post("/events/<uuid:event_id>/teams/<uuid:team_id>/check-in")
def check_in_team(event_id, team_id):
    user_id = _acting_user(_body())
    if user_id is None:
        return jsonify({"error": "user_id required"}), 400
    event = rules.lock_event(event_id)
    if not _ensure_team_member(team_id, user_id):
        return jsonify({"error": "only team members can check in"}), 403
    team = Team.query.filter_by(id=team_id, event_id=event.id).first_or_404()
    reg = rules.check_in(event, team)
    db.session.commit()
    return jsonify({"ok": True, "checked_in_at": reg.checked_in_at.isoformat()}), 200


@tournament_engine_bp.post("/events/<uuid:event_id>/matches/<uuid:match_id>/confirm")
def confirm_match(event_id, match_id):
    body = _body()
    user_id = _acting_user(body)
    team_id = body.get("team_id")
    if user_id is None or not team_id:
        return jsonify({"error": "user_id and team_id required"}), 400
    if not _ensure_captain(team_id, user_id):
        return jsonify({"error": "only team captains can confirm"}), 403
    match = _open_match(event_id, match_id)
    if str(team_id) == str(match.team_a_id):
        match.team_a_captain_confirmed_at = _now()
    elif str(team_id) == str(match.team_b_id):
        match.team_b_captain_confirmed_at = _now()
    else:
        return jsonify({"error": "team_id must be one of the match teams"}), 400
    if match.team_a_captain_confirmed_at and match.team_b_captain_confirmed_at and match.status == MatchStatus.READY:
        match.status = MatchStatus.LOBBY_CREATED
    db.session.commit()
    return jsonify(_match_payload(match)), 200


@tournament_engine_bp.post("/events/<uuid:event_id>/matches/<uuid:match_id>/result-submissions")
def submit_match_result(event_id, match_id):
    body = _body()
    user_id = _acting_user(body)
    team_id = body.get("team_id")
    winner_team_id = body.get("winner_team_id")
    if user_id is None or not team_id:
        return jsonify({"error": "user_id and team_id required"}), 400
    if not _ensure_captain(team_id, user_id):
        return jsonify({"error": "only team captains can submit results"}), 403
    event = Event.query.filter_by(id=event_id, visibility=True).first_or_404()
    match = _open_match(event_id, match_id)
    if str(team_id) not in {str(match.team_a_id), str(match.team_b_id)}:
        return jsonify({"error": "team_id must be one of the match teams"}), 400
    if winner_team_id and str(winner_team_id) not in {str(match.team_a_id), str(match.team_b_id)}:
        return jsonify({"error": "winner_team_id must be one of the match teams"}), 400

    submission = MatchResultSubmission(
        event_id=event.id,
        match_id=match.id,
        team_id=team_id,
        submitted_by_user=int(user_id),
        winner_team_id=winner_team_id,
        team_a_score=_score(body.get("team_a_score")),
        team_b_score=_score(body.get("team_b_score")),
        screenshot_url=_proof(event, body.get("screenshot_url")),
        notes=str(body.get("notes") or "").strip()[:500] or None,
    )
    db.session.add(submission)
    prior = (
        MatchResultSubmission.query
        .filter(MatchResultSubmission.match_id == match.id)
        .filter(MatchResultSubmission.team_id != team_id)
        .order_by(MatchResultSubmission.created_at.desc())
        .first()
    )
    if prior and prior.winner_team_id and winner_team_id and str(prior.winner_team_id) == str(winner_team_id):
        prior.status = "accepted"
        submission.status = "accepted"
        # Both captains agree now, so an earlier mismatch is settled.
        MatchDispute.query.filter_by(match_id=match.id, status="open").update({"status": "resolved", "resolved_at": _now()})
        _advance_winner(event, match, winner_team_id)
    elif prior and prior.winner_team_id and winner_team_id and str(prior.winner_team_id) != str(winner_team_id):
        match.status = MatchStatus.DISPUTED
        db.session.add(MatchDispute(
            event_id=event.id,
            match_id=match.id,
            team_id=team_id,
            opened_by_user=int(user_id),
            reason="Captain result mismatch",
        ))
    else:
        match.status = MatchStatus.AWAITING_RESULTS
    db.session.commit()
    return jsonify(_match_payload(match)), 201


@tournament_engine_bp.post("/events/<uuid:event_id>/matches/<uuid:match_id>/disputes")
def open_match_dispute(event_id, match_id):
    body = _body()
    user_id = _acting_user(body)
    team_id = body.get("team_id")
    if user_id is None or not team_id:
        return jsonify({"error": "user_id and team_id required"}), 400
    if not _ensure_team_member(team_id, user_id):
        return jsonify({"error": "only match team members can dispute"}), 403
    match = _open_match(event_id, match_id)
    if str(team_id) not in {str(match.team_a_id), str(match.team_b_id)}:
        return jsonify({"error": "team_id must be one of the match teams"}), 400
    match.status = MatchStatus.DISPUTED
    db.session.add(MatchDispute(
        event_id=event_id,
        match_id=match.id,
        opened_by_user=int(user_id),
        team_id=team_id,
        reason=str(body.get("reason") or "").strip()[:500] or None,
    ))
    db.session.commit()
    return jsonify(_match_payload(match)), 201


@tournament_engine_bp.post("/events/<uuid:event_id>/matches/<uuid:match_id>/veto")
def add_map_veto(event_id, match_id):
    body = _body()
    user_id = _acting_user(body)
    team_id = body.get("team_id")
    map_name = body.get("map_name")
    action = body.get("action", "ban")
    if user_id is None or not team_id or not map_name:
        return jsonify({"error": "user_id, team_id and map_name required"}), 400
    if action not in {"ban", "pick"}:
        return jsonify({"error": "action must be ban or pick"}), 400
    if not _ensure_captain(team_id, user_id):
        return jsonify({"error": "only team captains can veto maps"}), 403
    event = Event.query.filter_by(id=event_id, visibility=True).first_or_404()
    match = _open_match(event_id, match_id)
    if str(team_id) not in {str(match.team_a_id), str(match.team_b_id)}:
        return jsonify({"error": "team_id must be one of the match teams"}), 400
    pool = match.map_pool or event.map_pool or DEFAULT_VALORANT_MAP_POOL
    if map_name not in pool:
        return jsonify({"error": "map_name is not in the match map pool"}), 400
    existing = MapVetoAction.query.filter_by(match_id=match.id).order_by(MapVetoAction.action_order.asc()).all()
    if any(v.map_name == map_name for v in existing):
        return jsonify({"error": "map already vetoed or picked"}), 409
    db.session.add(MapVetoAction(
        event_id=event.id,
        match_id=match.id,
        team_id=team_id,
        actor_user_id=int(user_id),
        action=action,
        map_name=map_name,
        action_order=len(existing) + 1,
    ))
    remaining = [m for m in pool if m not in {v.map_name for v in existing} and m != map_name]
    if len(remaining) == 1:
        match.map_name = remaining[0]
        match.lobby_instructions = _build_lobby_instructions(event, match)
    db.session.commit()
    return jsonify(_match_payload(match)), 201
