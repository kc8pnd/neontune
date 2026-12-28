// Neon Tune — local config overrides
// Copy this to config.js and fill in your values.
// config.js is gitignored, but the web server sends it to every visitor:
// anyone who can open the site can read what you put here.

window.NEONTUNE_CONFIG = {
  // No server address: the app always talks to its own server, same-origin,
  // through the nginx /rest/ proxy. A serverUrl here is ignored.

  // Soulseek / slskd (optional — can also be set from the UI)
  slskdServer: 'http://your-slskd-server:5030',
  slskdUser: 'your-username',
  slskdPass: 'your-password',

  // Deezer: nothing to configure here. The ARL lives on the neontune-deezer
  // service (set it from the Deezer view) and is never sent to the browser.
};
