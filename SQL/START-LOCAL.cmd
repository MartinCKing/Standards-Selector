@echo off
cd /d "%~dp0"
echo Open http://localhost:8766/ in your browser.
echo Press Ctrl+C to stop the local server.
python -m http.server 8766 --bind 127.0.0.1
