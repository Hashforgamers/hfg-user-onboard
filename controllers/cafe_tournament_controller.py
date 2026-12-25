"""One-step entry to a tournament of a cafe or an esports organizer for a signed-in player (Hash website, and the app when it moves
off the older create-team-then-register calls). Everything is about the player in the token."""
from flask import Blueprint, g, jsonify, request
from sqlalchemy.exc import IntegrityError

from db.extensions import db
from models.contactInfo import ContactInfo
from models.event import Event
from models.team import Team
from models.teamMember import TeamMember
from models.user import User
from services import cafe_tournaments as rules, organizer_tournaments
from services.cafe_tournaments import EntryError
from services.security import auth_required_self

cafe_tournament_bp = Blueprint("cafe_tournaments", __name__, url_prefix="/api")


@cafe_tournament_bp.app_errorhandler(EntryError)
def entry_error(error):
    db.session.rollback()
    return jsonify(error.payload()), error.status


def _body():
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


def _commit(event_id, team_id=None):
    from controllers.event_participation_controller import _invalidate_participation_cache
    from controllers.event_public_controller import forget_event
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise EntryError("conflict", "That changed while you were entering. Try again.")
    _invalidate_participation_cache(event_id=event_id, team_id=team_id)
    forget_event(event_id)


def entry_payload(event, team, user_id):
    reg = rules.registration_of(event.id, team.id) if team else None
    if not team or not reg:
        return {"entered": False, "entry": None}
    members = (db.session.query(TeamMember, User).join(User, User.id == TeamMember.user_id)
               .filter(TeamMember.team_id == team.id).order_by(TeamMember.joined_at.asc()).all())
    role = next((m.role for m, _ in members if m.user_id == int(user_id)), None)
    fee = float(event.registration_fee or 0)
    opens, closes = rules.aware(event.check_in_starts_at), rules.aware(event.check_in_ends_at)
    checking_in = bool(opens and opens <= rules.now() and (not closes or rules.now() < closes)
                       and event.status not in {"canceled", "completed"})
    return {"entered": True, "entry": {
        "registration_id": str(reg.id), "team_id": str(team.id), "team_name": team.team_name,
        "is_individual": bool(team.is_individual), "role": role,
        "status": reg.status, "payment_status": reg.payment_status,
        "payment_due": fee if reg.payment_status != "paid" and reg.status != "canceled" else 0,
        "payment_mode": event.payment_mode,
        "checked_in_at": reg.checked_in_at.isoformat() if reg.checked_in_at else None,
        "can_check_in": checking_in and reg.status == "confirmed" and not reg.checked_in_at,
        "can_leave": not rules.has_bracket(event.id) and event.status not in {"canceled", "completed"} and reg.status != "canceled",
        "seed_number": reg.seed_number,
        "players": [{"user_id": u.id, "name": u.name or u.game_username or "Player", "role": m.role} for m, u in members],
        "guest_players": team.guest_players or [],
        "open_seats": max(0, (event.max_team_size or 1) - len(members)),
        **(organizer_tournaments.my_play(event, team, reg, role, user_id) if event.organizer_id else {}),
    }}


def _event(event_id):
    event = Event.query.filter_by(id=event_id, visibility=True).first()
    if not event or event.status == "draft":
        raise EntryError("event_not_found", "Tournament not found.", 404)
    return event


def _my_team(event):
    team = rules.team_of(event.id, g.auth_user_id)
    if not team:
        raise EntryError("not_registered", "You have not entered this tournament.", 404)
    return team


@cafe_tournament_bp.get("/events/<uuid:event_id>/entry")
@auth_required_self(decrypt_user=True)
def get_entry(event_id):
    event = _event(event_id)
    return jsonify(entry_payload(event, rules.team_of(event.id, g.auth_user_id), g.auth_user_id)), 200


@cafe_tournament_bp.post("/events/<uuid:event_id>/entry")
@auth_required_self(decrypt_user=True)
def enter(event_id):
    """Body: {team_name, players?: [names], contact_phone}. Solo: team_name is the name to show.
    Sending it again returns the entry that already exists."""
    body = _body()
    event = rules.lock_event(event_id)
    team = rules.team_of(event.id, g.auth_user_id)
    created = False
    reg = rules.registration_of(event.id, team.id) if team else None
    if reg and reg.status == "canceled":
        raise rules.removed(event)
    if not reg:
        rules.require_open(event)
        digits = "".join(ch for ch in str(body.get("contact_phone") or "") if ch.isdigit())
        if not 10 <= len(digits) <= 15:
            raise EntryError("invalid_phone", f"Enter a phone number the {rules.host(event)} can call.", 400, "contact_phone")
        if not team:
            guests = body.get("players") or []
            if not isinstance(guests, list):
                raise EntryError("invalid_players", "Players must be a list of names.", 400, "players")
            guests = [rules.clean_name(n) for n in guests if str(n or "").strip()]
            if len(guests) + 1 > (event.max_team_size or 1):
                raise EntryError("invalid_players", f"A team can have at most {event.max_team_size} players.", 400, "players")
            team = rules.add_team(event, g.auth_user_id, rules.clean_name(body.get("team_name")), guests=guests)
        name = db.session.query(User.name).filter(User.id == g.auth_user_id).scalar()
        email = db.session.query(ContactInfo.email).filter_by(parent_id=g.auth_user_id, parent_type="user").scalar() if event.organizer_id else None
        reg, _ = rules.register(event, team, {"contact_name": body.get("contact_name") or name, "contact_phone": body.get("contact_phone"),
                                              "contact_email": email})
        created = True
    _commit(event.id, team.id)
    if created and event.organizer_id:
        organizer_tournaments.send_entry(event, team, reg)
    return jsonify(entry_payload(event, team, g.auth_user_id)), 201 if created else 200


@cafe_tournament_bp.delete("/events/<uuid:event_id>/entry")
@auth_required_self(decrypt_user=True)
def leave(event_id):
    event = rules.lock_event(event_id)
    team = _my_team(event)
    team_id = team.id
    withdrawn = rules.leave(event, team, g.auth_user_id)
    _commit(event.id, team_id)
    return jsonify({"ok": True, "withdrawn": withdrawn}), 200


@cafe_tournament_bp.post("/events/<uuid:event_id>/entry/check-in")
@auth_required_self(decrypt_user=True)
def check_in(event_id):
    event = rules.lock_event(event_id)
    team = _my_team(event)
    rules.check_in(event, team)
    _commit(event.id, team.id)
    return jsonify(entry_payload(event, team, g.auth_user_id)), 200


@cafe_tournament_bp.post("/events/<uuid:event_id>/entry/join")
@auth_required_self(decrypt_user=True)
def join(event_id):
    """Body: {team_id} from the captain's invite link."""
    event = rules.lock_event(event_id)
    try:
        team = Team.query.filter_by(id=_body().get("team_id"), event_id=event.id).first()
    except Exception:
        team = None
    if not team:
        raise EntryError("team_not_found", "This team is no longer in the tournament.", 404)
    rules.join_team(event, team, g.auth_user_id)
    _commit(event.id, team.id)
    return jsonify(entry_payload(event, team, g.auth_user_id)), 201


@cafe_tournament_bp.post("/events/<uuid:event_id>/entry/prize-received")
@auth_required_self(decrypt_user=True)
def prize_received(event_id):
    """The captain of a winning team confirms that the organizer's prize arrived."""
    event = _event(event_id)
    team = _my_team(event)
    if rules.role_of(team.id, g.auth_user_id) != "captain":
        raise EntryError("not_captain", "Only the captain can confirm the prize.", 403)
    if not event.organizer_id or not organizer_tournaments.confirm_prize(event.id, team.id):
        raise EntryError("prize_not_paid", "The organizer has not marked this prize as paid yet.")
    _commit(event.id, team.id)
    return jsonify(entry_payload(event, team, g.auth_user_id)), 200


@cafe_tournament_bp.get("/organizers")
def list_organizers():
    return jsonify(organizer_tournaments.profiles()), 200


@cafe_tournament_bp.get("/organizers/<slug>")
def get_organizer(slug):
    found = organizer_tournaments.profiles(slug)
    if not found:
        raise EntryError("organizer_not_found", "This organizer is not on Hash.", 404)
    return jsonify(found[0]), 200


@cafe_tournament_bp.get("/me/tournaments")
@auth_required_self(decrypt_user=True)
def my_tournaments():
    """Cafe tournaments this player entered: the next ones first, then the latest finished ones.
    ?include=organizer adds those of esports organizers, for clients that can show them."""
    from controllers.event_public_controller import cafe_names
    everything = request.args.get("include") == "organizer"
    rows = (db.session.query(Event, Team).join(Team, Team.event_id == Event.id)
            .join(TeamMember, TeamMember.team_id == Team.id)
            .filter(TeamMember.user_id == g.auth_user_id, Event.visibility.is_(True), Event.status != "draft",
                    True if everything else Event.organizer_id.is_(None))
            .order_by(Event.start_at.desc()).limit(50).all())
    names = cafe_names({event.vendor_id for event, _ in rows})
    organizers = organizer_tournaments.names({event.organizer_id for event, _ in rows})
    out = []
    for event, team in rows:
        reg = rules.registration_of(event.id, team.id)
        if not reg:
            continue
        out.append({"id": str(event.id), "title": event.title, "game": event.game, "flag": rules.flag(event),
                    "canceled": event.status == "canceled", "start_at": event.start_at.isoformat(),
                    "source": "organizer" if event.organizer_id else "cafe", "vendor_id": event.vendor_id,
                    "hosted_by": organizers.get(event.organizer_id) if event.organizer_id else names.get(event.vendor_id),
                    "team_name": team.team_name, "status": reg.status, "payment_status": reg.payment_status,
                    "payment_due": float(event.registration_fee or 0) if reg.payment_status != "paid" else 0,
                    "checked_in_at": reg.checked_in_at.isoformat() if reg.checked_in_at else None})
    coming = [t for t in out if t["flag"] != "completed"]
    return jsonify(sorted(coming, key=lambda t: t["start_at"]) + [t for t in out if t["flag"] == "completed"]), 200
