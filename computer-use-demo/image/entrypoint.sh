#!/bin/bash
set -e

./start_all.sh
./novnc_startup.sh

if [ -n "$SESSION_TOKEN" ]; then
    # Only the gateway accepts connections from outside this container.
    export HTTP_SERVER_ADDRESS=127.0.0.1 STREAMLIT_SERVER_ADDRESS=127.0.0.1
    python session_gateway.py > /tmp/session_gateway.log 2>&1 &
fi

python http_server.py > /tmp/server_logs.txt 2>&1 &

STREAMLIT_SERVER_PORT=8501 python -m streamlit run computer_use_demo/streamlit.py > /tmp/streamlit_stdout.log &

echo "✨ Computer Use Demo is ready!"
echo "➡️  Open http://localhost:8080 in your browser to begin"

# Keep the container running
tail -f /dev/null
