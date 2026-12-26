# run.py

import os

from app import create_app

app = create_app()

if __name__ == '__main__':
    # Local development only. Production runs gunicorn (see Dockerfile).
    app.run(host='0.0.0.0', port=int(os.getenv("PORT", "5053")),
            debug=os.getenv("DEBUG_MODE", "false").lower() == "true")
