# Polyglot MCP 1.14.0 as an internal translation engine (experimental).
# Build from the repository root:
#   docker build -f deploy/stack/polyglot/Dockerfile -t interpres/polyglot:1.14.0 .
# Versions and checksums of all packages come from package-lock.json; install
# scripts are off.  --permission: Node refuses disk writes and child processes.
FROM node:22-slim

ENV NODE_ENV=production
WORKDIR /app
COPY polyglot_service/package.json polyglot_service/package-lock.json /app/
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund && rm -rf /root/.npm
COPY polyglot_service/server.mjs polyglot_service/gateway.mjs polyglot_service/profiles.mjs polyglot_service/parts.mjs /app/

USER node
EXPOSE 8021
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD ["node", "-e", "fetch('http://127.0.0.1:8021/health').then(r=>process.exit(r.ok?0:1),()=>process.exit(1))"]
ENTRYPOINT ["node", "--permission", "--allow-fs-read=/app", "server.mjs"]
