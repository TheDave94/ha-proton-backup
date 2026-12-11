# Proton Drive Backup: owns the Proton session, so Home Assistant never does.
FROM node:22-bookworm-slim

# Proton's own CLI is a released binary built on their SDK; it carries the login, the crypto and the
# protocol handling that is otherwise unpublished. `pass` is the credential store it can use inside a
# container, where there is no OS keyring.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl gnupg pass python3 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY app ./app

ENV PYTHONUNBUFFERED=1 \
    PROTON_DRIVE_CACHE_DIR=/data/cache \
    PROTON_DRIVE_CREDENTIALS_STORE=pass \
    GNUPGHOME=/data/gnupg \
    PASSWORD_STORE_DIR=/data/pass \
    PORT=8099

EXPOSE 8099
CMD ["python3", "/app/app/server.py"]
