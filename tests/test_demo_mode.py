"""Public demo cafes are hidden from the Hash app; demo tokens cannot write."""
import ast
import os
from pathlib import Path

import jwt
import pytest
from flask import Flask, jsonify

os.environ.setdefault("DEMO_VENDOR_IDS", "41,98")

from services.demo_mode import install_demo_guard, install_public_hide  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def hidden_paths():
    tree = ast.parse((ROOT / "app/__init__.py").read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and node.targets[0].id == "PUBLIC_DEMO_HIDDEN_PATHS":
            return ast.literal_eval(node.value)
    raise AssertionError("PUBLIC_DEMO_HIDDEN_PATHS missing")


@pytest.fixture
def client():
    app = Flask(__name__)

    @app.route("/api/vendor/<int:v>/extras/categories")
    @app.route("/api/vendor/<int:v>/extraService")
    @app.route("/api/vendors/<int:v>/reviews")
    def cafe(v):
        return jsonify(vendor_id=v)

    @app.post("/api/reviews")
    def review():
        return jsonify(ok=True)

    install_public_hide(app, hidden_paths())
    install_demo_guard(app)
    return app.test_client()


def test_demo_cafe_extras_and_reviews_are_hidden(client):
    for path in ("/api/vendor/41/extras/categories", "/api/vendor/98/extraService", "/api/vendors/41/reviews"):
        assert client.get(path).status_code == 404, path
    assert client.get("/api/vendor/7/extras/categories").status_code == 200
    assert client.post("/api/reviews", json={"vendor_id": 41}).status_code == 404


def test_demo_token_cannot_write(client):
    token = jwt.encode({"sub": {"id": 41, "type": "vendor"}, "demo": True, "scope": "demo_read"}, "k" * 32, algorithm="HS256")
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/vendor/41/extras/categories", headers=headers).status_code == 200
    res = client.post("/api/reviews", json={"vendor_id": 41}, headers=headers)
    assert res.status_code == 403
    assert res.json == {"demo": True, "message": "Demo mode: changes are not saved"}


def test_pass_endpoints_skip_demo_cafes():
    source = (ROOT / "controllers/user_controller.py").read_text()
    assert "CafePass.vendor_id.notin_(_demo_ids)" in source
    assert "is_demo_vendor(cafe_pass.vendor_id)" in source
