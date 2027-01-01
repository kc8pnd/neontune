# NEON●TUNE — Cyberpunk Music Client

A single-file, cyberpunk-themed web client for the music server, Neon-Core (Subsonic API). Everyone signs in with their own account and gets their own favorites, playlists and play counts. All CSS + JS is embedded in one HTML file — no build tools, no frameworks.

![Theme](https://img.shields.io/badge/theme-cyberpunk-00f0ff)
![Size](https://img.shields.io/badge/single%20file-~100KB-brightgreen)

## Features

- **Per-user login** — sign in with your username and password; no server address, API key or shared account
- **Profile** — select your name in the sidebar to see your profile, change your picture or your password
- **Home** — your Most Played tracks and Favorites, plus Recent and Random Albums
- **Search** — finds artists, albums and tracks as you type
- **Most Played** — your top 50 tracks, updated as you listen
- **Favorites** — star albums, or tracks from Search, Most Played, Latest Tracks and the player bar
- **Latest Tracks** — the newest tracks in the library
- **Latest Artists** — artists with the newest albums in the library
- **Albums, Artists and Playlists** — browse the library, with an A–Z artist index
- **Player bar** — cover art, previous/play/next, seek, volume and a favorite button; appears when you play something
- **ReplayGain** — the RG button evens out volume between tracks; it follows the ReplayGain preference in your profile
- **Play counts** — a track counts as played for the signed-in user once it passes 60%
- **Soulseek** — search and download through your own [slskd](https://github.com/slskd/slskd) server (optional); results are grouped by album and track, with the users who have each one, and show MP3s by default

## Getting Started

You need an account on the music server. NEON●TUNE always connects to its own server (same origin, through nginx), so there is no address to enter.

1. Open NEON●TUNE in a browser (see [Deployment](#deployment))
2. Enter your username and password
3. Select **Connect**

You stay signed in on that browser until you select **Switch user**.

## Users

NEON●TUNE has no accounts of its own. Accounts live on the music server, and each person signs in with their own account. Everyone can change their own password, picture, display name, email and playback preferences (maximum bitrate, ReplayGain, private listening) — in the client's profile panel or on the server's own PROFILE page.

| Separate for each user | Shared by everyone |
| --- | --- |
| Favorites | Music library |
| Play counts and Most Played | Latest Tracks and Latest Artists |
| Playlists (plus any others made public) | slskd server, if you use one |

- **Switching users:** **Switch user** signs you out, stops the music and clears your data from the page. Tabs in the same browser share one login, so use a private window or another browser for two people at once.
- **Refresh:** reloads your library and lists. For admins, it also starts a library scan.
- **Upgrading from the API key version:** everyone signs in again once. The old version did everything as `admin`, so earlier favorites and plays stay on that account. `apiKey` in `config.js` is no longer used, so remove it.

### Security

- Your password is sent once, at sign-in, and never saved in the browser. The server answers with a
  session cookie (`neon_session`, `HttpOnly`, `SameSite=Strict`, 30 days, renewed while you use it,
  at most 90 days). Page scripts cannot read it; `localStorage` keeps only your username.
- **Switch user** ends the session on the server. Changing your password signs out your other browsers.
- The server stores passwords as one-way **scrypt** hashes: a copy of its database reveals no password.
- If NEON●TUNE or the music server can be reached from outside your network, serve both over HTTPS
  (the cookie is then marked `Secure`).

### Other apps (Symfonium, DSub, …)

The server does not accept Subsonic **token** authentication (`t`/`s` = salted MD5): that scheme
needs the password stored in a reversible form. It answers token logins with the standard
`Error 41` ("Token authentication not supported for LDAP users"), and apps fall back to sending the
password (`p=`). In **Symfonium**, turn on **Legacy authentication** in the server settings.
Use HTTPS when the app connects from outside your network, since the password is then in each
request. API keys (`apiKey`) keep working.

## Deployment

### Docker Compose

```bash
git clone https://github.com/kc8pnd/neontune.git
cd neontune
docker compose up -d --build
```

Then open `http://your-server:8082`. To update, run `git pull` and the last command again.

### Dockhand

Create a stack **From Git** with this repository, branch `master` and compose file `compose.yaml`. Turn on **Build images on deploy**, otherwise syncing keeps running the old image. After that, **Sync from Git** installs updates.

### Docker

```bash
docker build -t neontune .
docker run -d --name neontune --restart unless-stopped -p 8082:80 neontune
```

### Admin: deleting tracks

Admins see a 🗑 button on each track in an album's tracklist and in the **Tracks** section of Search. It asks for confirmation, then deletes the audio file from the server, removes any folders left empty, and starts a library scan. **This cannot be undone.** Other users never see the button.

Admin status comes from the server at every sign-in and is never saved in the browser. The delete service checks it again against the server (admin-only `getScanStatus`) with the user's own session cookie before it touches any file, and refuses any path outside the music folder. The same holds for the quarantine actions and the Deezer ARL update.

Deleting needs a second container, `neontune-admin` (`admin_api.py`, Python standard library only), listening on port 9099 with the music library mounted read-write at `/music`. The neontune nginx forwards `/admin-api/` to it by container name on the compose network (`http://neontune-admin:9099/`, see `cyberpunk.conf`); the port is not published on the host.

```bash
docker build -t neontune-admin:latest -f admin_api.Dockerfile .
docker run -d --name neontune-admin --restart unless-stopped -p 9099:9099 \
  -v /mnt/music/media:/music:rw neontune-admin:latest
```

Settings (environment variables): `ADMIN_API_PORT` (default `9099`), `MUSIC_ROOT` (default `/music`), `NAVIDROME_URL` (the music server's address; the variable keeps its old name, default `http://neon-core:4533`, this stack's service name — set it to your server's address). Each deletion is logged with its path; see `docker logs neontune-admin`.

## Configuration (optional)

To pre-fill the Soulseek settings, copy `config.example.js` to `config.js` and put it next to `index.html`. The Docker image doesn't include it, so mount it at `/usr/share/nginx/html/config.js`.

Anyone who can open the site can read `config.js`, so don't put passwords in it unless you trust everyone who has access.

## API

Uses the [Subsonic API](http://www.subsonic.org/pages/api.jsp) (v1.16.1) through the server's `/rest/` endpoint, and the server's own JSON API (reached as `/neon-api/`) for sign-in and the profile panel:

```
POST /neon-api/login   {"username", "password"}  → user doc + Set-Cookie: neon_session=…
GET  /neon-api/session                            → user doc, or 401 (show the sign-in screen)
POST /neon-api/logout                             → ends the session, expires the cookie
GET  /rest/<endpoint>?v=1.16.1&c=cyberpunk-client&f=json     (no u/t/s: the cookie authenticates)
```

Every request is made as the signed-in user by the session cookie. Requests that change something
send the header `X-Neon-Session: 1`; the server refuses cookie-authenticated changes without it (CSRF guard).
Streams and cover art (`<audio>`, `<img>`) need nothing but the cookie.

## Themes

Four selectable palettes, switched from the **Theme** row in the sidebar footer — each swatch shows its own
accent colour, and the choice is remembered per device (it applies before first paint, so there is no flash).

| Theme | Palette |
|---|---|
| **neon** (default) | cyan `#00f0ff`, magenta `#ff00aa`, amber `#ffaa00` on `#0a0a1a` |
| **amber** | amber CRT — `#ffb000`, `#ff7a00`, `#ffe066` on `#0d0a05` |
| **synthwave** | magenta `#ff2fd0`, cyan `#00e5ff`, yellow `#ffd400` on `#12001f` |
| **matrix** | green phosphor — `#33ff77`, `#00c853`, `#b6ff00` on `#04120a` |

Every colour is a CSS custom property (`--primary`, `--secondary`, `--accent`, `--text`, … plus their `-rgb`
triplets for the translucent tints), so a theme is one `html[data-theme="…"]` block. JetBrains Mono
throughout (Google Fonts CDN), glassmorphism cards, scanline overlay, custom scrollbar, animated neon glow on
the hero title.

## Built with AI agents

This project is written by a two-model workflow. The human owner sets direction and makes the calls; two AI
agents do the work:

| Role | Agent | Model |
|---|---|---|
| Orchestration — specs, review, deployment, verification | Hermes Agent ("Giga") | `deepseek/deepseek-v4.1-flash` (OpenRouter) |
| Implementation — application code, tests, refactors | Claude Code 2.1.351 (headless CLI, LXC container) | `claude-opus-5-5` |

The loop is deliberately not "ask a model to write code". The orchestrator writes a written spec, the
implementer changes the code **and its tests**, and the orchestrator then reviews the diff, runs the full test
suite and verifies the result against the running deployment before anything is committed. A claim is not
accepted because a model made it — it is checked with a test run, a `grep`, a real request or a browser.

## License

MIT
