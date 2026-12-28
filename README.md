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

- Your password is never saved. The browser keeps a salted login token in `localStorage`.
- That token works as a login until your password changes, so use **Switch user** on shared computers.
- If NEON●TUNE or the music server can be reached from outside your network, serve both over HTTPS.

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

Admin status is checked at every sign-in (the server's admin-only `getScanStatus`) and is never saved in the browser. The delete service checks it again against the server with the user's own login token before it touches any file, and refuses any path outside the music folder.

Deleting needs a second container, `neontune-admin` (`admin_api.py`, Python standard library only), listening on port 9099 with the music library mounted read-write at `/music`. The neontune nginx forwards `/admin-api/` to it (`http://172.16.16.246:9099/`, see `cyberpunk.conf`).

```bash
docker build -t neontune-admin:latest -f admin_api.Dockerfile .
docker run -d --name neontune-admin --restart unless-stopped -p 9099:9099 \
  -v /mnt/music/media:/music:rw neontune-admin:latest
```

Settings (environment variables): `ADMIN_API_PORT` (default `9099`), `MUSIC_ROOT` (default `/music`), `NAVIDROME_URL` (the music server's address; the variable keeps its old name, default `http://172.16.16.246:4533`). Each deletion is logged with its path; see `docker logs neontune-admin`.

## Configuration (optional)

To pre-fill the Soulseek settings, copy `config.example.js` to `config.js` and put it next to `index.html`. The Docker image doesn't include it, so mount it at `/usr/share/nginx/html/config.js`.

Anyone who can open the site can read `config.js`, so don't put passwords in it unless you trust everyone who has access.

## API

Uses the [Subsonic API](http://www.subsonic.org/pages/api.jsp) (v1.16.1) through the server's `/rest/` endpoint, and the server's own `/api/profile*` JSON endpoints (reached as `/neon-api/`) for the profile panel. Every request is made as the signed-in user with token authentication:

```
?v=1.16.1&c=cyberpunk-client&f=json&u=USER&t=TOKEN&s=SALT
```

`TOKEN` is `md5(password + salt)`, with a random salt created at each sign-in.

## Theme

- `#0a0a1a` → `#1a1a2e` gradient background
- JetBrains Mono font (Google Fonts CDN)
- Neon cyan (`#00f0ff`), magenta (`#ff00aa`), amber (`#ffaa00`)
- Glassmorphism cards, scanline overlay, custom scrollbar
- Animated neon glow on hero title

## License

MIT
