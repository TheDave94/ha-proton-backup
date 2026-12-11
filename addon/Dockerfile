# Proton Drive Backup: owns the Proton session, so Home Assistant never does.
FROM node:22-bookworm-slim

# Proton's own CLI is a released binary built on their SDK; it carries the login, the crypto and the
# protocol handling that is otherwise unpublished. `pass` is the credential store it can use inside a
# container, where there is no OS keyring.
# Proton's CLI is a released binary (verified: https://proton.me/download/drive/cli/index.html lists
# 0.9.0 per arch). It carries the sign-in, the crypto and the protocol, none of which is published as a
# package, so it is fetched here rather than reinvented.
ARG TARGETARCH=amd64
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl python3 \
    && rm -rf /var/lib/apt/lists/* \
    && case "$TARGETARCH" in \
         amd64) CLI_ARCH=linux-x64 ;; \
         arm64) CLI_ARCH=linux-arm64 ;; \
         *) echo "unsupported arch: $TARGETARCH" >&2; exit 1 ;; \
       esac \
    && curl -fsSL -o /usr/local/bin/proton-drive \
         "https://proton.me/download/drive/cli/0.9.0/${CLI_ARCH}/proton-drive" \
    && chmod +x /usr/local/bin/proton-drive \
    && /usr/local/bin/proton-drive version

WORKDIR /app
COPY app ./app
# The integration ships inside the app so a single install delivers both halves.
COPY integration ./integration

ENV PYTHONUNBUFFERED=1 \
    PROTON_DRIVE_CACHE_DIR=/data \
    PROTON_DRIVE_CREDENTIALS_STORE=unsafe_file \
    PORT=8099

EXPOSE 8099
CMD ["python3", "/app/app/server.py"]
