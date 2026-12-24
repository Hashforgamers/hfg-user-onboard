"""Rules for entering a tournament hosted by a cafe or a verified esports organizer, shared by the app endpoints and the website.

One tournament row is locked for every change to its entries. hfg-dashboard takes the same lock when
staff add a walk-in or make the bracket, so the last place can never be given out twice.
"""
import os
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import func

from db.extensions import db
from models.event import Event
from models.registration import Registration
from models.team import Team
from models.teamMember import TeamMember
from models.tournamentMatch import TournamentMatch
from models.user import User
from services import organizer_tournaments

# Same as hfg-dashboard event_service.OVERRUN: brackets run late.
OVERRUN_HOURS = 12

# 'upcoming' | 'live' | 'completed' for events aliased ``e``.
FLAG_SQL = f"""
            CASE
                WHEN e.status IN ('completed', 'canceled') THEN 'completed'
                WHEN now() < e.start_at THEN 'upcoming'
                WHEN now() <= e.end_at + interval '{OVERRUN_HOURS} hours' THEN 'live'
                ELSE 'completed'
            END"""


class EntryError(Exception):
    def __init__(self, code, message, status=409, field=None):
        super().__init__(message)
        self.code, self.status, self.field = code, status, field

    def payload(self):
        out = {"error": self.code, "message": str(self)}
        if self.field:
            out["field"] = self.field
        return out


def now():
    return datetime.now(timezone.utc)


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def flag(event):
    if event.status in {"completed", "canceled"}:
        return "completed"
    if now() < aware(event.start_at):
        return "upcoming"
    return "live" if now() <= aware(event.end_at) + timedelta(hours=OVERRUN_HOURS) else "completed"


def auth_required():
    """The app and the website both send the player's token. EVENTS_REQUIRE_AUTH=false goes back to
    trusting user_id in the body, for a client that turns out not to."""
    return os.getenv("EVENTS_REQUIRE_AUTH", "true").strip().lower() not in {"0", "false", "no", "off"}


def active(event_id):
    return Registration.query.filter(Registration.event_id == event_id, Registration.status != "canceled")


def has_bracket(event_id):
    """The bracket is made or the groups are drawn: the list of teams is fixed."""
    return (db.session.query(TournamentMatch.id).filter_by(event_id=event_id).first() is not None
            or organizer_tournaments.has_stages(event_id))


def host(event):
    return "organizer" if event.organizer_id else "cafe"


def removed(event):
    return EntryError("entry_canceled", "The organizer did not accept this entry." if event.organizer_id
                      else "The cafe removed this entry. Ask at the counter.")


def closes_at(event):
    start, deadline = aware(event.start_at), aware(event.registration_deadline)
    return min(start, deadline) if deadline else start


def closed_reason(event, taken=None):
    """(code, message) when nobody can enter now, else None."""
    if event.status == "canceled":
        return "event_canceled", "This tournament was canceled."
    if event.status != "published" or not event.visibility:
        return "event_registration_not_open", "Registration is not open for this tournament."
    if event.organizer_id and not organizer_tournaments.is_verified(event.organizer_id):
        return "event_registration_not_open", "Registration is not open for this tournament."
    if now() >= closes_at(event):
        return "registration_closed", "Registration has closed."
    if event.capacity_team:
        if taken is None:
            taken = active(event.id).count()
        if taken >= event.capacity_team:
            return "team capacity reached", "All places are taken."
    return None


def require_open(event, skip_capacity=False):
    reason = closed_reason(event, taken=0 if skip_capacity else None)
    if reason:
        raise EntryError(*reason)
    if has_bracket(event.id):
        raise EntryError("registration_closed", "The teams are already drawn." if event.organizer_id else "The bracket is already made.")


def lock_event(event_id):
    event = Event.query.filter_by(id=event_id, visibility=True).populate_existing().with_for_update().first()
    if not event or event.status == "draft":
        raise EntryError("event_not_found", "Tournament not found.", 404)
    return event


def clean_name(value, limit=60):
    name = re.sub(r"\s+", " ", str(value or "")).strip()
    if not name:
        raise EntryError("name required", "Enter a name.", 400, "team_name")
    if len(name) > limit:
        raise EntryError("name_too_long", f"Use at most {limit} characters.", 400, "team_name")
    return name


def name_taken(event, name, team_id=None):
    query = Team.query.filter(Team.event_id == event.id, func.lower(Team.team_name) == name.lower())
    return db.session.query((query.filter(Team.id != team_id) if team_id else query).exists()).scalar()


def team_of(event_id, user_id):
    """The team this player is in, newest first when older data has several."""
    return (Team.query.join(TeamMember, TeamMember.team_id == Team.id)
            .filter(Team.event_id == event_id, TeamMember.user_id == int(user_id))
            .order_by(Team.created_at.desc()).first())


def registration_of(event_id, team_id):
    return (Registration.query.filter_by(event_id=event_id, team_id=team_id)
            .order_by((Registration.status == "canceled").asc(), Registration.created_at.desc()).first())


def role_of(team_id, user_id):
    return db.session.query(TeamMember.role).filter_by(team_id=team_id, user_id=int(user_id)).scalar()


def member_count(team_id):
    return db.session.query(func.count(TeamMember.user_id)).filter_by(team_id=team_id).scalar() or 0


def add_team(event, user_id, name, individual=None, guests=None):
    """The caller holds the event lock and has checked that entries are open."""
    solo = event.max_team_size == 1
    if individual and not solo:
        raise EntryError("event is not solo format", "This tournament is for teams.", 400)
    if name_taken(event, name):
        raise EntryError("team name already exists", "Another team already uses this name.", 409, "team_name")
    team = Team(event_id=event.id, team_name=name, created_by_user=int(user_id), is_individual=solo,
                guest_players=guests or [])
    db.session.add(team)
    db.session.flush()
    db.session.add(TeamMember(team_id=team.id, user_id=int(user_id), role="captain"))
    db.session.flush()
    return team


def join_team(event, team, user_id):
    if event.status in {"canceled", "completed"}:
        raise EntryError("registration_closed", "This tournament is over.")
    if team.is_individual or event.max_team_size == 1:
        raise EntryError("individual team cannot accept members", "This is a solo entry.", 400)
    current = team_of(event.id, user_id)
    if current:
        same = current.id == team.id
        raise EntryError("already joined" if same else "already_in_team",
                         "You are already in this team." if same else f"You are already in {current.team_name} for this tournament.")
    reg = registration_of(event.id, team.id)
    if reg and reg.status == "canceled":
        raise EntryError("entry_canceled", f"The {host(event)} removed this team.")
    guests = list(team.guest_players or [])
    size = member_count(team.id)
    if event.max_team_size and size >= event.max_team_size:
        raise EntryError(f"max team size {event.max_team_size} reached", "This team is full.", 400)
    if guests:
        # The captain may have typed this player's name already; they now take that seat.
        name = (db.session.query(User.name).filter(User.id == int(user_id)).scalar() or "").strip().lower()
        match = next((g for g in guests if g.strip().lower() == name), None)
        if match is None and size + len(guests) >= (event.max_team_size or 0):
            match = guests[-1]
        if match is not None:
            guests.remove(match)
            team.guest_players = guests
    db.session.add(TeamMember(team_id=team.id, user_id=int(user_id), role="member"))
    db.session.flush()


def register(event, team, contact=None):
    """The team's entry, made once. Returns (registration, created)."""
    contact = contact or {}
    reg = registration_of(event.id, team.id)
    if reg:
        if reg.status == "canceled":
            raise removed(event)
        return reg, False
    require_open(event)
    if event.capacity_player and not event.capacity_team:
        players = (db.session.query(func.count(TeamMember.user_id))
                   .join(Registration, Registration.team_id == TeamMember.team_id)
                   .filter(Registration.event_id == event.id, Registration.status != "canceled").scalar() or 0)
        if players + member_count(team.id) > event.capacity_player:
            raise EntryError("player capacity reached", "All places are taken.")
    fee = (event.registration_fee or 0) > 0
    phone = re.sub(r"\s+", " ", str(contact.get("contact_phone") or "")).strip()[:32] or None
    reg = Registration(
        event_id=event.id, team_id=team.id, source="online",
        contact_name=str(contact.get("contact_name") or "").strip()[:120] or None,
        contact_phone=phone,
        contact_email=str(contact.get("contact_email") or "").strip()[:120] or None,
        waiver_signed=bool(contact.get("waiver_signed", False)),
        payment_status="pending" if fee else "paid", status="pending" if fee or event.entry_approval else "confirmed")
    db.session.add(reg)
    db.session.flush()
    return reg, True


def leave(event, team, user_id):
    """Take one player out. The last one out withdraws the entry."""
    member = TeamMember.query.filter_by(team_id=team.id, user_id=int(user_id)).first()
    if not member:
        raise EntryError("not a member", "You are not in this team.", 404)
    if event.status in {"completed", "canceled"}:
        raise EntryError("event_over", "This tournament is over.")
    if has_bracket(event.id):
        raise EntryError("bracket_made", f"The bracket is already made. Tell the {host(event)} if you cannot play.")
    rest = (TeamMember.query.filter(TeamMember.team_id == team.id, TeamMember.user_id != int(user_id))
            .order_by(TeamMember.joined_at.asc()).all())
    reg = registration_of(event.id, team.id)
    if reg and reg.status == "canceled":
        raise EntryError("entry_canceled", f"The {host(event)} removed this entry.")
    if not rest:
        if reg and reg.payment_status == "paid" and (event.registration_fee or 0) > 0:
            raise EntryError("entry_paid", f"You have paid for this entry. Ask the {host(event)} to cancel it.")
        db.session.delete(team)  # its registration and members go with it
        return True
    db.session.delete(member)
    if member.role == "captain":
        rest[0].role = "captain"
        team.created_by_user = rest[0].user_id
    return False


def check_in(event, team):
    reg = registration_of(event.id, team.id)
    if not reg or reg.status == "canceled":
        raise EntryError("not_registered", "This team has not entered.", 404)
    if reg.checked_in_at:
        return reg
    if event.status in {"canceled", "completed"}:
        raise EntryError("event_over", "This tournament is over.")
    opens, closes = aware(event.check_in_starts_at), aware(event.check_in_ends_at)
    if not opens or now() < opens:
        raise EntryError("check_in_not_open", "Check-in is not open yet.")
    if closes and now() >= closes:
        raise EntryError("check_in_closed", "Check-in has closed. " + ("Tell the organizer." if event.organizer_id else "Go to the counter."))
    if reg.status != "confirmed":
        if event.organizer_id:
            raise EntryError("not_confirmed", "The organizer has not confirmed your entry yet.")
        raise EntryError("payment_pending", "Pay the entry fee at the cafe to check in.")
    reg.checked_in_at = now()
    return reg


def record_payment(reg, event, reference=None, amount=None, currency=None):
    """A verified gateway payment. Never moves an entry backwards, never counts one payment twice."""
    if amount is not None and round(float(amount) * 100) != round(float(event.registration_fee or 0) * 100):
        raise EntryError("amount_mismatch", "The payment does not match the entry fee.", 400)
    if currency and str(currency).upper() != str(event.currency or "INR").upper():
        raise EntryError("currency_mismatch", "The payment does not match the entry fee.", 400)
    if reference:
        other = Registration.query.filter(Registration.payment_reference == reference, Registration.id != reg.id).first()
        if other:
            raise EntryError("payment_already_used", "This payment belongs to another entry.")
        reg.payment_reference = reg.payment_reference or str(reference)[:80]
    reg.payment_status = "paid"
    if reg.status != "canceled":  # removed by the cafe: the money shows as paid so staff can refund it
        reg.status = "confirmed"
