"""gunicorn entry point. Not ``app:app``: the app/ package hides app.py."""
from app import create_app

app = create_app()
