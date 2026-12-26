"""The cafe menu answers the same with three queries, however long the menu is."""
import pytest
from flask import Flask
from sqlalchemy import event
from sqlalchemy.pool import StaticPool

import controllers.user_controller as user_controller
import controllers.event_public_controller  # noqa: F401  (loads the models that the others point to)
from db.extensions import db
from models.extraServiceCategory import ExtraServiceCategory
from models.extraServiceMenu import ExtraServiceMenu
from models.extraServiceMenuImage import ExtraServiceMenuImage


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(user_controller, "_microcache_get", lambda key: None)
    monkeypatch.setattr(user_controller, "_microcache_set", lambda *args: None)
    app = Flask("menu")
    app.config.update(SQLALCHEMY_DATABASE_URI="sqlite://",
                      SQLALCHEMY_ENGINE_OPTIONS={"poolclass": StaticPool, "connect_args": {"check_same_thread": False}})
    db.init_app(app)
    app.register_blueprint(user_controller.user_blueprint, url_prefix="/api")
    with app.app_context():
        for model in (ExtraServiceCategory, ExtraServiceMenu, ExtraServiceMenuImage):
            model.__table__.create(db.engine)
        db.session.add_all([
            ExtraServiceCategory(id=1, vendor_id=7, name="Snacks", description="Hot"),
            ExtraServiceCategory(id=2, vendor_id=7, name="Drinks"),
            ExtraServiceCategory(id=3, vendor_id=7, name="Hidden", is_active=False),
            ExtraServiceCategory(id=4, vendor_id=8, name="Other cafe"),
            ExtraServiceMenu(id=11, category_id=1, name="Fries", price=90),
            ExtraServiceMenu(id=12, category_id=1, name="Burger", price=150),
            ExtraServiceMenu(id=13, category_id=1, name="Old", price=1, is_active=False),
            ExtraServiceMenu(id=14, category_id=4, name="Elsewhere", price=5),
            ExtraServiceMenuImage(menu_id=11, image_url="second", public_id="a"),
            ExtraServiceMenuImage(menu_id=11, image_url="main", public_id="b", is_primary=True),
            ExtraServiceMenuImage(menu_id=11, image_url="off", public_id="c", is_primary=True, is_active=False),
        ])
        db.session.commit()
        yield app.test_client()
        db.session.remove()


def _get(client, vendor):
    statements = []
    listen = lambda conn, cursor, statement, *rest: statements.append(statement)
    event.listen(db.engine, "before_cursor_execute", listen)
    try:
        response = client.get(f"/api/vendor/{vendor}/extraService")
    finally:
        event.remove(db.engine, "before_cursor_execute", listen)
    assert response.status_code == 200
    return response.get_json(), len(statements)


def test_menu_contents_and_query_count(client):
    body, queries = _get(client, 7)
    assert body == {"categories": [
        {"id": 1, "name": "Snacks", "description": "Hot", "menus": [
            {"id": 11, "name": "Fries", "price": 90.0, "description": None, "image_url": "main"},
            {"id": 12, "name": "Burger", "price": 150.0, "description": None, "image_url": None}]},
        {"id": 2, "name": "Drinks", "description": None, "menus": []}]}
    assert queries == 3
    assert _get(client, 99)[0] == {"categories": []}


@pytest.mark.parametrize("call", [lambda c, h: c.get("/api/getAllFCMToken", headers=h),
                                  lambda c, h: c.post("/api/notify-user", json={"token": "t"}, headers=h),
                                  lambda c, h: c.post("/api/users/notifications/demo", json={"fcm_token": "t"}, headers=h)])
def test_push_routes_need_the_cron_key(client, monkeypatch, call):
    monkeypatch.setattr(user_controller, "send_notification", lambda *a, **k: pytest.fail("push sent without the key"))
    monkeypatch.delenv("CRON_JOB_API_KEY", raising=False)
    assert call(client, {}).status_code == 401
    monkeypatch.setenv("CRON_JOB_API_KEY", "right")
    assert call(client, {"X-Cron-Key": "wrong"}).status_code == 401


def test_the_daily_notifier_sends_the_key(client, monkeypatch):
    sent = []
    monkeypatch.setenv("CRON_JOB_API_KEY", "right")
    monkeypatch.setattr(user_controller, "send_notification", lambda *a, **k: sent.append(a))
    assert client.post("/api/notify-user", json={"token": "t"}, headers={"X-Cron-Key": "right"}).status_code == 200
    assert sent == [("t", "Notification", "You have a new message!")]
