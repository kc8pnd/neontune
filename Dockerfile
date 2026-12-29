FROM nginx:alpine

# Copy the PWA client files
COPY config.js index.html manifest.json sw.js icon-192.png icon-512.png /usr/share/nginx/html/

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