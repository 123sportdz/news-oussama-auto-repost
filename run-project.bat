@echo off
REM Run the NEWS OUSSAMA dashboard for one project: run-project.bat <name>
REM (The repo root itself is the original project — use dashboard.bat for it.)
if "%1"=="" (
  echo Usage: run-project.bat ^<project-name^>
  echo Projects:
  python -m src.projects list
  exit /b 1
)
set NEWS_OUSSAMA_PROJECT=%1
python -m src.dashboard
