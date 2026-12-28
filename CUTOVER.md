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
- `/mnt/music/neon-core-data` holds Neon-Core's `neon-core.db` (mode 0600, holds the password in clear text,
  SPEC §6.4).
- `/mnt/music/media` is mounted read-only into Neon-Core.

The commands below run on the docker host, in the directory that holds this repo's `compose.yaml`. Navidrome
runs from its **own** compose project (network `navidrome_default`). Its container name is not recorded in this
repo, so the commands look it up by image:

```sh
cd /path/to/cyberpunk-navidrome            # the checkout with compose.yaml (host path: verify)
ND=$(docker ps -a --filter ancestor=deluan/navidrome:latest --format '{{.Names}}' | head -n1)
echo "navidrome container: $ND"            # must print exactly one name; stop if empty
```

> **Status of this build:** `neon_core.py` is a **skeleton**. It implements `ping`,
> `getOpenSubsonicExtensions`, `getScanStatus` and a no-op `startScan`. All other Tier A/B endpoints return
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

# 2. Build the image
docker compose build neon-core

# 3. Migrate user data from a read-only view of Navidrome's DB.
#    The script copies navidrome.db(+wal/shm) to a temp dir inside the container and
#    reads the copy. The :ro mount makes a write to navidrome-data impossible.
#    First a dry run (writes nothing at all):
docker compose run --rm --no-deps \
  -v /mnt/music/navidrome-data:/nd:ro \
  neon-core python3 /app/migrate_navidrome.py --source /nd/navidrome.db --target /data/neon-core.db --dry-run

#    Then for real. The password MUST be the one neontune and Symfonium use today
#    (token auth needs it; Navidrome's stored password cannot be decrypted, SPEC §10.2):
read -rs -p "Navidrome password for admin: " NEONCORE_PASSWORD; echo; export NEONCORE_PASSWORD
docker compose run --rm --no-deps -e NEONCORE_PASSWORD \
  -v /mnt/music/navidrome-data:/nd:ro \
  neon-core python3 /app/migrate_navidrome.py --source /nd/navidrome.db --target /data/neon-core.db
#    Optional: --merge-users folds the other Navidrome users' stars/plays into the single Neon-Core user.

# 4. Start Neon-Core on the rehearsal port (4534 by default)
docker compose up -d neon-core
docker compose logs --tail=20 neon-core    # expect: music dir /music (exists), data dir /data, port 4533
docker port neon-core                      # expect: 4533/tcp -> 0.0.0.0:4534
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
docker stop "$ND"

# 2. Final migration, from a consistent DB (Navidrome is stopped now)
docker compose run --rm --no-deps -e NEONCORE_PASSWORD \
  -v /mnt/music/navidrome-data:/nd:ro \
  neon-core python3 /app/migrate_navidrome.py --source /nd/navidrome.db --target /data/neon-core.db

# 3. Pin the port in .env, so a later plain `docker compose up -d` keeps 4533
#    (an unset NEON_CORE_PORT would silently put Neon-Core back on 4534)
grep -v '^NEON_CORE_PORT=' .env 2>/dev/null > .env.new; echo 'NEON_CORE_PORT=4533' >> .env.new; mv .env.new .env

# 4. Recreate Neon-Core on 4533
ss -ltn | grep -q ':4533 ' && echo "4533 STILL BUSY — stop" || docker compose up -d --force-recreate neon-core
docker port neon-core                      # expect: 4533/tcp -> 0.0.0.0:4533
```

Nothing else changes. nginx, `admin_api`, `fp_gate`, `deezer_api`, Symfonium and neontune all still point at
`172.16.16.246:4533`, which is Neon-Core now. Run §4 with `PORT=4533`.

## 3. Rollback — Neon-Core off, Navidrome back

```sh
docker compose stop neon-core
sed -i 's/^NEON_CORE_PORT=.*/NEON_CORE_PORT=4534/' .env   # back to the rehearsal default
docker start "$ND"
docker port "$ND"                          # expect: 4533/tcp -> 0.0.0.0:4533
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

**4.6 Sidecars still work** (they reach `:4533`, so this applies after cutover only). Delete-track in the admin
UI succeeds, which exercises `getScanStatus` and `startScan`. The fp-gate quarantine page loads (`ping`). The
Deezer page loads (`getScanStatus`).
