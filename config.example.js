// Neon Tune — local config overrides
// Copy this to config.js and fill in your values.
// config.js is gitignored, but the web server sends it to every visitor:
// anyone who can open the site can read what you put here.

window.NEONTUNE_CONFIG = {
  // No server address: the app always talks to its own server, same-origin,
  // through the nginx /rest/ proxy. A serverUrl here is ignored.

  // Neon-Core admin UI base URL for the admin-only "Settings" sidebar link
  // (optional). Leave unset to use '/core', the same-origin nginx proxy to the
  // Core; set it only for a Core that is not reachable through that proxy.
  // coreUrl: 'http://your-server:4533',

  // Soulseek / slskd: nothing to configure here. The slskd address and login (or
  // API key) are Neon-Core settings (admin only); the Core signs in to slskd itself
  // and the browser never receives the credential or slskd's session token.

  // Deezer: nothing to configure here. The ARL lives on the neontune-deezer
  // service (set it from the Deezer view) and is never sent to the browser.
};
