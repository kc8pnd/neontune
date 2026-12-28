# Navidrome → Neon-Core cutover runbook

**The port is the whole swap.** Everything talks to Navidrome at `172.16.16.246:4533`:

| consumer | how it points at Navidrome |
|---|---|
| neontune nginx (`cyberpunk.conf`, `/rest/` proxy) | hardcoded `proxy_pass http://172.16.16.246:4533/rest/;` |
| `admin_api.py`, `fp_gate.py`, `deezer_api.py` | `NAVIDROME_URL`, default `http://172.16.16.246:4533` |
| Symfonium | saved server URL |
| neontune web client | saved `server_url` in localStorage |

Neon-Core's container always listens on **4533** (the same internal port as Navidrome). Only the **host** port
changes, through one variable, `NEON_CORE_PORT`:

| phase | Navidrome (host 4533) | Neon-Core host port |
|---|---|---|
| rehearsal | running | `4534` (the default) |
| cutover | stopped | `4533` |
| rollback | running again | stopped |

None of the six consumers is edited at any point.

**Data directories.**

- `/mnt/music/navidrome-data` belongs to Navidrome. **Nothing in this runbook writes to it.** It is only ever
  mounted `:ro` or read with `cp`. It is the rollback.
- `/mnt/music/neon-core-data` holds Neon-Core's `neon-core.db` (mode 0600). It holds every user's password,
  AES-256-GCM encrypted under `NEON_CORE_PASSWORD_KEY` (SPEC §6.4). If that variable is unset, the key is the file
  `password.key` in the same directory, created on first start.
- `/mnt/music/media` is mounted read-only into Neon-Core.

**Where things run on the docker host.**

| stack | compose project | working dir | compose file | managed by |
|---|---|---|---|---|
| Navidrome | `navidrome` (container `navidrome`, network `navidrome_default`) | `/opt/navidrome` | `/opt/navidrome/docker-compose.yml` | hand-run `docker compose` |
| neontune (includes `neon-core`) | `neontune` | `/opt/dockhand/data/stacks/AMD Downloader/neontune` | `/opt/dockhand/data/stacks/AMD Downloader/neontune/compose.yaml` | **Dockhand** |

The neontune path contains a space (`AMD Downloader`). Quote it in every command. The commands below run on the
docker host, from the neontune stack directory:

```sh
cd "/opt/dockhand/data/stacks/AMD Downloader/neontune"
docker ps -a --filter name='^navidrome$' --format '{{.Names}} {{.Status}}'   # expect one line: navidrome Up …
```

**The neontune stack is Dockhand-managed.** It was created in Dockhand *From Git* (this repo, branch `master`,
compose file `compose.yaml`) and is updated with *Sync from Git*. That has three consequences:

1. **The `neon-core` service does not exist on the host until Dockhand syncs the stack from git.** Committing to
   `master` is not enough: run *Sync from Git* on the neontune stack in the Dockhand UI.
2. **Build images on deploy must be on** for the stack. If it is off, the sync keeps running the old image (or has
   no `neon-core:latest` image to run). Check it before every sync that changes `neon_core.py`.
3. **`NEON_CORE_PORT` has two possible sources:** the `.env` file beside the stack's `compose.yaml`, and the
   stack's **environment configuration in the Dockhand UI**. Dockhand may regenerate or overwrite `.env` on sync,
   so **always set the port in the Dockhand UI**, and keep `.env` consistent with it. **Which one wins when they
   disagree is UNKNOWN.** Plain `docker compose` lets the process environment override `.env`. Whether Dockhand
   passes UI variables as process environment or writes them into `.env` has not been checked. Confirm it on the
   first rehearsal (§1 step 4a) before relying on either.

> **Status of this build:** `neon_core.py` is a **skeleton**. It implements `ping`,
> `getOpenSubsonicExtensions`, `getScanStatus`, `startScan` (the real scanner), `getWaveform`, the admin API,
> its own web UI with first-run onboarding (§5), and console-only password reset (§6). All other Tier A/B endpoints return
> HTTP 501. Rehearsal is safe now. **Do not run §2 Cutover until every check in §4 Verify passes against the
> rehearsal port.** With the skeleton, checks 4.2–4.5 fail by design.

---

## 1. Rehearse — Neon-Core on 4534, next to Navidrome

Navidrome keeps serving on 4533 the whole time.

```sh
# 0. 4534 must be free, and nothing may pin NEON_CORE_PORT to 4533 yet
ss -ltn | grep -q ':4534 ' && echo "4534 BUSY — stop" || echo "4534 free"
grep -s NEON_CORE_PORT .env                # expect no output, or NEON_CORE_PORT=4534

# 1. Neon-Core's own data dir (never navidrome-data)
sudo install -d -m 0700 /mnt/music/neon-core-data

# 1a. Neon-Core's password key: a real secret, set ONCE, before the first migration.
#     Every user's password is encrypted under it. Changing it later locks everyone out,
#     and Neon-Core refuses to start with a different key (SPEC §6.4). Generate it:
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
#     Put the value in the Dockhand UI → neontune stack → environment as NEON_CORE_PASSWORD_KEY
#     (compose.yaml passes it into the container). Keep it out of git and keep a copy in your
#     password manager: without it, neon-core.db's passwords cannot be read. If you leave it
#     unset, Neon-Core uses /mnt/music/neon-core-data/password.key instead. That works, but
#     anyone who copies the whole data dir then has every password.
#     For the hand-run `docker compose run` below, export the same value in your shell first:
read -rs -p "NEON_CORE_PASSWORD_KEY: " NEON_CORE_PASSWORD_KEY; echo; export NEON_CORE_PASSWORD_KEY

# 2. Deploy the stack with Dockhand. Hand-run `docker compose build/up` is not the deploy path.
#    In the Dockhand UI, open the neontune stack:
#      - confirm "Build images on deploy" is ON
#      - environment: NEON_CORE_PORT=4534 (or unset; the compose default is 4534)
#      - Sync from Git
#    The sync builds neon-core:latest and starts the container on 4534. Before step 3 runs,
#    neon-core.db does not exist yet, so authenticated calls fail; that is expected.
docker image inspect neon-core:latest --format '{{.Created}}'   # must be the time of this sync

# 3. Migrate user data from a read-only view of Navidrome's DB.
#    The script copies navidrome.db(+wal/shm) to a temp dir inside the container and
#    reads the copy. The :ro mount makes a write to navidrome-data impossible.
#    First a dry run (writes nothing at all):
docker compose run --rm --no-deps \
  -v /mnt/music/navidrome-data:/nd:ro \
  neon-core python3 /app/migrate_navidrome.py --source /nd/navidrome.db --target /data/neon-core.db --dry-run

#    Then for real. This imports ALL Navidrome users (today: 5, two of them admins), each with
#    their own stars, play counts, scrobbles and playlists. Passwords are decrypted from Navidrome
#    (default key; this deployment sets no ND_PASSWORDENCRYPTIONKEY) and re-encrypted under
#    NEON_CORE_PASSWORD_KEY. Nobody needs a password reset. The report's PASSWORD ROUND TRIP
#    section must say True on every line, and it prints fingerprints only, never a password.
docker compose run --rm --no-deps \
  -v /mnt/music/navidrome-data:/nd:ro \
  neon-core python3 /app/migrate_navidrome.py --source /nd/navidrome.db --target /data/neon-core.db

# 4. Restart Neon-Core so it opens the migrated DB, then check the rehearsal port
docker restart neon-core
docker logs --tail=20 neon-core            # expect: music dir /music (exists), data dir /data, port 4533
docker port neon-core                      # expect: 4533/tcp -> 0.0.0.0:4534
#     Onboarding must be CLOSED now (the migration created the users). Until step 3 ran, the
#     web UI on :4534 offered "create the admin account" to anyone who could reach the port,
#     so check nobody used it: needsOnboarding false, and only the 5 Navidrome users exist.
curl -s http://172.16.16.246:4534/api/state    # expect "needsOnboarding": false
#     (and the user list in §4.7: exactly admin, Dad, Brady, Liam, gigatest)

# 4a. Once only: find out which NEON_CORE_PORT source wins (the UNKNOWN above).
#     Leave the Dockhand UI at NEON_CORE_PORT=4534, write a different value into .env, then Sync from Git:
ss -ltn | grep -q ':4535 ' && echo "4535 BUSY — pick another free port" || \
  { grep -v '^NEON_CORE_PORT=' .env 2>/dev/null > .env.new; echo 'NEON_CORE_PORT=4535' >> .env.new; mv .env.new .env; }
#     (now Sync from Git in Dockhand)
docker port neon-core                      # 4534 → the Dockhand UI wins; 4535 → .env wins
cat .env                                   # did the sync rewrite .env? Record the answer in this runbook.
#     Put .env back to NEON_CORE_PORT=4534 and sync again before you continue.
```

The migration is idempotent. Re-run step 3 whenever you want fresher data during rehearsal. A copy taken while
Navidrome is running can catch a half-written transaction, so the authoritative migration is the one in §2, run
with Navidrome stopped.

**What to check while rehearsing.** Run the §4 checks with `PORT=4534`. Compare each response with the same call
against Navidrome on 4533 (`type` will differ: `neon-core` vs `navidrome`). Read the migration report:

- `annotation[track] starred` / `annotation[album] starred` match what you expect to see starred.
- `playlist` = 13, `playlist_entry` = 589.
- The `SKIPPED` section lists the mojibake path (one file). Rename that file on disk if you want it to migrate.

Point a **second** Symfonium profile, or a private browser window of neontune, at `http://172.16.16.246:4534`.
Do not change your main profiles.

## 2. Cutover — Navidrome off, Neon-Core onto 4533

```sh
# 1. Stop Navidrome. Its container and its data dir stay exactly as they are.
docker stop navidrome

# 2. Final migration, from a consistent DB (Navidrome is stopped now). Same NEON_CORE_PASSWORD_KEY as in §1.
docker compose run --rm --no-deps \
  -v /mnt/music/navidrome-data:/nd:ro \
  neon-core python3 /app/migrate_navidrome.py --source /nd/navidrome.db --target /data/neon-core.db

# 3. Set the port in BOTH places, so no sync or redeploy can put Neon-Core back on 4534
#    (an unset NEON_CORE_PORT falls back to the compose default, 4534):
#    a) Dockhand UI → neontune stack → environment: NEON_CORE_PORT=4533
#    b) .env beside the stack's compose.yaml:
grep -v '^NEON_CORE_PORT=' .env 2>/dev/null > .env.new; echo 'NEON_CORE_PORT=4533' >> .env.new; mv .env.new .env

# 4. Recreate Neon-Core on 4533 with a Dockhand redeploy ("Sync from Git", Build images on deploy ON)
ss -ltn | grep -q ':4533 ' && echo "4533 STILL BUSY — stop before syncing" || echo "4533 free — sync now in Dockhand"
docker port neon-core                      # expect: 4533/tcp -> 0.0.0.0:4533
grep NEON_CORE_PORT .env                   # expect: NEON_CORE_PORT=4533 (the sync may have rewritten it)
```

Nothing else changes. nginx, `admin_api`, `fp_gate`, `deezer_api`, Symfonium and neontune all still point at
`172.16.16.246:4533`, which is Neon-Core now. Run §4 with `PORT=4533`.

## 3. Rollback — Neon-Core off, Navidrome back

```sh
cd "/opt/dockhand/data/stacks/AMD Downloader/neontune"
docker stop neon-core
# Back to the rehearsal default in BOTH places, so a later Dockhand sync restarts Neon-Core on 4534,
# not on 4533 over Navidrome:
#   Dockhand UI → neontune stack → environment: NEON_CORE_PORT=4534
sed -i 's/^NEON_CORE_PORT=.*/NEON_CORE_PORT=4534/' .env   # back to the rehearsal default
docker start navidrome                     # its compose file: /opt/navidrome/docker-compose.yml
docker port navidrome                       # expect: 4533/tcp -> 0.0.0.0:4533
curl -s "http://172.16.16.246:4533/rest/ping?v=1.16.1&c=rollback&f=json" | grep -o '"type":"[a-z-]*"'
# a reply with "type":"navidrome" means Navidrome is back on 4533
```

**Navidrome's data directory `/mnt/music/navidrome-data` is never touched by any step of this runbook.** It is
mounted read-only for the migration and nowhere else. Rollback returns it in exactly the state it had at §2 step 1.
The one thing that does not come back: stars, plays and playlist edits made **on Neon-Core** after cutover. There
is no reverse migration, so those stay in `neon-core.db`.

To go forward again after a rollback, repeat §2.

## 4. Verify

Set the target first. Credentials use the same token scheme as neontune (`t = md5(password + salt)`):

```sh
PORT=4534                                  # 4534 in rehearsal, 4533 after cutover
read -rs -p "admin's existing Navidrome password: " NEONCORE_PASSWORD; echo
B="http://172.16.16.246:$PORT/rest"
S=$(head -c8 /dev/urandom | od -An -tx1 | tr -d ' \n')
T=$(printf '%s' "${NEONCORE_PASSWORD}${S}" | md5sum | cut -d' ' -f1)
A="u=admin&t=$T&s=$S&v=1.16.1&c=cutover-check&f=json"
```

**4.1 `getOpenSubsonicExtensions` needs no credentials and returns exactly the 8.**

```sh
curl -s "$B/getOpenSubsonicExtensions?f=json" | python3 -c '
import json,sys; r=json.load(sys.stdin)["subsonic-response"]
names=sorted(e["name"] for e in r["openSubsonicExtensions"])
assert r["status"]=="ok" and r["openSubsonic"] is True and r["type"]=="neon-core", r
assert names==sorted(["transcodeOffset","formPost","songLyrics","indexBasedQueue","transcoding",
  "playbackReport","topSongsByArtistId","apiKeyAuthentication"]), names
print("OK", len(names), "extensions")'
curl -s "$B/ping?f=json"                   # without v/c → error 10
curl -s "$B/ping?$A"                       # → status ok
curl -s "$B/getScanStatus?$A"              # → status ok (admin probe used by the sidecars)
```

**4.2 An empty `search3` returns the whole library** (the Symfonium fast-sync path).

```sh
curl -s "$B/search3?$A&query=&songCount=100000&songOffset=0&albumCount=0&artistCount=0" | python3 -c '
import json,sys; r=json.load(sys.stdin)["subsonic-response"]
print(r["status"], len(r["searchResult3"].get("song", [])), "songs")'
# expect: ok 1028 songs (= Navidrome media_file rows with missing=0), minus files deleted since
```

**4.3 `stream` advertises `Accept-Ranges: bytes` for an original-format file and honours a range.**

```sh
ID=$(curl -s "$B/search3?$A&query=&songCount=1&albumCount=0&artistCount=0" \
     | python3 -c 'import json,sys; print(json.load(sys.stdin)["subsonic-response"]["searchResult3"]["song"][0]["id"])')
curl -s -D - -o /dev/null "$B/stream?$A&id=$ID&format=raw" | grep -i -E '^(HTTP|accept-ranges|content-length)'
curl -s -D - -o /dev/null -H 'Range: bytes=1000-1999' "$B/stream?$A&id=$ID&format=raw" | grep -i -E '^(HTTP|content-range)'
# expect: Accept-Ranges: bytes; the second call answers 206 with Content-Range: bytes 1000-1999/<size>
```

**4.4 The neontune web client logs in against the new port.** In a private window, open neontune, set the server
to `http://172.16.16.246:$PORT` and log in as admin with the existing password. Check that Home loads (newest
albums), a starred track shows its star, a playlist opens with its tracks, a track plays, and the waveform draws.
After cutover, also check the normal saved profile with no change, through nginx at `:8082`.

**4.5 Symfonium syncs without compatibility mode.** Add a server profile at `http://172.16.16.246:$PORT` (after
cutover: the existing profile, unchanged). Run a full sync. In the server's info screen, check that it
is detected as OpenSubsonic and that **"Compatibility mode (very slow sync)" is not shown**. The library count
must match 4.2, and stars and playlists must be present. If the old profile logged in with a Navidrome API key
(`nds_…`), it has to log in again with the password: API keys are not migrated (SPEC §10.7).

**4.6 Every migrated user can log in with their existing password.** For each of the five accounts, the
user (or you, with their password) runs `ping` with their `u`/`t`/`s`. The answer must be `status: ok`. `getScanStatus` must be
`ok` for `admin` and `Dad`, and error **50** for `Brady`, `Liam` and `gigatest`. neontune shows its admin bar only to the
first two.

**4.7 Admin settings API** (Neon-Core's own JSON API, SPEC §6.7). It is not Subsonic, so there is no envelope:

```sh
API="http://172.16.16.246:$PORT/api"
curl -s "$API/settings?u=admin&t=$T&s=$S" | python3 -m json.tool | head -20   # 200: settings, schema, users
curl -s -o /dev/null -w '%{http_code}\n' "$API/settings?u=Brady&t=<brady token>&s=<salt>"  # 403, error.code 50
curl -s "$API/users?u=admin&t=$T&s=$S"                                          # 5 users with isAdmin
```

**neontune's admin bar should point at these endpoints.** `GET`/`PUT /api/settings` (scan schedule, transcoding on/off,
default downsampling format, per-format bit rates, ReplayGain, downloads), `POST /api/scan` (the scan trigger),
`GET /api/users` and `PUT /api/users/<username>` with `{"isAdmin": true|false}` (Neon-Core refuses to remove the last
admin). Keep gating the bar on `getScanStatus` as today: it stays admin-only. The client UI is a separate task. So is
the nginx location in `cyberpunk.conf` that proxies `/neon-api/` → `http://172.16.16.246:4533/api/` next to the
existing `/rest/` one. Until both exist, call the API directly on the Neon-Core port.

**4.8 Web UI.** `http://172.16.16.246:$PORT/` shows the status page (server, version, `/music`, track count), not
onboarding. `/settings` signs in as `admin` and shows the settings; as `Brady` it says "not an administrator".
The status and settings pages link to the music client ("Open the music client →", setting `ui.client_url`,
default `http://172.16.16.246:8082/`); check it opens neontune. **Leave "Allow Subsonic API connections" on**: turning
it off disconnects Symfonium, neontune and the sidecars (§4.9), by design.

**4.8a Computed ReplayGain** (SPEC §8.5). The loudness measurement runs in the background after the scan, about 22
minutes for the library; `waveformPending` in `getScanStatus` counts down to 0. Then run the SPEC §11.9 "Computed
ReplayGain" queries: every present track measured, and computed vs tag gain within 0.1 dB on the tagged tracks.
`replaygain.source` stays `computed` (default) so the 89 untagged tracks get a gain; `tags` restores the old values.

**4.9 Sidecars still work** (they reach `:4533`, so this applies after cutover only). Delete-track in the admin
UI succeeds, which exercises `getScanStatus` and `startScan`. The fp-gate quarantine page loads (`ping`). The
Deezer page loads (`getScanStatus`).

## 5. Neon-Core's web UI and onboarding

Neon-Core serves its own page at `/` (SPEC §6.8): onboarding while no user exists, then a status page, and an admin
settings page at `/settings` (scan frequency, "detect folder changes", transcoding, library folders with a folder
browser, users with make/revoke admin and the console reset command for each user).

- **Onboarding is reached on Neon-Core's port directly:** `http://172.16.16.246:4534/` during rehearsal
  (`:4533` after cutover). It is only offered while the user table is empty, i.e. on a fresh install that skips
  the migration. With the migration (§1 step 3) there are users and onboarding is closed for good.
- **The folder browser sees the container, not the host.** `/music` inside is `/mnt/music/media` on the host;
  `/data` is `/mnt/music/neon-core-data`. `/mnt/music/...` does not exist inside the container.
- **nginx.** `cyberpunk.conf` proxies only `/rest/` today. To reach the UI through nginx (`:8082`), add locations
  next to the `/rest/` one, pointing at the same upstream (`http://172.16.16.246:4533`): the page itself (for
  example `location = /neon-core/` → `proxy_pass http://172.16.16.246:4533/;`) and its API
  (`location /api/` → `proxy_pass http://172.16.16.246:4533/api/;`, or the `/neon-api/` prefix from §4.7, in which
  case the page's `/api/` calls need that prefix too). The page uses absolute `/api/` and `/rest/` paths, so it
  works as-is only when served at the root of a host/port. Until that config exists, use the Neon-Core port directly.
  That config change is a separate task.

## 6. Locked out — reset a password from the Docker host

Password reset is **console-only** (SPEC §6.9). The HTTP endpoint `POST /api/users/<username>/reset-password` was
removed deliberately: resetting a locked-out admin through it needed an admin login, which is circular. The CLI
needs no login and covers every user.

The directions below are the same, word for word, as the "Forgot the admin password?" section on the web UI's
sign-in page (`tests/test_onboarding.py` checks that they match):

> This is the only way to reset a password, and it needs access to the Docker host. The web UI cannot reset passwords.
>
> On the Docker host, run:
>
> ```
> docker exec neon-core python3 /app/neon_core.py --reset-password admin
> ```
>
> The new password is printed in the terminal where you ran it. It also appears in the container log:
>
> ```
> docker logs --tail 20 neon-core
> ```
>
> With no username, it resets the first admin:
>
> ```
> docker exec neon-core python3 /app/neon_core.py --reset-password
> ```
>
> An unknown username fails with a clear message and changes nothing.

It prints a block like:

```
================================================================
  PASSWORD RESET — user: admin
  New password:  Xy7#kP2mQ9vLr4Tn
  Shown ONCE. Change it after signing in.
================================================================
```

Both output paths were verified on real Docker: the CLI writes the block to its own stdout (your terminal) and to
the container's main stdout (`/proc/1/fd/1`), which is what `docker logs` shows. The settings page's Users list shows
this command with each username filled in; it has no reset button.

The new password is in `docker logs` until the log rotates, and anyone with Docker access on the host can read it.
That is the deliberate trade-off for a recovery path. If the container is not running, use
`docker compose run --rm --no-deps neon-core python3 /app/neon_core.py --reset-password admin` from the stack
directory (`"/opt/dockhand/data/stacks/AMD Downloader/neontune"`); the password then appears only in that command's
output (not verified on real Docker).

Neon-Core has no change-password path yet (`changePassword` returns 501), so despite the block's wording the
printed password stays in use until one exists. Store it in a password manager.
