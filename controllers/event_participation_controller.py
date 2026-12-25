from flask import Blueprint, request, jsonify
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from datetime import datetime
from zoneinfo import ZoneInfo
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import os
import time
import uuid
from types import SimpleNamespace
from db.extensions import db
from models.event import Event
from models.team import Team
from models.teamMember import TeamMember
from models.teamInvite import TeamInvite
from models.registration import Registration
from models.notification import Notification
from models.fcmToken import FCMToken
from models.user import User
from models.communityTournament import (
    CommunityTournament,
    CommunityTournamentRegistration,
    CommunityTournamentRegistrationStatus,
    CommunityTournamentStatus,
)
from models.communityTournamentOperations import CommunityPaymentAttempt
from services.community_tournament_service import (
    CommunityConflictError,
    CommunityValidationError,
    create_community_payment_attempt,
    enqueue_community_payment_webhook,
    process_pending_community_payment_webhooks,
    record_community_registration_payment,
    register_for_tournament,
    settle_community_registration_payment,
)
from services.payment_service import (
    create_payment_intent,
    verified_webhook_payment_details,
    verify_payment_success,
    verify_tournament_payment,
    verify_webhook,
)
from services.firebase_service import send_notification
from controllers.event_public_controller import _optional_request_user_id, cafe_names, forget_event
from services import cafe_tournaments as rules
from services.cafe_tournaments import EntryError


event_participation_bp = Blueprint("event_participation", __name__, url_prefix="/api")
logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")
_PUSH_EXECUTOR = ThreadPoolExecutor(max_workers=int(os.getenv("FCM_PUSH_WORKERS", "16")))
_EVENT_PARTICIPATION_CACHE = {}
_EVENT_PARTICIPATION_CACHE_MAX_SIZE = 5000


def _uuid_or_none(value):
    try:
        return uuid.UUID(str(value)) if value else None
    except (TypeError, ValueError, AttributeError):
        return None


def _acting_user(body, key="user_id"):
    """The player making the change. A signed-in player can only act as themselves."""
    raw = body.get(key)
    try:
        claimed = int(raw) if raw is not None else None
    except (TypeError, ValueError):
        raise EntryError(f"{key} must be an integer", "Sign in again and retry.", 400)
    signed_in = _optional_request_user_id()
    if signed_in is None:
        if rules.auth_required():
            raise EntryError("sign_in_required", "Sign in to continue.", 401)
        return claimed
    if claimed is not None and claimed != signed_in:
        raise EntryError("user_mismatch", "You can only do this for your own account.", 403)
    return signed_in


def _commit(event_id, team_id=None):
    db.session.commit()
    _invalidate_participation_cache(event_id=event_id, team_id=team_id)
    forget_event(event_id)


def _apply_cafe_webhook(reg, status, details):
    """Only a captured payment for the right amount confirms, and nothing undoes a payment: Razorpay
    also reports failed first attempts and other events for the same order, in any order."""
    event = Event.query.filter_by(id=reg.event_id).with_for_update().first()
    db.session.refresh(reg, with_for_update=True)
    if status == "succeeded":
        try:
            rules.record_payment(reg, event, details.get("payment_id"), details.get("amount"), details.get("currency"))
        except EntryError as exc:
            db.session.rollback()
            logger.error("cafe webhook not applied registration_id=%s reason=%s", reg.id, exc.code)
            return
    elif reg.payment_status == "pending" and details.get("event_type") == "payment.failed":
        reg.payment_status = "failed"
    _commit(reg.event_id, reg.team_id)


def _verify_cafe_payment(reg, body):
    event = Event.query.filter_by(id=reg.event_id).with_for_update().first()
    team = Team.query.filter_by(id=reg.team_id).first()
    db.session.refresh(reg, with_for_update=True)
    if reg.payment_status != "paid":
        try:
            # The current app pays an order made for the player before the entry exists; the website and
            # newer clients pay the order made for the entry. Both are checked against Razorpay.
            details = verify_tournament_payment(body, event.registration_fee, event.currency or "INR",
                                                expected_registration_id=reg.id, expected_user_id=team.created_by_user)
            rules.record_payment(reg, event, details.get("payment_id"), details.get("amount"), details.get("currency"))
        except (ValueError, EntryError) as exc:
            db.session.rollback()
            logger.warning("cafe payment verify failed registration_id=%s error=%s", reg.id, exc)
            return jsonify({"error": "payment verification failed", "message": str(exc)}), 400
        except Exception:
            db.session.rollback()
            logger.exception("cafe payment verify unavailable registration_id=%s", reg.id)
            return jsonify({"error": "payment verification unavailable"}), 503
        _commit(reg.event_id, reg.team_id)
    return jsonify({
        "success": True, "ok": True, "registration_id": str(reg.id), "team_id": str(reg.team_id),
        "payment_status": reg.payment_status, "status": reg.status, "source": "cafe",
    }), 200


def _payment_reference(body):
    return (
        body.get("payment_reference")
        or body.get("razorpay_payment_id")
        or body.get("payment_id")
        or body.get("transaction_id")
    )


def _iso(value):
    return value.isoformat() if value is not None and hasattr(value, "isoformat") else value


def _legacy_community_tournament_payload(tournament):
    end_at = tournament.tournament_end_at or tournament.tournament_start_at
    return {
        "id": str(tournament.id),
        "source": "community",
        "host_user_id": int(tournament.host_user_id),
        "title": tournament.title,
        "description": tournament.description,
        "status": tournament.status,
        "flag": "completed" if tournament.status == CommunityTournamentStatus.COMPLETED else _event_flag(tournament.tournament_start_at, end_at),
        "start_at": _iso(tournament.tournament_start_at),
        "end_at": _iso(end_at),
        "registration_deadline": _iso(tournament.registration_end_at),
        "registration_fee": float(tournament.entry_fee or 0),
        "currency": tournament.currency,
        "game": tournament.game,
        "format": tournament.tournament_type,
        "team_mode": tournament.team_mode,
        "team_size": 1 if tournament.team_mode == "solo" else None,
        "prize_pool": float(tournament.prize_pool or 0),
        "match_rules": tournament.rules,
        "banner_image_url": tournament.banner_url,
        "capacity_player": int(tournament.max_players or 0),
        "registered_players_count": int(tournament.registered_players_count or 0),
    }


def row_event(row):
    return SimpleNamespace(status=row["event_status"], start_at=row["start_at"], end_at=row["end_at"])


def _legacy_cafe_tournament_payload(row):
    return {
        "id": str(row["event_id"]),
        "source": "cafe",
        "vendor_id": row["vendor_id"],
        "title": row["event_title"],
        "description": row["event_description"],
        "status": row["event_status"],
        "flag": rules.flag(row_event(row)),
        "start_at": _iso(row["start_at"]),
        "end_at": _iso(row["end_at"]),
        "registration_deadline": _iso(row["registration_deadline"]),
        "registration_fee": float(row["registration_fee"] or 0),
        "currency": row["currency"],
        "game": row["game"],
        "format": row["format"],
        "team_size": row["team_size"],
        "prize_pool": float(row["prize_pool"] or 0),
        "match_rules": row["match_rules"],
        "region": row["region"],
        "server": row["server"],
        "map_pool": row["map_pool"] or [],
        "veto_mode": row["veto_mode"],
        "banner_image_url": row["banner_image_url"],
        "capacity_team": row["capacity_team"],
        "capacity_player": row["capacity_player"],
    }


def _event_flag(start_at, end_at):
    """Community tournaments. Cafe tournaments use rules.flag, which knows about late finishes."""
    now = datetime.now(IST)
    start = start_at.astimezone(IST) if start_at.tzinfo else start_at.replace(tzinfo=IST)
    end = end_at.astimezone(IST) if end_at.tzinfo else end_at.replace(tzinfo=IST)

    if now < start:
        return "upcoming"
    if start <= now <= end:
        return "live"
    return "completed"

# Helpers: no JWT, read user_id from body
def _body():
    return request.get_json(silent=True) or {}


def _short(value, keep=8):
    value = str(value or "")
    if not value:
        return ""
    if len(value) <= keep * 2:
        return value
    return f"{value[:keep]}...{value[-keep:]}"


def _send_notifications_batch(tokens, title, message, data):
    for token in tokens:
        send_notification(
            token=token,
            title=title,
            body=message,
            data=data,
        )


def _dispatch_push_async(tokens, title, message, data):
    if not tokens:
        return
    try:
        _PUSH_EXECUTOR.submit(_send_notifications_batch, tokens, title, message, data)
    except Exception:
        # Never fail request path if async dispatch cannot be queued.
        pass


def _invalidate_participation_cache(event_id=None, team_id=None):
    if event_id is None and team_id is None:
        _EVENT_PARTICIPATION_CACHE.clear()
        return
    prefixes = []
    if event_id and team_id:
        prefixes.append(f"members:{event_id}:{team_id}")
    if event_id:
        prefixes.append(f"user-tournaments:")
        prefixes.append(f"user-teams:")
    for key in list(_EVENT_PARTICIPATION_CACHE.keys()):
        if any(key.startswith(prefix) for prefix in prefixes):
            _EVENT_PARTICIPATION_CACHE.pop(key, None)


def _push_notification_for_user(user_id, title, message, data):
    tokens = [r[0] for r in db.session.query(FCMToken.token).filter(FCMToken.user_id == int(user_id)).all() if r and r[0]]
    _dispatch_push_async(tokens, title, message, data)


def _legacy_community_registration_response(tournament_id, body):
    """Keep legacy team/register clients working for community solo tournaments."""
    tournament = CommunityTournament.query.filter_by(id=tournament_id, visibility=True).first()
    if not tournament:
        return None

    user_id = body.get("user_id")
    if user_id is None:
        return jsonify({"error": "user_id required"}), 400
    if tournament.team_mode != "solo":
        return jsonify({
            "error": "community_team_registration_required",
            "message": "This community tournament must use the community registration flow.",
            "source": "community",
            "tournament_id": str(tournament.id),
        }), 409

    registration = CommunityTournamentRegistration.query.filter_by(
        tournament_id=tournament.id,
        user_id=int(user_id),
    ).first()
    if registration and registration.status not in {
        CommunityTournamentRegistrationStatus.CANCELLED,
        CommunityTournamentRegistrationStatus.REFUNDED,
    }:
        return jsonify({
            "team_id": str(registration.id),
            "name": body.get("name") or "Solo entry",
            "source": "community",
            "registration_id": str(registration.id),
            "registration": registration.to_dict(),
            "already_registered": True,
        }), 200

    try:
        registration = register_for_tournament(
            int(user_id),
            tournament.id,
            payment_reference=body.get("payment_reference"),
            invite_code=body.get("invite_code"),
        )
    except (CommunityConflictError, CommunityValidationError) as exc:
        return jsonify({
            "error": "community_registration_unavailable",
            "message": str(exc),
            "source": "community",
            "tournament_id": str(tournament.id),
        }), 409

    return jsonify({
        "team_id": str(registration.id),
        "name": body.get("name") or "Solo entry",
        "source": "community",
        "registration_id": str(registration.id),
        "registration": registration.to_dict(),
        "already_registered": False,
    }), 201


def _legacy_community_registrations(user_id, event_id=None):
    query = (
        db.session.query(CommunityTournamentRegistration, CommunityTournament, User)
        .join(CommunityTournament, CommunityTournament.id == CommunityTournamentRegistration.tournament_id)
        .join(User, User.id == CommunityTournamentRegistration.user_id)
        .filter(
            CommunityTournamentRegistration.user_id == int(user_id),
            CommunityTournamentRegistration.status.in_({
                CommunityTournamentRegistrationStatus.PENDING_PAYMENT,
                CommunityTournamentRegistrationStatus.CONFIRMED,
            }),
            CommunityTournament.visibility.is_(True),
            CommunityTournament.status != CommunityTournamentStatus.CANCELLED,
        )
    )
    if event_id:
        query = query.filter(CommunityTournament.id == event_id)
    return query.order_by(CommunityTournament.tournament_start_at.asc(), CommunityTournamentRegistration.created_at.asc()).all()

@event_participation_bp.post("/events/<uuid:event_id>/teams")
def create_team(event_id):
    body = _body()
    uid = _acting_user(body)
    if uid is None:
        return jsonify({"error": "user_id required"}), 400
    if not Event.query.filter_by(id=event_id, visibility=True).first():
        community_response = _legacy_community_registration_response(event_id, {**body, "user_id": uid})
        if community_response:
            return community_response
        return jsonify({"error": "event_not_found", "event_id": str(event_id)}), 404
    if not body.get("name"):
        return jsonify({"error": "name required"}), 400
    e = rules.lock_event(event_id)
    name = rules.clean_name(body["name"], 120)
    current = rules.team_of(e.id, uid)
    if current:
        # The app sends this again when registration or payment failed half way.
        if rules.role_of(current.id, uid) == "captain" and current.team_name.lower() == name.lower():
            return jsonify({"team_id": str(current.id), "name": current.team_name, "already_created": True}), 200
        return jsonify({"error": "already_in_team", "message": f"You are already in {current.team_name} for this tournament.",
                        "team_id": str(current.id)}), 409
    rules.require_open(e)
    t = rules.add_team(e, uid, name, individual=bool(body.get("is_individual", False)))
    try:
        _commit(e.id, t.id)
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "team name already exists"}), 409
    return jsonify({"team_id": str(t.id), "name": t.team_name}), 201


@event_participation_bp.patch("/events/<uuid:event_id>/teams/<uuid:team_id>")
def rename_team(event_id, team_id):
    """Captain only. Body: { "name": "New name" }"""
    body = _body()
    uid = _acting_user(body)
    if uid is None:
        return jsonify({"error": "user_id required"}), 400
    e = rules.lock_event(event_id)
    t = Team.query.filter_by(id=team_id, event_id=e.id).first_or_404()
    if rules.role_of(t.id, uid) != "captain":
        return jsonify({"error": "only captain can rename the team"}), 403
    if e.status in {"completed", "canceled"}:
        return jsonify({"error": "event_over", "message": "This tournament is over."}), 409
    name = rules.clean_name(body.get("name"), 120)
    if rules.name_taken(e, name, t.id):
        return jsonify({"error": "team name already exists"}), 409
    t.team_name = name
    _commit(e.id, t.id)
    return jsonify({"ok": True, "team_id": str(t.id), "name": t.team_name, "team_name": t.team_name}), 200


@event_participation_bp.post("/events/<uuid:event_id>/teams/<uuid:team_id>/join")
def join_team(event_id, team_id):
    body = _body()
    uid = _acting_user(body)
    if uid is None:
        return jsonify({"error": "user_id required"}), 400

    e = rules.lock_event(event_id)
    t = Team.query.filter_by(id=team_id, event_id=e.id).first_or_404()
    rules.join_team(e, t, uid)

    # Persist notification in backend first (source of truth), then send FCM.
    notification = None
    recipient_user_id = int(t.created_by_user) if t.created_by_user is not None else None
    if recipient_user_id and recipient_user_id != int(uid):
        joiner_name = db.session.query(User.name).filter(User.id == int(uid)).scalar() or "A user"
        notification = Notification(
            user_id=recipient_user_id,
            type="team_invite",
            reference_id=str(t.id),
            title="Team Invite Update",
            message=f"{joiner_name} joined your team {t.team_name}",
            is_read=False,
        )
        db.session.add(notification)

    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify({"error": "already joined"}), 409
    _invalidate_participation_cache(event_id=e.id, team_id=t.id)
    forget_event(e.id)

    if notification is not None:
        tokens = [r[0] for r in db.session.query(FCMToken.token).filter(FCMToken.user_id == notification.user_id).all() if r and r[0]]
        payload = {
            "type": "new_notification",
            "notification_id": str(notification.id),
            "reference_id": str(t.id),
            "event_id": str(e.id),
        }
        _dispatch_push_async(tokens, notification.title, notification.message, payload)

    return jsonify({
        "ok": True,
        "team_id": str(t.id),
        "team_name": t.team_name
    }), 201


@event_participation_bp.post("/events/<uuid:event_id>/teams/<uuid:team_id>/invite")
def invite_user_to_team(event_id, team_id):
    body = _body()
    inviter_user_id = _acting_user(body, "inviter_user_id")
    invited_user_id = body.get("invited_user_id")

    if inviter_user_id is None or invited_user_id is None:
        return jsonify({"error": "inviter_user_id and invited_user_id required"}), 400
    inviter_user_id = int(inviter_user_id)
    invited_user_id = int(invited_user_id)
    if inviter_user_id == invited_user_id:
        return jsonify({"error": "cannot invite yourself"}), 400

    e = Event.query.filter_by(id=event_id, visibility=True).first_or_404()
    t = Team.query.filter_by(id=team_id, event_id=e.id).with_for_update().first_or_404()

    if t.is_individual or e.max_team_size == 1:
        return jsonify({"error": "individual team cannot accept invitations"}), 400

    inviter_member = TeamMember.query.filter_by(team_id=team_id, user_id=inviter_user_id).first()
    if not inviter_member:
        return jsonify({"error": "only team members can invite"}), 403

    invited_user_exists = db.session.query(User.id).filter(User.id == invited_user_id).scalar() is not None
    if not invited_user_exists:
        return jsonify({"error": "invited user not found"}), 404

    already_member = TeamMember.query.filter_by(team_id=team_id, user_id=invited_user_id).first() is not None
    if already_member:
        return jsonify({"error": "user is already a team member"}), 409

    pending_invite = TeamInvite.query.filter_by(
        event_id=e.id,
        team_id=t.id,
        invited_user_id=invited_user_id,
        status="pending",
    ).first()
    if pending_invite:
        return jsonify({"error": "pending invite already exists", "invite_id": str(pending_invite.id)}), 409

    inviter_name = db.session.query(User.name).filter(User.id == inviter_user_id).scalar() or "A teammate"
    invite = TeamInvite(
        event_id=e.id,
        team_id=t.id,
        inviter_user_id=inviter_user_id,
        invited_user_id=invited_user_id,
        status="pending",
    )
    db.session.add(invite)
    db.session.flush()

    notification = Notification(
        user_id=invited_user_id,
        type="team_invite",
        reference_id=str(t.id),
        title="Team Invite",
        message=f"{inviter_name} invited you to join {t.team_name}",
        is_read=False,
    )
    db.session.add(notification)
    db.session.commit()

    _push_notification_for_user(
        user_id=invited_user_id,
        title=notification.title,
        message=notification.message,
        data={
            "type": "new_notification",
            "notification_id": str(notification.id),
            "reference_id": str(t.id),
            "event_id": str(e.id),
            "invite_id": str(invite.id),
            "invite_status": "pending",
        },
    )

    return jsonify({
        "ok": True,
        "invite": invite.to_dict(),
    }), 201


@event_participation_bp.post("/events/<uuid:event_id>/teams/<uuid:team_id>/invites/<uuid:invite_id>/respond")
def respond_team_invite(event_id, team_id, invite_id):
    body = _body()
    user_id = _acting_user(body)
    action = (body.get("action") or "").strip().lower()

    if user_id is None or action not in {"accept", "reject"}:
        return jsonify({"error": "user_id and valid action(accept|reject) required"}), 400
    user_id = int(user_id)

    e = rules.lock_event(event_id)
    t = Team.query.filter_by(id=team_id, event_id=e.id).with_for_update().first_or_404()

    invite = TeamInvite.query.filter_by(
        id=invite_id,
        event_id=e.id,
        team_id=t.id,
    ).with_for_update().first_or_404()

    if invite.invited_user_id != user_id:
        return jsonify({"error": "only invited user can respond"}), 403
    if invite.status != "pending":
        return jsonify({"error": f"invite already {invite.status}"}), 409

    invite.responded_at = datetime.now(IST)
    invitee_name = db.session.query(User.name).filter(User.id == invite.invited_user_id).scalar() or "User"

    if action == "accept":
        if not TeamMember.query.filter_by(team_id=team_id, user_id=user_id).first():
            rules.join_team(e, t, user_id)
        invite.status = "accepted"

        inviter_notification = Notification(
            user_id=invite.inviter_user_id,
            type="team_invite_accepted",
            reference_id=str(t.id),
            title="Invite Accepted",
            message=f"{invitee_name} accepted your invite to {t.team_name}",
            is_read=False,
        )
        db.session.add(inviter_notification)
        _commit(e.id, t.id)

        _push_notification_for_user(
            user_id=invite.inviter_user_id,
            title=inviter_notification.title,
            message=inviter_notification.message,
            data={
                "type": "new_notification",
                "notification_id": str(inviter_notification.id),
                "reference_id": str(t.id),
                "event_id": str(e.id),
                "invite_id": str(invite.id),
                "invite_status": "accepted",
            },
        )

        return jsonify({
            "ok": True,
            "invite": invite.to_dict(),
            "team_id": str(t.id),
            "team_name": t.team_name,
            "joined": True,
        }), 200

    invite.status = "rejected"
    inviter_notification = Notification(
        user_id=invite.inviter_user_id,
        type="team_invite_rejected",
        reference_id=str(t.id),
        title="Invite Rejected",
        message=f"{invitee_name} rejected your invite to {t.team_name}",
        is_read=False,
    )
    db.session.add(inviter_notification)
    db.session.commit()
    _invalidate_participation_cache(event_id=e.id, team_id=t.id)

    _push_notification_for_user(
        user_id=invite.inviter_user_id,
        title=inviter_notification.title,
        message=inviter_notification.message,
        data={
            "type": "new_notification",
            "notification_id": str(inviter_notification.id),
            "reference_id": str(t.id),
            "event_id": str(e.id),
            "invite_id": str(invite.id),
            "invite_status": "rejected",
        },
    )

    return jsonify({
        "ok": True,
        "invite": invite.to_dict(),
        "joined": False,
    }), 200


@event_participation_bp.delete("/events/<uuid:event_id>/teams/<uuid:team_id>/leave")
def leave_team(event_id, team_id):
    body = _body()
    uid = _acting_user(body)
    if uid is None:
        return jsonify({"error": "user_id required"}), 400

    e = rules.lock_event(event_id)
    t = Team.query.filter_by(id=team_id, event_id=e.id).first()
    if not t:
        return jsonify({"error": "not a member"}), 404
    rules.leave(e, t, uid)
    _commit(event_id, team_id)

    return jsonify({"ok": True}), 200


@event_participation_bp.delete("/events/<uuid:event_id>/teams/<uuid:team_id>/members/<int:target_user_id>/force-remove")
def force_remove_team_member(event_id, team_id, target_user_id):
    """
    Captain-only member removal endpoint.
    Body:
      { "user_id": <captain_user_id> }
    """
    body = _body()
    requester_user_id = _acting_user(body)
    if requester_user_id is None:
        return jsonify({"error": "user_id required"}), 400

    try:
        requester_user_id = int(requester_user_id)
    except (TypeError, ValueError):
        return jsonify({"error": "user_id must be an integer"}), 400

    if requester_user_id == int(target_user_id):
        return jsonify({"error": "captain cannot remove self using force-remove. use leave endpoint"}), 400

    auth_row = db.session.execute(text("""
        SELECT
            EXISTS(
                SELECT 1
                FROM teams t
                JOIN events e ON e.id = t.event_id
                WHERE t.id = :team_id
                  AND e.id = :event_id
                  AND e.visibility = true
            ) AS team_exists,
            (
                SELECT tm.role
                FROM team_members tm
                WHERE tm.team_id = :team_id AND tm.user_id = :requester_user_id
                LIMIT 1
            ) AS requester_role
    """), {
        "team_id": str(team_id),
        "event_id": str(event_id),
        "requester_user_id": requester_user_id,
    }).mappings().first()

    if not auth_row or not auth_row["team_exists"]:
        return jsonify({"message": "Not Found"}), 404
    if not auth_row["requester_role"]:
        return jsonify({"error": "only team members can perform this action"}), 403
    if auth_row["requester_role"] != "captain":
        return jsonify({"error": "only captain can force remove members"}), 403

    deleted_row = db.session.execute(text("""
        DELETE FROM team_members tm
        USING teams t, events e
        WHERE tm.team_id = t.id
          AND t.id = :team_id
          AND t.event_id = e.id
          AND e.id = :event_id
          AND e.visibility = true
          AND tm.user_id = :target_user_id
          AND tm.role <> 'captain'
        RETURNING tm.user_id
    """), {
        "team_id": str(team_id),
        "event_id": str(event_id),
        "target_user_id": int(target_user_id),
    }).mappings().first()

    if not deleted_row:
        target_row = db.session.execute(text("""
            SELECT tm.role
            FROM team_members tm
            WHERE tm.team_id = :team_id
              AND tm.user_id = :target_user_id
            LIMIT 1
        """), {
            "team_id": str(team_id),
            "target_user_id": int(target_user_id),
        }).mappings().first()
        if not target_row:
            return jsonify({"error": "target user is not a team member"}), 404
        if target_row["role"] == "captain":
            return jsonify({"error": "cannot force remove captain"}), 400
        return jsonify({"error": "unable to remove member"}), 409

    db.session.commit()
    _invalidate_participation_cache(event_id=event_id, team_id=team_id)

    return jsonify({
        "ok": True,
        "message": "member removed successfully",
        "removed_user_id": int(deleted_row["user_id"])
    }), 200


@event_participation_bp.post("/events/<uuid:event_id>/register")
def register_team(event_id):
    body = _body()
    uid = _acting_user(body)
    team_id = _uuid_or_none(body.get("team_id"))
    if uid is None or not team_id:
        return jsonify({"error": "user_id and team_id required"}), 400

    if not Event.query.filter_by(id=event_id, visibility=True).first():
        community_response = _legacy_community_registration_response(event_id, {**body, "user_id": uid})
        if community_response:
            return community_response
        return jsonify({"error": "event_not_found", "event_id": str(event_id)}), 404
    e = rules.lock_event(event_id)
    t = Team.query.filter_by(id=team_id, event_id=e.id).first_or_404()
    if not rules.role_of(t.id, uid):
        return jsonify({"error": "only team member can register"}), 403

    # Sending it again returns the same entry, so a retry never makes a second one.
    reg, created = rules.register(e, t, body)
    _commit(e.id, t.id)
    payload = {
        "registration_id": str(reg.id),
        "team_id": str(t.id),
        "team_name": t.team_name,
        "status": reg.status,
        "payment_status": reg.payment_status,
        "payment_required": False,
        "already_registered": not created,
    }
    fee = float(e.registration_fee or 0)
    if fee <= 0 or reg.payment_status == "paid":
        return jsonify(payload), 201 if created else 200
    if e.payment_mode in {"at_cafe", "organizer"}:  # the host collects it; Hash takes no payment
        payload.update(pay_at_cafe=e.payment_mode == "at_cafe", amount_due=fee, currency=e.currency or "INR")
        return jsonify(payload), 201 if created else 200
    try:
        intent = create_payment_intent(
            amount=fee,
            currency=e.currency or "INR",
            metadata={"event_id": str(e.id), "registration_id": str(reg.id), "team_id": str(t.id), "user_id": uid},
        )
    except Exception:
        logger.exception("cafe tournament payment order failed registration_id=%s", reg.id)
        return jsonify({**payload, "payment_required": True, "payment": None,
                        "error": "payment_intent_unavailable",
                        "message": "You are entered, but the payment could not start. Try again."}), 503
    payload.update(payment_required=True, payment=intent)
    return jsonify(payload), 201 if created else 200


@event_participation_bp.post("/payments/intent")
def make_payment_intent():
    body = _body()
    metadata = body.get("metadata", {})
    if not isinstance(metadata, dict):
        return jsonify({"error": "metadata must be an object"}), 400

    # Existing community clients already provide registration_id in metadata.
    # Ignore their amount/currency and derive both from the locked registration.
    community_registration_id = metadata.get("registration_id") or body.get("registration_id")
    community_registration_uuid = _uuid_or_none(community_registration_id)
    if community_registration_uuid:
        registration = CommunityTournamentRegistration.query.filter_by(id=community_registration_uuid).first()
        if registration:
            try:
                return jsonify(create_community_payment_attempt(registration.id)), 201
            except (CommunityValidationError, CommunityConflictError) as exc:
                return jsonify({"error": "payment_intent_unavailable", "message": str(exc)}), 409
            except Exception:
                return jsonify({"error": "payment_intent_unavailable"}), 503

    # The legacy cafe path retains this endpoint, but it too must derive price
    # from a server-owned registration instead of accepting a client amount.
    registration_id = metadata.get("registration_id") or body.get("registration_id")
    cafe_registration_id = _uuid_or_none(registration_id)
    cafe_registration = Registration.query.filter_by(id=cafe_registration_id).first() if cafe_registration_id else None
    if not cafe_registration:
        return jsonify({"error": "registration_id required"}), 400
    event = Event.query.filter_by(id=cafe_registration.event_id).first()
    if not event or float(event.registration_fee or 0) <= 0:
        return jsonify({"error": "payment is not required for this registration"}), 409
    if cafe_registration.payment_status == "paid" or cafe_registration.status == "canceled":
        return jsonify({"error": "payment is not required for this registration"}), 409
    if event.payment_mode == "organizer":
        return jsonify({"error": "pay_to_organizer", "message": "Pay the entry fee to the organizer."}), 409
    if event.payment_mode == "at_cafe":
        return jsonify({"error": "pay_at_cafe", "message": "Pay the entry fee at the cafe."}), 409
    trusted_metadata = {
        "event_id": str(event.id),
        "registration_id": str(cafe_registration.id),
        "team_id": str(cafe_registration.team_id),
    }
    return jsonify(create_payment_intent(
        amount=float(event.registration_fee),
        currency=event.currency or "INR",
        metadata=trusted_metadata,
    )), 201


@event_participation_bp.post("/payments/webhook")
def payment_webhook():
    payload = request.get_data()
    sig = request.headers.get("X-Razorpay-Signature") or request.headers.get("X-Signature", "")
    ok, reg_id, status = verify_webhook(payload, sig)

    if not ok:
        return jsonify({"error": "invalid signature"}), 400

    webhook_details = None
    try:
        webhook_details = verified_webhook_payment_details(payload, sig)
    except ValueError:
        webhook_details = None

    cafe_registration_id = _uuid_or_none(reg_id)
    reg = Registration.query.filter_by(id=cafe_registration_id).first() if cafe_registration_id else None
    if reg:
        _apply_cafe_webhook(reg, status, webhook_details or {})
        return jsonify({"ok": True, "registration_id": str(reg.id), "payment_status": reg.payment_status, "status": reg.status, "source": "cafe"}), 200

    # Razorpay may redeliver events and can send a capture before the app has
    # completed its registration request. Persist it before responding either way.
    try:
        event_payload = json.loads(payload.decode("utf-8"))
    except (TypeError, ValueError):
        event_payload = {}
    if not isinstance(event_payload, dict):
        event_payload = {}
    provider_event_id = (
        request.headers.get("X-Razorpay-Event-Id")
        or event_payload.get("id")
        or hashlib.sha256(payload).hexdigest()
    )
    if webhook_details:
        enqueue_community_payment_webhook(
            provider_event_id,
            webhook_details.get("event_type"),
            webhook_details,
            event_payload,
        )

    community_registration = None
    community_registration_id = _uuid_or_none(reg_id)
    if community_registration_id:
        community_registration = CommunityTournamentRegistration.query.filter_by(id=community_registration_id).first()
    if not community_registration and webhook_details:
        payment_id = webhook_details.get("payment_id")
        order_id = webhook_details.get("order_id")
        community_registration = CommunityTournamentRegistration.query.filter(
            (CommunityTournamentRegistration.razorpay_order_id == order_id)
            | (CommunityTournamentRegistration.razorpay_payment_id == payment_id)
            | (CommunityTournamentRegistration.payment_reference == payment_id)
        ).first()
        if not community_registration:
            attempt = CommunityPaymentAttempt.query.filter(
                (CommunityPaymentAttempt.provider_order_id == order_id)
                | (CommunityPaymentAttempt.provider_payment_id == payment_id)
            ).first()
            community_registration = CommunityTournamentRegistration.query.filter_by(
                id=attempt.registration_id
            ).first() if attempt else None
    if not community_registration:
        if webhook_details:
            process_pending_community_payment_webhooks(10)
        return jsonify({"ok": True, "queued": True, "message": "Webhook received before its community registration mapping"}), 202
    process_pending_community_payment_webhooks(10)
    db.session.expire_all()
    community_registration = CommunityTournamentRegistration.query.filter_by(id=community_registration.id).first()
    return jsonify({
        "ok": True,
        "registration_id": str(community_registration.id),
        "payment_status": community_registration.payment_status,
        "status": community_registration.status,
        "source": "community",
    }), 200 if community_registration.payment_status == "paid" else 202

@event_participation_bp.post("/payments/verify")
def verify_payment():
    body = _body()
    request_id = getattr(request, "request_id", None) or request.headers.get("X-Request-ID") or request.headers.get("X-Render-Request-ID")
    # Community registrations use registration_id. team_id is only a legacy
    # alias for old app clients, so never let it override registration_id.
    community_registration_id = body.get("registration_id") or body.get("team_id")
    logger.info(
        "payments_verify start request_id=%s registration_id=%s team_id=%s tournament_id=%s "
        "razorpay_order_id=%s razorpay_payment_id=%s signature_present=%s content_length=%s",
        request_id,
        community_registration_id,
        body.get("team_id"),
        body.get("tournament_id"),
        _short(body.get("razorpay_order_id") or body.get("order_id")),
        _short(body.get("razorpay_payment_id") or body.get("payment_id")),
        bool(body.get("razorpay_signature") or body.get("signature")),
        request.content_length,
    )
    community_registration = None
    community_registration_uuid = _uuid_or_none(community_registration_id)
    if community_registration_uuid:
        community_registration = CommunityTournamentRegistration.query.filter_by(id=community_registration_uuid).first()
        logger.info(
            "payments_verify community_registration_lookup request_id=%s registration_id=%s found=%s",
            request_id,
            community_registration_id,
            bool(community_registration),
        )
    elif community_registration_id:
        logger.warning(
            "payments_verify invalid_community_registration_id request_id=%s registration_id=%s",
            request_id,
            community_registration_id,
        )
    if community_registration:
        if body.get("tournament_id") and str(community_registration.tournament_id) != str(body.get("tournament_id")):
            logger.warning(
                "payments_verify tournament_mismatch request_id=%s registration_id=%s body_tournament_id=%s "
                "registration_tournament_id=%s user_id=%s",
                request_id,
                community_registration.id,
                body.get("tournament_id"),
                community_registration.tournament_id,
                community_registration.user_id,
            )
            return jsonify({"error": "tournament_id does not match registration"}), 400
        tournament = CommunityTournament.query.filter_by(id=community_registration.tournament_id).first()
        if not tournament:
            logger.error(
                "payments_verify tournament_missing request_id=%s registration_id=%s tournament_id=%s user_id=%s",
                request_id,
                community_registration.id,
                community_registration.tournament_id,
                community_registration.user_id,
            )
            return jsonify({"error": "tournament not found"}), 404
        logger.info(
            "payments_verify community_registration_loaded request_id=%s registration_id=%s tournament_id=%s "
            "user_id=%s current_status=%s current_payment_status=%s expected_order_id=%s entry_fee=%s currency=%s",
            request_id,
            community_registration.id,
            community_registration.tournament_id,
            community_registration.user_id,
            community_registration.status,
            community_registration.payment_status,
            _short(community_registration.razorpay_order_id),
            tournament.entry_fee,
            tournament.currency,
        )
        try:
            payment_details = verify_tournament_payment(
                body,
                tournament.entry_fee,
                tournament.currency,
                expected_registration_id=community_registration.id,
                expected_order_id=community_registration.razorpay_order_id,
                expected_user_id=community_registration.user_id,
            )
            logger.info(
                "payments_verify provider_verified request_id=%s registration_id=%s tournament_id=%s user_id=%s "
                "provider=%s provider_status=%s order_id=%s payment_id=%s amount=%s currency=%s receipt=%s",
                request_id,
                community_registration.id,
                community_registration.tournament_id,
                community_registration.user_id,
                payment_details.get("provider"),
                payment_details.get("status"),
                _short(payment_details.get("order_id")),
                _short(payment_details.get("payment_id")),
                payment_details.get("amount"),
                payment_details.get("currency"),
                _short(payment_details.get("receipt")),
            )
            community_registration = settle_community_registration_payment(community_registration.id, payment_details)
            logger.info(
                "payments_verify community_settled request_id=%s registration_id=%s tournament_id=%s user_id=%s "
                "status=%s payment_status=%s payment_reference=%s amount_paid=%s",
                request_id,
                community_registration.id,
                community_registration.tournament_id,
                community_registration.user_id,
                community_registration.status,
                community_registration.payment_status,
                _short(community_registration.payment_reference),
                community_registration.amount_paid,
            )
        except (CommunityValidationError, CommunityConflictError, ValueError) as exc:
            logger.warning(
                "payments_verify community_failed request_id=%s registration_id=%s tournament_id=%s user_id=%s "
                "current_status=%s current_payment_status=%s error_type=%s error=%s",
                request_id,
                community_registration.id,
                community_registration.tournament_id,
                community_registration.user_id,
                community_registration.status,
                community_registration.payment_status,
                exc.__class__.__name__,
                str(exc),
            )
            return jsonify({"error": "payment verification failed", "message": str(exc)}), 400
        except Exception as exc:
            logger.exception(
                "payments_verify unavailable request_id=%s registration_id=%s tournament_id=%s user_id=%s "
                "error_type=%s error=%s",
                request_id,
                community_registration.id,
                community_registration.tournament_id,
                community_registration.user_id,
                exc.__class__.__name__,
                str(exc),
            )
            return jsonify({"error": "payment verification unavailable"}), 503
        return jsonify({
            "success": True,
            "ok": True,
            "registration_id": str(community_registration.id),
            "tournament_id": str(community_registration.tournament_id),
            "status": community_registration.status,
            "payment_status": community_registration.payment_status,
            "payment_reference": community_registration.payment_reference,
            "amount_paid": float(community_registration.amount_paid or 0),
            "source": "community",
            "data": community_registration.to_dict(),
        }), 200

    # registration_id, or the team id that the current app sends in its place
    cafe_registration = Registration.query.filter(
        (Registration.id == community_registration_uuid) | (Registration.team_id == community_registration_uuid)
    ).order_by(Registration.created_at.desc()).first() if community_registration_uuid else None
    if cafe_registration:
        return _verify_cafe_payment(cafe_registration, body)

    ok, reg_id, status = verify_payment_success(body)
    if not ok:
        logger.warning(
            "payments_verify legacy_failed request_id=%s registration_id=%s order_id=%s payment_id=%s",
            request_id,
            community_registration_id,
            _short(body.get("razorpay_order_id") or body.get("order_id")),
            _short(body.get("razorpay_payment_id") or body.get("payment_id")),
        )
        return jsonify({"error": "payment verification failed"}), 400

    community_registration_id = _uuid_or_none(reg_id)
    if not community_registration_id:
        return jsonify({"error": "registration not found"}), 404
    try:
        community_registration = record_community_registration_payment(community_registration_id, status, _payment_reference(body))
    except CommunityValidationError as exc:
        if str(exc) == "community registration not found":
            return jsonify({"error": "registration not found"}), 404
        return jsonify({"error": "registration_payment_update_failed", "message": str(exc)}), 400
    except CommunityConflictError as exc:
        return jsonify({"error": "registration_payment_update_failed", "message": str(exc)}), 409
    return jsonify({
        "ok": True,
        "registration_id": str(community_registration.id),
        "payment_status": community_registration.payment_status,
        "status": community_registration.status,
        "source": "community",
    }), 200

@event_participation_bp.get("/events/<uuid:event_id>/teams/<uuid:team_id>/members")
def get_team_members(event_id, team_id):
    cache_ttl_sec = 20
    cache_key = f"members:{event_id}:{team_id}"
    now_ts = time.time()
    cached = _EVENT_PARTICIPATION_CACHE.get(cache_key)
    if cached and cached["expires_at"] > now_ts:
        return jsonify(cached["payload"]), 200

    row = db.session.execute(text("""
        SELECT
            t.id,
            t.team_name,
            t.is_individual,
            e.id AS event_id,
            e.vendor_id,
            e.title AS event_title,
            e.description AS event_description,
            e.status AS event_status,
            e.start_at,
            e.end_at,
            e.registration_deadline,
            e.registration_fee,
            e.currency,
            e.game,
            e.format,
            e.team_size,
            e.prize_pool,
            e.match_rules,
            e.region,
            e.server,
            e.map_pool,
            e.veto_mode,
            e.banner_image_url,
            e.capacity_team,
            e.capacity_player,
            COALESCE(
                json_agg(
                    json_build_object(
                        'id', tm.user_id,
                        'user_id', tm.user_id,
                        'name', COALESCE(u.name, ''),
                        'gameUserName', COALESCE(u.game_username, ''),
                        'role', tm.role,
                        'joined_at', tm.joined_at
                    )
                    ORDER BY tm.joined_at ASC
                ) FILTER (WHERE tm.user_id IS NOT NULL),
                '[]'::json
            ) AS members
        FROM teams t
        JOIN events e ON e.id = t.event_id
        LEFT JOIN team_members tm ON tm.team_id = t.id
        LEFT JOIN users u ON u.id = tm.user_id
        WHERE e.id = :event_id
          AND e.visibility = true
          AND t.id = :team_id
        GROUP BY
            t.id, t.team_name, t.is_individual,
            e.id, e.vendor_id, e.title, e.description, e.status,
            e.start_at, e.end_at, e.registration_deadline, e.registration_fee,
            e.currency, e.game, e.format, e.team_size, e.prize_pool,
            e.match_rules, e.region, e.server, e.map_pool, e.veto_mode,
            e.banner_image_url, e.capacity_team, e.capacity_player
        LIMIT 1
    """), {"event_id": str(event_id), "team_id": str(team_id)}).mappings().first()
    if not row:
        community_row = (
            db.session.query(CommunityTournamentRegistration, CommunityTournament, User)
            .join(CommunityTournament, CommunityTournament.id == CommunityTournamentRegistration.tournament_id)
            .join(User, User.id == CommunityTournamentRegistration.user_id)
            .filter(
                CommunityTournamentRegistration.id == team_id,
                CommunityTournamentRegistration.tournament_id == event_id,
                CommunityTournamentRegistration.status.in_({
                    CommunityTournamentRegistrationStatus.PENDING_PAYMENT,
                    CommunityTournamentRegistrationStatus.CONFIRMED,
                }),
                CommunityTournament.visibility.is_(True),
                CommunityTournament.status != CommunityTournamentStatus.CANCELLED,
            )
            .first()
        )
        if not community_row:
            return jsonify({"message": "Not Found"}), 404
        registration, tournament, user = community_row
        payload = {
            "event_id": str(tournament.id),
            "team_id": str(registration.id),
            "team_name": user.game_username or user.name or "Solo entry",
            "is_individual": tournament.team_mode == "solo",
            "source": "community",
            "tournament": _legacy_community_tournament_payload(tournament),
            "members": [{
                "id": int(user.id),
                "user_id": int(user.id),
                "name": user.name or "",
                "gameUserName": user.game_username or "",
                "role": "captain",
                "joined_at": registration.created_at.isoformat() if registration.created_at else None,
            }],
        }
        if len(_EVENT_PARTICIPATION_CACHE) >= _EVENT_PARTICIPATION_CACHE_MAX_SIZE:
            _EVENT_PARTICIPATION_CACHE.pop(next(iter(_EVENT_PARTICIPATION_CACHE)))
        _EVENT_PARTICIPATION_CACHE[cache_key] = {"payload": payload, "expires_at": now_ts + cache_ttl_sec}
        return jsonify(payload), 200

    payload = {
        "event_id": str(row["event_id"]),
        "team_id": str(row["id"]),
        "team_name": row["team_name"],
        "is_individual": row["is_individual"],
        "source": "cafe",
        "tournament": _legacy_cafe_tournament_payload(row),
        "members": [
            {
                **m,
                "joined_at": (
                    m.get("joined_at").isoformat()
                    if m.get("joined_at") is not None and hasattr(m.get("joined_at"), "isoformat")
                    else m.get("joined_at")
                )
            }
            for m in (row["members"] or [])
        ],
    }
    if len(_EVENT_PARTICIPATION_CACHE) >= _EVENT_PARTICIPATION_CACHE_MAX_SIZE:
        _EVENT_PARTICIPATION_CACHE.pop(next(iter(_EVENT_PARTICIPATION_CACHE)))
    _EVENT_PARTICIPATION_CACHE[cache_key] = {"payload": payload, "expires_at": now_ts + cache_ttl_sec}
    return jsonify(payload), 200


@event_participation_bp.get("/users/<int:user_id>/teams")
def get_user_teams(user_id):
    """
    Get all teams a user belongs to, across all events.
    Optional query param:
      ?event_id=<uuid>   — filter to a specific event
    """
    event_id = request.args.get("event_id")

    params = {"user_id": int(user_id), "event_id": str(event_id) if event_id else None}
    rows = db.session.execute(text("""
        SELECT
            t.id AS team_id,
            t.team_name,
            t.event_id,
            t.is_individual,
            tm.role,
            tm.joined_at,
            COALESCE(mc.member_count, 0)::int AS member_count
        FROM team_members tm
        JOIN teams t ON t.id = tm.team_id
        LEFT JOIN (
            SELECT team_id, COUNT(1)::int AS member_count
            FROM team_members
            GROUP BY team_id
        ) mc ON mc.team_id = t.id
        WHERE tm.user_id = :user_id
          AND (:event_id IS NULL OR t.event_id = CAST(:event_id AS uuid))
        ORDER BY tm.joined_at DESC
    """), params).mappings().all()

    result = []
    for row in rows:
        result.append({
            "team_id":        str(row["team_id"]),
            "team_name":      row["team_name"],
            "event_id":       str(row["event_id"]),
            "is_individual":  bool(row["is_individual"]),
            "role":           row["role"],
            "joined_at":      row["joined_at"].isoformat() if row["joined_at"] else None,
            "member_count":   int(row["member_count"] or 0),
            "source": "cafe",
        })

    for registration, tournament, user in _legacy_community_registrations(user_id, event_id):
        result.append({
            "team_id": str(registration.id),
            "team_name": user.game_username or user.name or "Solo entry",
            "event_id": str(tournament.id),
            "is_individual": tournament.team_mode == "solo",
            "role": "player",
            "joined_at": registration.created_at.isoformat() if registration.created_at else None,
            "member_count": 1,
            "source": "community",
            "registration_id": str(registration.id),
            "registration_status": registration.status,
            "payment_status": registration.payment_status,
        })

    result.sort(key=lambda item: item.get("joined_at") or "", reverse=True)
    return jsonify(result), 200


@event_participation_bp.get("/users/<int:user_id>/tournaments/joined")
def get_user_joined_tournaments(user_id):
    rows = (
        db.session.query(TeamMember, Team, Event)
        .join(Team, Team.id == TeamMember.team_id)
        .join(Event, Event.id == Team.event_id)
        .filter(
            TeamMember.user_id == user_id,
            Event.visibility == True,
            Event.status != "draft",
            Event.organizer_id.is_(None),  # the released app cannot show these; see /api/me/tournaments
        )
        .order_by(Event.start_at.asc(), TeamMember.joined_at.asc())
        .all()
    )

    grouped = {"live": [], "upcoming": [], "completed": []}
    team_ids = [team.id for _, team, _ in rows]
    reg_rows = []
    if team_ids:
        reg_rows = (
            Registration.query
            .filter(Registration.team_id.in_(team_ids))
            .order_by(Registration.created_at.desc())
            .all()
        )

    latest_reg_by_team = {}
    for reg in reg_rows:
        if reg.team_id not in latest_reg_by_team:
            latest_reg_by_team[reg.team_id] = reg

    names = cafe_names({event.vendor_id for _, _, event in rows})
    grouped_map = {"live": {}, "upcoming": {}, "completed": {}}
    for tm, team, event in rows:
        flag = rules.flag(event)
        reg = latest_reg_by_team.get(team.id)

        event_key = str(event.id)
        if event_key not in grouped_map[flag]:
            grouped_map[flag][event_key] = {
                "id": str(event.id),
                "source": "cafe",
                "vendor_id": event.vendor_id,
                "title": event.title,
                "description": event.description,
                "start_at": event.start_at.isoformat(),
                "end_at": event.end_at.isoformat(),
                "registration_fee": float(event.registration_fee or 0),
                "currency": event.currency,
                "game": event.game,
                "format": event.format,
                "prize_pool": float(event.prize_pool or 0),
                "team_size": event.team_size,
                "match_rules": event.match_rules,
                "region": event.region,
                "server": event.server,
                "map_pool": event.map_pool or [],
                "veto_mode": event.veto_mode,
                "banner_image_url": event.banner_image_url,
                "flag": flag,
                "canceled": event.status == "canceled",
                "hosted_by": names.get(event.vendor_id),
                "payment_mode": event.payment_mode,
                "teams": []
            }

        grouped_map[flag][event_key]["teams"].append({
            "team_id": str(team.id),
            "team_name": team.team_name,
            "is_individual": team.is_individual,
            "role": tm.role,
            "joined_at": tm.joined_at.isoformat() if tm.joined_at else None,
            "registration_id": str(reg.id) if reg else None,
            "registration_status": reg.status if reg else None,
            "payment_status": reg.payment_status if reg else None,
            "registered_at": reg.created_at.isoformat() if reg and reg.created_at else None
        })

    for registration, tournament, user in _legacy_community_registrations(user_id):
        end_at = tournament.tournament_end_at or tournament.tournament_start_at
        flag = "completed" if tournament.status == CommunityTournamentStatus.COMPLETED else _event_flag(tournament.tournament_start_at, end_at)
        event_key = str(tournament.id)
        if event_key not in grouped_map[flag]:
            grouped_map[flag][event_key] = {
                "id": str(tournament.id),
                "source": "community",
                "vendor_id": None,
                "host_user_id": int(tournament.host_user_id),
                "title": tournament.title,
                "description": tournament.description,
                "start_at": tournament.tournament_start_at.isoformat() if tournament.tournament_start_at else None,
                "end_at": end_at.isoformat() if end_at else None,
                "registration_fee": float(tournament.entry_fee or 0),
                "currency": tournament.currency,
                "game": tournament.game,
                "format": tournament.tournament_type,
                "prize_pool": float(tournament.prize_pool or 0),
                "team_size": 1 if tournament.team_mode == "solo" else None,
                "match_rules": tournament.rules,
                "region": None,
                "server": None,
                "map_pool": [],
                "veto_mode": "none",
                "banner_image_url": tournament.banner_url,
                "flag": flag,
                "teams": [],
            }
        grouped_map[flag][event_key]["teams"].append({
            "team_id": str(registration.id),
            "team_name": user.game_username or user.name or "Solo entry",
            "is_individual": tournament.team_mode == "solo",
            "role": "player",
            "joined_at": registration.created_at.isoformat() if registration.created_at else None,
            "registration_id": str(registration.id),
            "registration_status": registration.status,
            "payment_status": registration.payment_status,
            "registered_at": registration.created_at.isoformat() if registration.created_at else None,
        })

    grouped["live"] = list(grouped_map["live"].values())
    grouped["upcoming"] = list(grouped_map["upcoming"].values())
    grouped["completed"] = list(grouped_map["completed"].values())

    return jsonify(grouped), 200
