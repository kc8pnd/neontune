# NEON●TUNE — Cyberpunk Navidrome Client

A single-file, cyberpunk-themed web client for [Navidrome](https://www.navidrome.org/) (Subsonic API). All CSS + JS embedded in one HTML file — no build tools, no frameworks.

![Screenshot](https://img.shields.io/badge/theme-cyberpunk-00f0ff)
![Size](https://img.shields.io/badge/single%20file-~64KB-brightgreen)

## Features

- **Multi-user login** — sign in with your Navidrome username and password; favorites, playlists and play counts are your own
- **Home** — Most Played songs (tracklist), New Releases (album grid), Favorites (starred songs)
- **Artists** — alphabetical index A–Z with artist cards
- **Album Detail** — cover art, metadata, tracklist with play counts
- **Search** — debounced input, results grouped by artists/albums/songs
- **Playlists** — list + detail with playable tracklists
- **Now Playing Bar** — cover art, prev/play/next, volume, seekable progress, ReplayGain toggle
- **Audio Queue** — play from any track, auto-advance through queue
- **Scrobbling** — reports plays to Navidrome as the signed-in user once a track passes 60%
- **ReplayGain** — volume normalization via track/album gain tags (toggle on/off in player bar)

## Cyberpunk Theme

- `#0a0a1a` → `#1a1a2e` gradient background
- JetBrains Mono font (Google Fonts CDN)
- Neon cyan (`#00f0ff`), magenta (`#ff00aa`), amber (`#ffaa00`)
- Glassmorphism cards, scanline overlay, custom scrollbar
- Animated neon glow on hero title

## Usage

1. Open `index.html` in any browser
2. Enter your Navidrome server URL, username and password
3. You stay signed in on that browser until you choose **Switch user**

### Users

Accounts are managed in Navidrome itself (Settings → Users, as an admin). Each person signs in to NEON●TUNE with their own account.

Your password is never saved. The browser keeps a salted login token in localStorage, which works until you change your Navidrome password, so use **Switch user** to sign out on shared computers. Serve both NEON●TUNE and Navidrome over HTTPS if they are reachable from outside your network.

### Docker Deployment

```bash
docker build -t neontune .
docker run -d --name neontune --restart unless-stopped -p 8082:80 neontune
```

## API

Uses the [Subsonic API](http://www.subsonic.org/pages/api.jsp) (v1.16.1) via Navidrome's `/rest/` endpoint. All calls include `?v=1.16.1&c=cyberpunk-client&f=json&u=USER&t=TOKEN&s=SALT`, where `TOKEN` is `md5(password + salt)`.

## License

MIT