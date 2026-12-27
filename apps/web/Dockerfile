FROM node:22-alpine AS build

RUN corepack enable
WORKDIR /app

COPY package.json pnpm-workspace.yaml pnpm-lock.yaml ./
COPY packages/api-client/package.json ./packages/api-client/package.json
COPY apps/web/package.json ./apps/web/package.json

ENV OPENUI_TELEMETRY_DISABLED=1 DO_NOT_TRACK=1
RUN pnpm install --frozen-lockfile

COPY packages/api-client ./packages/api-client
COPY apps/web ./apps/web

RUN pnpm --filter @sextans/web build

FROM nginx:1.27-alpine

COPY deploy/compose/nginx/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/apps/web/dist /usr/share/nginx/html

EXPOSE 80
