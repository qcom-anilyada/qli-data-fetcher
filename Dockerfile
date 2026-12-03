FROM python:3.8-slim

# supercronic, not cron: logs each job's stdout/stderr through its own
# structured logger straight to container stdout, and needs no setuid mail
# spool or syslog to behave as PID1.
ARG SUPERCRONIC_VERSION=v0.2.29
ARG SUPERCRONIC_SHA1SUM=cd48d45c4b10f3f0bfdd3a57d054cd05ac96812b
ARG SUPERCRONIC=supercronic-linux-amd64

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && curl -fsSL -o /usr/local/bin/supercronic \
       "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/${SUPERCRONIC}" \
    && echo "${SUPERCRONIC_SHA1SUM}  /usr/local/bin/supercronic" | sha1sum -c - \
    && chmod +x /usr/local/bin/supercronic \
    && apt-get purge -y curl \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN chmod +x docker/entrypoint.sh docker/run-ingest.sh

RUN useradd --create-home --uid 1000 fetcher \
    && chown -R fetcher:fetcher /app
USER fetcher

ENTRYPOINT ["/app/docker/entrypoint.sh"]
