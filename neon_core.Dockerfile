FROM python:3.12-alpine
# ffmpeg provides ffprobe (tags, stream info) and ffmpeg (embedded art, waveform decode)
# for the scanner (SPEC §3). No pip installs: the Python side is stdlib only (passwords are
# hashlib.scrypt hashes, SPEC §6.4). aes_gcm.py is a vendored pure-Python AES-256-GCM used only
# to READ legacy encrypted passwords once (Navidrome import, pre-v6 migration).
RUN apk add --no-cache ffmpeg
WORKDIR /app
# The migration script ships in the same image so it can run with
# `docker compose run --rm neon-core python3 /app/migrate_navidrome.py ...`.
COPY neon_core.py library.py aes_gcm.py scanner.py fp_lib.py ingest.py soulseek.py lyrics.py mailer.py migrate_navidrome.py neon_ui.html /app/
EXPOSE 4533
# Health: public /api/state must answer 200. Any other status, refused connection or timeout -> exit 1
# (no traceback). start-period covers a first-boot scan before the HTTP server answers.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python3", "-c", "import sys, urllib.request as u\ntry:\n    sys.exit(0 if u.urlopen('http://127.0.0.1:4533/api/state', timeout=4).status == 200 else 1)\nexcept Exception:\n    sys.exit(1)"]
CMD ["python3", "/app/neon_core.py"]
