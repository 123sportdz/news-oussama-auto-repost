#!/bin/sh
# Run the NEWS OUSSAMA dashboard for one project: ./run-project.sh <name>
# (The repo root itself is the original project — use the dashboard directly for it.)
if [ -z "$1" ]; then
  echo "Usage: ./run-project.sh <project-name>"
  python3 -m src.projects list
  exit 1
fi
NEWS_OUSSAMA_PROJECT="$1" exec python3 -m src.dashboard
