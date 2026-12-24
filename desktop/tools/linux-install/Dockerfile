# Linux with systemd as PID 1 and a user that has a real `systemd --user`, for tests/install.
FROM debian:trixie-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends systemd systemd-sysv dbus dbus-user-session procps ca-certificates \
        curl bash libegl1 libgl1 libxkbcommon0 libfontconfig1 libglib2.0-0 libdbus-1-3 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -s /bin/bash orbit \
    && mkdir -p /var/lib/systemd/linger && touch /var/lib/systemd/linger/orbit
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
