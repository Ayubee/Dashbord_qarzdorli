@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -c "import openpyxl" 2>nul || pip install -r requirements.txt
start "" http://localhost:8090
python -u server.py
pause
