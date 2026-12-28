"""Hash Live for the super admin console. hfg-onboard calls this with SUPER_ADMIN_API_KEY.

The console's sign-in, role checks and audit log live in hfg-onboard. Nothing here
accepts a gamer's token.
"""
import hmac
import os
from functools import wraps

from flask import Blueprint, current_app, jsonify, request

from services import live_admin
from services.live_admin import LiveAdminError

live_admin_bp = Blueprint("live_admin", __name__)


def _matches(expected_name, provided):
    expected = (os.getenv(expected_name) or "").strip()
    return bool(expected) and hmac.compare_digest(expected.encode(), (provided or "").strip().encode())


def admin(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        if not _matches("SUPER_ADMIN_API_KEY", request.headers.get("X-Admin-Key")):
            return jsonify(success=False, message="Unauthorized"), 401
        response = current_app.make_response(fn(*args, **kwargs))
        response.headers["Cache-Control"] = "no-store"
        return response
    return wrapped


@live_admin_bp.errorhandler(LiveAdminError)
def refused(error):
    return jsonify(success=False, code="live", message=str(error)), error.status


@live_admin_bp.errorhandler(Exception)
def failed(_error):
    current_app.logger.exception("Hash Live admin request failed")
    return jsonify(success=False, code="live", message="Hash Live could not be reached. Try again in a minute."), 503


def _body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise LiveAdminError("Supply a JSON object.")
    return data, " ".join(str(data.get("actor") or "Hash admin").split())[:120]


@live_admin_bp.get("/admin/live")
@admin
def overview():
    return jsonify(success=True, **live_admin.overview())


@live_admin_bp.get("/admin/live/stats")
@admin
def stats():
    return jsonify(success=True, stats=live_admin.stats())


@live_admin_bp.patch("/admin/live/settings")
@admin
def save_settings():
    data, actor = _body()
    return jsonify(success=True, settings=live_admin.save_settings(data, actor), swept=live_admin.sweep())


@live_admin_bp.get("/admin/live/streams/<stream_id>")
@admin
def stream(stream_id):
    return jsonify(success=True, stream=live_admin.get_stream(stream_id))


@live_admin_bp.post("/admin/live/streams/<stream_id>/end")
@admin
def end_stream(stream_id):
    data, actor = _body()
    return jsonify(success=True, stream=live_admin.end_stream(stream_id, data.get("reason"), actor))


@live_admin_bp.post("/admin/live/streams/<stream_id>/visibility")
@admin
def visibility(stream_id):
    data, actor = _body()
    if not isinstance(data.get("hidden"), bool):
        raise LiveAdminError("Say whether to hide or show this stream.")
    return jsonify(success=True, stream=live_admin.set_hidden(stream_id, data["hidden"], actor))


@live_admin_bp.post("/admin/live/streams/<stream_id>/messages/<message_id>/delete")
@admin
def delete_message(stream_id, message_id):
    live_admin.delete_message(stream_id, message_id, _body()[1])
    return jsonify(success=True)


@live_admin_bp.post("/admin/live/scheduled/<upcoming_id>/cancel")
@admin
def cancel_scheduled(upcoming_id):
    data, actor = _body()
    live_admin.cancel_scheduled(upcoming_id, data.get("reason"), actor)
    return jsonify(success=True)


@live_admin_bp.post("/admin/live/hosts/<host_uid>/block")
@admin
def block(host_uid):
    data, actor = _body()
    return jsonify(success=True, **live_admin.block_host(host_uid, data.get("reason"), actor))


@live_admin_bp.post("/admin/live/hosts/<host_uid>/unblock")
@admin
def unblock(host_uid):
    live_admin.unblock_host(host_uid, _body()[1])
    return jsonify(success=True)


@live_admin_bp.post("/cron/live/sweep")
def cron_sweep():
    """Enforce the Hash Live rules between console visits. Run every few minutes."""
    bearer = request.headers.get("Authorization", "")
    provided = request.headers.get("X-Cron-Key") or (bearer[7:] if bearer.lower().startswith("bearer ") else "")
    if not _matches("CRON_JOB_API_KEY", provided):
        return jsonify(success=False, message="Unauthorized"), 401
    return jsonify(success=True, **live_admin.sweep())
