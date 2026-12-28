FROM python:3.12-alpine
WORKDIR /app
# stdlib only — no pip installs. aes_gcm.py is a vendored pure-Python AES-256-GCM
# for password storage (SPEC §6.4). The migration script ships in the same image so
# it can run with `docker compose run --rm neon-core python3 /app/migrate_navidrome.py ...`.
COPY neon_core.py /app/neon_core.py
COPY aes_gcm.py /app/aes_gcm.py
COPY migrate_navidrome.py /app/migrate_navidrome.py
EXPOSE 4533
CMD ["python3", "/app/neon_core.py"]
