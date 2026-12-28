FROM python:3.12-alpine
# ffmpeg provides ffprobe (tags, stream info) and ffmpeg (embedded art, waveform decode)
# for the scanner (SPEC §3). No pip installs: the Python side is stdlib only, and
# aes_gcm.py is a vendored pure-Python AES-256-GCM for password storage (SPEC §6.4).
RUN apk add --no-cache ffmpeg
WORKDIR /app
# The migration script ships in the same image so it can run with
# `docker compose run --rm neon-core python3 /app/migrate_navidrome.py ...`.
COPY neon_core.py library.py aes_gcm.py scanner.py fp_lib.py migrate_navidrome.py neon_ui.html /app/
EXPOSE 4533
CMD ["python3", "/app/neon_core.py"]
