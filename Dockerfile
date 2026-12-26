FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

EXPOSE 5053

# One worker: rate limits and short caches live in this process. Raise GUNICORN_THREADS first.
CMD ["sh", "-c", "exec gunicorn -k gthread -w ${GUNICORN_WORKERS:-1} --threads ${GUNICORN_THREADS:-16} -b 0.0.0.0:${PORT:-5053} --timeout ${GUNICORN_TIMEOUT:-120} --graceful-timeout ${GUNICORN_GRACEFUL_TIMEOUT:-30} --keep-alive ${GUNICORN_KEEPALIVE:-5} wsgi:app"]
