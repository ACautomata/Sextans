FROM node:22-alpine AS build

RUN corepack enable
WORKDIR /app

COPY package.json pnpm-workspace.yaml pnpm-lock.yaml ./
COPY packages/admin-api-client/package.json ./packages/admin-api-client/package.json
COPY apps/admin/package.json ./apps/admin/package.json

RUN pnpm install --frozen-lockfile

COPY packages/admin-api-client ./packages/admin-api-client
COPY apps/admin ./apps/admin

RUN pnpm --filter @sextans/admin build

FROM nginx:1.27-alpine

COPY deploy/compose/nginx/admin.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/apps/admin/dist /usr/share/nginx/html

EXPOSE 80
