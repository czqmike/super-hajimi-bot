#!/bin/bash
set -u

trap "" SIGPIPE

# Preserve NapCat first-boot extraction behavior if needed
if [ ! -f "/app/napcat/napcat.mjs" ] || [ ! -f "/app/napcat/config/napcat.json" ]; then
    cd /app
    unzip -qo NapCat.Shell.zip -d ./NapCat.Shell || exit 1
    mkdir -p napcat/config || exit 1
    if [ ! -f "napcat/napcat.mjs" ]; then
        for item in NapCat.Shell/*; do
            if [ "$item" != "NapCat.Shell/config" ]; then
                cp -rf "$item" napcat/ || exit 1
            fi
        done
    fi
    if [ ! -f "napcat/config/napcat.json" ]; then
        cp -rn NapCat.Shell/config/. napcat/config/ || exit 1
    fi
    rm -rf ./NapCat.Shell
fi

rm -rf "/tmp/.X1-lock"
rm -f "/.dockerenv" "/.dockerinit" "/run/.containerenv" "/run/systemd/container" "/dev/.dockerenv"

: "${NAPCAT_GID:=0}"
: "${NAPCAT_UID:=0}"
usermod -o -u "${NAPCAT_UID}" napcat 2>/dev/null || true
groupmod -o -g "${NAPCAT_GID}" napcat 2>/dev/null || true
usermod -g "${NAPCAT_GID}" napcat 2>/dev/null || true
chown -R "${NAPCAT_UID}:${NAPCAT_GID}" /app/napcat /app/.config/QQ

if [ "${NAPCAT_ENABLE_COREDUMP:-0}" != "1" ]; then
    ulimit -c 0 2>/dev/null || true
    echo 0 > /proc/self/coredump_filter 2>/dev/null || true
fi

gosu napcat Xvfb :1 -screen 0 1080x760x16 +extension GLX +render > /dev/null 2>&1 &
XVFB_PID=$!
sleep 2

export DISPLAY=:1
cd /app/napcat

QQ_PID=""

graceful_shutdown() {
    echo "[graceful-entrypoint] Received shutdown signal, forwarding SIGTERM to QQ (PID=${QQ_PID:-none})..."
    if [ -n "${QQ_PID}" ] && kill -0 "${QQ_PID}" 2>/dev/null; then
        kill -TERM "${QQ_PID}" 2>/dev/null || true
        for _ in $(seq 1 15); do
            if ! kill -0 "${QQ_PID}" 2>/dev/null; then
                break
            fi
            sleep 1
        done
        if kill -0 "${QQ_PID}" 2>/dev/null; then
            echo "[graceful-entrypoint] QQ still exiting after 15s, sending SIGKILL..."
            kill -KILL "${QQ_PID}" 2>/dev/null || true
        fi
        wait "${QQ_PID}" 2>/dev/null || true
    fi
    if [ -n "${XVFB_PID:-}" ] && kill -0 "${XVFB_PID}" 2>/dev/null; then
        kill -TERM "${XVFB_PID}" 2>/dev/null || true
        wait "${XVFB_PID}" 2>/dev/null || true
    fi
    echo "[graceful-entrypoint] Shutdown complete."
    exit 0
}

trap graceful_shutdown TERM INT HUP

if [ -n "${ACCOUNT:-}" ]; then
    gosu napcat /opt/QQ/qq --no-sandbox -q "${ACCOUNT}" &
else
    gosu napcat /opt/QQ/qq --no-sandbox &
fi
QQ_PID=$!

wait "${QQ_PID}"
EXIT_CODE=$?
if [ -n "${XVFB_PID:-}" ] && kill -0 "${XVFB_PID}" 2>/dev/null; then
    kill -TERM "${XVFB_PID}" 2>/dev/null || true
    wait "${XVFB_PID}" 2>/dev/null || true
fi
exit "${EXIT_CODE}"
