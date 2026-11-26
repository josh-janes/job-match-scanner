@echo off
title Job Match Scanner
rem Runs today's scan inside WSL and opens the digest. Double-click it in the project folder,
rem or copy it anywhere (e.g. the desktop) and set REPO below to the project folder.
set "REPO=%~dp0."
rem set "REPO=C:\path\to\job_scrape"

echo Job Match Scanner: fetching feeds, scoring matches and building today's digest.
echo This usually takes 3 to 6 minutes. Leave this window open.
echo.
wsl.exe --cd "%REPO%" -e bash -lc "UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=$HOME/.venvs/job-match-scanner $HOME/.local/bin/uv run --extra local --extra claude jobscan run --open"
if errorlevel 1 (
  echo.
  echo The run failed. Read the error above, or see logs\jobscan.log in the project folder.
) else (
  echo.
  echo Done. Today's digest opened in your browser.
)
echo.
pause
