"""The container must run a production server and never Flask's debugger."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_container_starts_gunicorn_through_wsgi():
    command = [line for line in (ROOT / "Dockerfile").read_text().splitlines() if line.startswith("CMD")][-1]
    assert "gunicorn" in command and "wsgi:app" in command
    assert "gunicorn" in (ROOT / "requirements.txt").read_text()


def test_debugger_is_opt_in():
    assert "debug=True" not in (ROOT / "app.py").read_text()
