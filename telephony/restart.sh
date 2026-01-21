#!/bin/bash
# Restart Telephony Server for Artemis-Gemini2.5
# Usage: ./restart.sh

echo "🛑 Stopping server on port 8085..."
lsof -ti :8085 | xargs kill -9 2>/dev/null
sleep 2

echo "🚀 Starting server..."
cd /home/info/Artemis-Gemini2.5/telephony
nohup ../venv/bin/python main.py > /tmp/telephony.log 2>&1 &

sleep 3

if lsof -i :8085 | grep -q python; then
    echo "✅ Server restarted successfully on port 8085"
    echo "📋 PID: $(lsof -ti :8085)"
    echo "📄 Logs: tail -f /tmp/telephony.log"
else
    echo "❌ Server failed to start. Check logs: tail -20 /tmp/telephony.log"
fi
