FROM nginx:alpine

# Copy the PWA client files. config.js is NOT copied: it is gitignored, is served to every
# visitor, and this image is published publicly by CI. It must never hold a credential (the
# Soulseek login is a Neon-Core setting now). The image ships an empty default
# instead (the client treats a missing/empty NEONTUNE_CONFIG as "no overrides"); the real
# config.js is bind-mounted read-only over it at deploy time (compose.yaml).
COPY index.html manifest.json sw.js icon-192.png icon-512.png /usr/share/nginx/html/
RUN printf '%s\n' '// Default: no overrides. Mount a real config.js (see config.example.js) over this file.' \
      'window.NEONTUNE_CONFIG = {};' > /usr/share/nginx/html/config.js

# Copy the nginx config
COPY cyberpunk.conf /etc/nginx/conf.d/cyberpunk.conf

# Fix permissions so nginx can serve them
RUN chmod 644 /usr/share/nginx/html/*

# Remove default config
RUN rm -f /etc/nginx/conf.d/default.conf

EXPOSE 80

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD wget -q -O /dev/null -T 4 http://127.0.0.1/ || exit 1

CMD ["nginx", "-g", "daemon off;"]