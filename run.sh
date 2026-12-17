#!/usr/bin/env sh
set -eu
cd "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
exec "${PYTHON:-.venv/bin/python}" -m tg_media_dedupe_bot run-bot "$@"
