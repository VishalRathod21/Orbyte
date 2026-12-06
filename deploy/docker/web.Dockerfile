# syntax=docker/dockerfile:1.7
# Nexus `web`: the built SPA behind nginx, which also proxies the API on the same origin.
#
# Build context: ./frontend, plus the named context `webconf` = ./deploy/web
#   docker build -f deploy/docker/web.Dockerfile --build-context webconf=deploy/web frontend
# Both base images are pinned by digest (multi-arch indexes). Nothing from the build stage
# except dist/ reaches the runtime image: no Node.js, no node_modules, no tests, no source.

ARG NODE_IMAGE=node:22-alpine3.24@sha256:1314fb30ec37592d5845e5a160d522c0e680972aa534549940b8d73bde88481a
# The official image (stable branch), not the "unprivileged" repackaging: that one lagged five
# weeks behind a release that fixed critical HTTP/2 and resolver vulnerabilities (G2.19 scan).
# This Dockerfile makes it unprivileged itself: own nginx.conf (pid and temp files in /tmp,
# ports 8080/8443, no `user` directive) and USER 101, the image's `nginx` user.
ARG NGINX_IMAGE=nginx:1.30.8-alpine-slim@sha256:e9eaa7298465eab06d618c51556fdcf3fb5061f9ff40bd28ee898fbd7ee7f900

# ------------------------------------------------------------------------------ build
FROM ${NODE_IMAGE} AS build
WORKDIR /src
ENV CI=1 NPM_CONFIG_UPDATE_NOTIFIER=false NPM_CONFIG_FUND=false

# Dependencies first (cached layer), strictly from the lockfile.
COPY package.json package-lock.json .npmrc ./
RUN --mount=type=cache,target=/root/.npm npm ci --no-audit

# The build takes no environment: the app is same-origin only, so there is no API URL, key or
# other setting to bake in. `npm run size` fails the build over the size budget, on a chunk
# cycle, or if a dev hook, source map, data: URI or local host name reached the output.
#
# BUILD_MODE=e2e is for test stacks only: it keeps the browser-test hooks (window.__nexusDev)
# so the whole Playwright suite can run against this server. Never deploy such an image: it is
# labelled (ai.nexus.web.build-mode), and only that mode skips the size check that rejects it.
ARG BUILD_MODE=production
COPY . .
RUN npm run build -- --mode "${BUILD_MODE}" \
 && if [ "${BUILD_MODE}" = "production" ]; then npm run size; fi

# ------------------------------------------------------------------------------ runtime
FROM ${NGINX_IMAGE} AS runtime
ARG BUILD_MODE=production
LABEL org.opencontainers.image.title="nexus-web" \
      org.opencontainers.image.description="Nexus web server: static SPA and same-origin API proxy" \
      org.opencontainers.image.licenses="Apache-2.0" \
      ai.nexus.web.build-mode="${BUILD_MODE}"

USER root
# Alpine security updates. The pinned nginx image lags behind Alpine's fixes: on 2026-12-05 it
# shipped busybox and OpenSSL (libcrypto3, libssl3) with HIGH findings that already had fixed
# packages, which fails the Trivy gate in CI. Upgrades installed packages only; no index is kept.
RUN apk upgrade --no-cache
# Drop the image's sample site and its entrypoint hooks: entrypoint.sh below is the only startup
# logic, so nothing is rendered or tuned behind its back.
RUN rm -rf /usr/share/nginx/html/* /etc/nginx/conf.d /docker-entrypoint.d /docker-entrypoint.sh
COPY --from=webconf nginx.conf /etc/nginx/nginx.conf
COPY --from=webconf templates/ /etc/nginx/nexus/
COPY --from=webconf --chmod=0555 entrypoint.sh /usr/local/bin/nexus-web-entrypoint
COPY --from=build /src/dist/ /usr/share/nginx/html/
# Orbyte's licence and the third-party notices (copies of the repository's LICENSE and NOTICE).
# The licenses label above names Orbyte's own licence only; third-party components keep theirs.
COPY --chmod=0444 LICENSE NOTICE /usr/share/doc/orbyte/

# Non-root (uid 101, the image's nginx user); works with a read-only root filesystem and a
# writable /tmp (rendered configuration, pid file, temporary request bodies).
USER 101:101
EXPOSE 8080 8443
# SIGQUIT: nginx finishes in-flight requests (bounded by worker_shutdown_timeout), then exits.
STOPSIGNAL SIGQUIT
# Liveness of this server only; it does not depend on the API.
HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=3 \
  CMD wget -q -O /dev/null http://127.0.0.1:8080/_web/healthz || exit 1
ENTRYPOINT ["/usr/local/bin/nexus-web-entrypoint"]
