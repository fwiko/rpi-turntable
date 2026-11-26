
FROM debian:bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends icecast2 media-types \
    && rm -rf /var/lib/apt/lists/* \
    && chown -R icecast2:icecast /etc/icecast2 /var/log/icecast2

COPY entrypoint.sh /entrypoint.sh
RUN sed -i 's/\r$//' /entrypoint.sh

USER icecast2

EXPOSE 8000

ENTRYPOINT ["/bin/sh", "/entrypoint.sh"]

