// Neon Tune — local config overrides
// Copy this to config.js and fill in your values.
// config.js is gitignored, but the web server sends it to every visitor:
// anyone who can open the site can read what you put here.

window.NEONTUNE_CONFIG = {
  // Navidrome server URL (must use HTTPS when the app is served over HTTPS)
  serverUrl: 'https://nd.kcsmc.io',

  // Soulseek / slskd (optional — can also be set from the UI)
  slskdServer: 'http://your-slskd-server:5030',
  slskdUser: 'your-username',
  slskdPass: 'your-password',

  // Deemix / Deezer (optional — can also be set from the UI)
  deemixServer: 'http://your-deemix-server:6595',
};
