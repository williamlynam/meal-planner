#!/bin/sh
# Start the virtual screen Chrome needs, then the planner.
set -eu
if ! [ -w "$HOME" ]; then
    echo "The planner can't write to its data folder. On the server, run: sudo chown -R $(id -u):$(id -g) data" >&2
    exit 1
fi
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99      # left over when the container restarts
# No VNC password: it only listens inside the container, and the planner's own
# password guards the way to it (mealagent/server.py).
Xvnc :99 -geometry 1280x800 -depth 24 -rfbport "$MEALAGENT_VNC_PORT" -localhost -SecurityTypes None \
    -AlwaysShared > /tmp/screen.log 2>&1 &
for _ in 1 2 3 4 5 6 7 8 9 10; do
    [ -S /tmp/.X11-unix/X99 ] && break
    sleep 0.5
done
openbox > /dev/null 2>&1 &
exec "$@"
