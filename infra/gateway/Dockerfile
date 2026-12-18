# Edge gateway image: builds the React UI, then serves it with nginx and proxies /api to the WAF.
# Build context is the repository root (see docker-compose.yml).
FROM node:22-alpine AS ui
WORKDIR /ui
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM nginx:1.28-alpine
# Per-IP request rates (nginx `rate=` syntax); override with environment variables in docker-compose.yml.
ENV EDGE_RATE_GENERAL=20r/s \
    EDGE_RATE_LOGIN=10r/m \
    EDGE_RATE_CHAT=30r/m \
    EDGE_UPSTREAM=waf:8080
# The stock nginx.conf sets keepalive_timeout in http{}; ours (default.conf.template) must be the only one.
RUN sed -i '/^[[:space:]]*keepalive_timeout/d' /etc/nginx/nginx.conf
# nginx's entrypoint renders every *.template in this folder into /etc/nginx/conf.d/.
COPY infra/gateway/templates/ /etc/nginx/templates/
COPY infra/gateway/snippets/ /etc/nginx/snippets/
COPY --from=ui /ui/dist /usr/share/nginx/html
