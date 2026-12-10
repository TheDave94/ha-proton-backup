# Proton Drive sidecar: owns the session, exposes four HTTP operations to Home Assistant.
FROM node:22-bookworm-slim

# The CLI is downloaded from Proton, not built here: it embeds Bun, the SDK, the crypto modules and
# the credential-store glue that is not published as a package.
ARG PROTON_CLI_URL=https://proton.me/download/drive/cli/index.html
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl pass gnupg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY package.json ./
COPY src ./src

# Mount a volume at /data and run `proton-drive auth login` once inside it:
#   docker run -it -v proton-session:/data --entrypoint proton-drive image auth login
ENV PROTON_DRIVE_CACHE_DIR=/data/cache \
    PROTON_DRIVE_CREDENTIALS_STORE=pass \
    GNUPGHOME=/data/gnupg \
    PASSWORD_STORE_DIR=/data/pass \
    PORT=8787

EXPOSE 8787
CMD ["node", "src/index.mjs"]
