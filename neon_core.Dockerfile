FROM python:3.12-alpine
WORKDIR /app
# stdlib only — no pip installs. The migration script ships in the same image so
# it can run with `docker compose run --rm neon-core python3 /app/migrate_navidrome.py ...`.
COPY neon_core.py /app/neon_core.py
COPY migrate_navidrome.py /app/migrate_navidrome.py
EXPOSE 4533
CMD ["python3", "/app/neon_core.py"]
