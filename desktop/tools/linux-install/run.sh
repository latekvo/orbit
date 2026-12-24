#!/usr/bin/env bash
# tests/install on Linux, from any host: installs, login jobs and updates with a real `systemd --user`.
#
#   desktop/tools/linux-install/run.sh [pytest args]
#
# The container is privileged because systemd is its init. The repo is mounted read-only and copied inside.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../../.." && pwd)"
image=orbit-linux-install
docker build -q -t "$image" "$here" >/dev/null
box="$(docker run -d --rm --privileged --tmpfs /run --tmpfs /tmp:exec \
    -v "$repo:/repo:ro" -v orbit-linux-install-home:/home/orbit "$image")"
trap 'docker rm -f "$box" >/dev/null' EXIT
as_user() { docker exec -u orbit -e XDG_RUNTIME_DIR=/run/user/1000 -e HOME=/home/orbit -w /home/orbit "$box" "$@"; }

docker exec "$box" chown orbit: /home/orbit
for _ in $(seq 60); do
    as_user systemctl --user is-system-running 2>/dev/null | grep -Eq "running|degraded" && break
    sleep 0.5
done
as_user systemctl --user --version | head -1
as_user bash -ec '
    rm -rf work && mkdir work
    tar -C /repo --exclude=.venv --exclude=__pycache__ --exclude=.git --exclude=android -cf - . | tar -C work -xf -
    cd work/desktop
    uv sync --frozen --quiet --extra applet
    systemd-analyze --user --version >/dev/null
    export ORBIT_INSTALL=1 DISPLAY=:99 QT_QPA_PLATFORM=offscreen
    uv run --no-sync pytest -p no:cacheprovider tests/install "$@"
' _ "${@:--q}"
