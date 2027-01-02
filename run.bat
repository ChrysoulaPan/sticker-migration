@echo off
rem Double-click to install what is missing and start SyncCollection.
cd /d "%~dp0"

where py >nul 2>nul
if errorlevel 1 (
  echo Python was not found. Install it from https://www.python.org/downloads/ and run this again.
  pause
  exit /b 1
)

echo Installing dependencies...
py -m pip install -q -r requirements.txt
if errorlevel 1 echo WARNING: installing dependencies failed. Trying to start anyway.
py -m playwright install chromium
if errorlevel 1 echo WARNING: Chromium was not installed, so fetching with the browser will not work.

echo Starting SyncCollection. Keep this window open; close it to stop the app.
py -m streamlit run app.py --server.showEmailPrompt false
pause
