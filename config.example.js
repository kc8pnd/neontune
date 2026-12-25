// Neon Tune — local config overrides
// Copy this to config.js and fill in your values.
// config.js is gitignored, but the web server sends it to every visitor:
// anyone who can open the site can read what you put here.

window.NEONTUNE_CONFIG = {
  // Navidrome server URL. Leave as window.location.origin (or empty) so the app
  // talks to Navidrome SAME-ORIGIN through the nginx /rest/ proxy — works over
  // both http (LAN) and https (tunnel). Do NOT hardcode https://nd.kcsmc.io:
  // it is behind Cloudflare Access and breaks fetch with an HTML login page.
  serverUrl: window.location.origin,

  // Soulseek / slskd (optional — can also be set from the UI)
  slskdServer: 'http://your-slskd-server:5030',
  slskdUser: 'your-username',
  slskdPass: 'your-password',

  // Deezer: nothing to configure here. The ARL lives on the neontune-deezer
  // service (set it from the Deezer view) and is never sent to the browser.
};
