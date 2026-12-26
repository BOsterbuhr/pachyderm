# Local pilot. See README.md for the two generated source contexts.
FROM node:22-bookworm-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS node
WORKDIR /app

FROM node AS frontend
WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm ci --ignore-scripts --no-fund --no-audit
COPY .env.production ../
COPY frontend/ ./
COPY --from=protos / /src/typescript/
COPY --from=schemas / /src/internal/jsonschema/pps_v2/
RUN REACT_APP_RUNTIME_DISABLE_TELEMETRY=true REACT_APP_RUNTIME_AGENT_REVIEW=true REACT_APP_RUNTIME_AGENTS=true npm run build

FROM node AS backend
WORKDIR /app/backend
COPY backend/package*.json ./
RUN npm ci --ignore-scripts --no-fund --no-audit
COPY backend/ ./
RUN npm run build && npm prune --omit=dev --ignore-scripts --no-fund --no-audit

FROM node
WORKDIR /app/backend
ENV NODE_ENV=production NODE_PATH=/app/backend/dist GRAPHQL_PORT=3000 REACT_APP_RUNTIME_DISABLE_TELEMETRY=true
COPY --from=backend /app/backend/package.json ./
COPY --from=backend /app/backend/node_modules ./node_modules
COPY --from=backend /app/backend/dist ./dist
COPY --from=frontend /app/frontend/build /app/frontend/build
RUN PACHD_ADDRESS=127.0.0.1:30650 node -r module-alias/register -e "require('./dist/index.js'); process.exit(0)"
USER 1000:1000
EXPOSE 3000
CMD ["node","-r","module-alias/register","dist/index.js"]
