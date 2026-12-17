#!/bin/bash
echo "starting noVNC"

listen=6080
if [ -n "$SESSION_TOKEN" ]; then
    listen=127.0.0.1:6080
fi

# Start noVNC with explicit websocket settings
/opt/noVNC/utils/novnc_proxy \
    --vnc localhost:5900 \
    --listen $listen \
    --web /opt/noVNC \
    > /tmp/novnc.log 2>&1 &

# Wait for noVNC to start
timeout=10
while [ $timeout -gt 0 ]; do
    if netstat -tuln | grep -q ":6080 "; then
        break
    fi
    sleep 1
    ((timeout--))
done

echo "noVNC started successfully"
