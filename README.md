# NEON●TUNE — Cyberpunk Navidrome Client

A single-file, cyberpunk-themed web client for [Navidrome](https://www.navidrome.org/) (Subsonic API). All CSS + JS embedded in one HTML file — no build tools, no frameworks.

![Screenshot](https://img.shields.io/badge/theme-cyberpunk-00f0ff)
![Size](https://img.shields.io/badge/single%20file-~64KB-brightgreen)

## Features

- **Login** — server URL + API key, saved to localStorage
- **Home** — Most Played songs (tracklist), New Releases (album grid), Favorites (starred songs)
- **Artists** — alphabetical index A–Z with artist cards
- **Album Detail** — cover art, metadata, tracklist with play counts
- **Search** — debounced input, results grouped by artists/albums/songs
- **Playlists** — list + detail with playable tracklists
- **Now Playing Bar** — cover art, prev/play/next, volume, seekable progress, ReplayGain toggle
- **Audio Queue** — play from any track, auto-advance through queue
- **Scrobbling** — auto-submits plays to Navidrome on track end / skip past 60%
- **ReplayGain** — volume normalization via track/album gain tags (toggle on/off in player bar)

## Cyberpunk Theme

- `#0a0a1a` → `#1a1a2e` gradient background
- JetBrains Mono font (Google Fonts CDN)
- Neon cyan (`#00f0ff`), magenta (`#ff00aa`), amber (`#ffaa00`)
- Glassmorphism cards, scanline overlay, custom scrollbar
- Animated neon glow on hero title

## Usage

1. Open `index.html` in any browser
2. Enter your Navidrome server URL + API key
3. Credentials are saved in localStorage for next time

### Docker Deployment

```bash
docker build -t neontune .
docker run -d --name neontune --restart unless-stopped -p 8082:80 neontune
```

## API

Uses the [Subsonic API](http://www.subsonic.org/pages/api.jsp) (v1.16.1) via Navidrome's `/rest/` endpoint. All calls include `?v=1.16.1&c=cyberpunk-client&f=json&apiKey=KEY`.

## License

MIT