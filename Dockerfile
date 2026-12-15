FROM nginx:alpine

# Copy the PWA client files
COPY index.html manifest.json sw.js icon-192.png icon-512.png /usr/share/nginx/html/

# Fix permissions so nginx can serve them
RUN chmod 644 /usr/share/nginx/html/*

# Custom nginx config — single-page app, no directory listing, gzip, Deemix proxy
RUN rm -f /etc/nginx/conf.d/default.conf
COPY <<'EOF' /etc/nginx/conf.d/cyberpunk.conf
server {
    listen       80;
    listen  [::]:80;
    server_name  _;

    root   /usr/share/nginx/html;
    index  index.html;

    gzip on;
    gzip_types text/html text/css application/javascript application/json image/svg+xml;
    gzip_min_length 256;

    location / {
        try_files $uri $uri/ /index.html;
        add_header X-Frame-Options "DENY" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header Referrer-Policy "no-referrer" always;
    }

    location /deemix-api/ {
        proxy_pass http://172.16.16.246:6595/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_cookie_path / /;
        proxy_http_version 1.1;
    }

    location /deezer-api/ {
        proxy_pass https://api.deezer.com/;
        proxy_set_header Host api.deezer.com;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_ssl_name api.deezer.com;
        proxy_ssl_server_name on;
    }

    location = /index.html {
        add_header Cache-Control "no-cache, no-store, must-revalidate";
    }
}
EOF

EXPOSE 80

CMD ["nginx", "-g", "daemon off;"]
