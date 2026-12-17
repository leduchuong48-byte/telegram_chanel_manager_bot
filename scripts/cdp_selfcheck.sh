#!/usr/bin/env bash
set -euo pipefail

CDP_HOST="${CDP_HOST:-127.0.0.1}"
CDP_PORT="${CDP_PORT:-9223}"
CDP_TIMEOUT_MS="${CDP_TIMEOUT_MS:-10000}"
VERSION_URL="http://${CDP_HOST}:${CDP_PORT}/json/version"
LIST_URL="http://${CDP_HOST}:${CDP_PORT}/json/list"

curl_timeout_sec=$(( (CDP_TIMEOUT_MS + 999) / 1000 ))
if [ "$curl_timeout_sec" -lt 1 ]; then
  curl_timeout_sec=1
fi

probe_raw=""
health_raw=""
ws_endpoint=""
probe_status="ok"
health_status="ok"
connect_status="ok"
cleanup_status="skipped"
error_message=""

if ! probe_raw="$(curl -sS --max-time "$curl_timeout_sec" "$VERSION_URL")"; then
  probe_status="error"
  connect_status="skipped"
  health_status="skipped"
  error_message="failed to fetch /json/version"
fi

if [ "$probe_status" = "ok" ]; then
  ws_endpoint="$(PROBE_RAW="$probe_raw" CDP_HOST="$CDP_HOST" CDP_PORT="$CDP_PORT" python3 - <<'PY'
import json, os
raw = os.environ.get('PROBE_RAW', '')
host = os.environ.get('CDP_HOST', '127.0.0.1')
port = os.environ.get('CDP_PORT', '9223')
try:
    payload = json.loads(raw)
    ws = str(payload.get('webSocketDebuggerUrl') or '').strip()
    if not ws:
        print('')
        raise SystemExit(0)
    prefixes = ('ws://127.0.0.1:', 'ws://localhost:', 'ws://0.0.0.0:')
    if ws.startswith(prefixes):
        idx = ws.find('/devtools/')
        if idx >= 0:
            ws = f'ws://{host}:{port}' + ws[idx:]
    print(ws)
except Exception:
    print('')
PY
)"
  if [ -z "$ws_endpoint" ]; then
    probe_status="error"
    health_status="skipped"
    connect_status="skipped"
    error_message="webSocketDebuggerUrl missing or invalid"
  fi
fi

targets_total=0
targets_page=0
targets_iframe=0
health_warnings='[]'
if [ "$health_status" = "ok" ]; then
  if ! health_raw="$(curl -sS --max-time "$curl_timeout_sec" "$LIST_URL")"; then
    health_status="error"
    connect_status="skipped"
    error_message="failed to fetch /json/list"
  else
    read -r targets_total targets_page targets_iframe <<<"$(HEALTH_RAW="$health_raw" python3 - <<'PY'
import json, os
raw = os.environ.get('HEALTH_RAW', '[]')
try:
    arr = json.loads(raw)
except Exception:
    arr = []
if not isinstance(arr, list):
    arr = []
total = len(arr)
page = sum(1 for t in arr if str(t.get('type', '')) == 'page')
iframe = sum(1 for t in arr if str(t.get('type', '')) == 'iframe')
print(total, page, iframe)
PY
)"

    health_warnings="$(TOTAL="$targets_total" PAGE="$targets_page" IFRAME="$targets_iframe" python3 - <<'PY'
import json, os
warnings = []
total = int(os.environ.get('TOTAL', '0'))
page = int(os.environ.get('PAGE', '0'))
iframe = int(os.environ.get('IFRAME', '0'))
if total > 80:
    warnings.append('targets_total_exceeds_80')
if page > 20:
    warnings.append('page_targets_exceeds_20')
if iframe > 120:
    warnings.append('iframe_targets_exceeds_120')
print(json.dumps(warnings, ensure_ascii=True))
PY
)"
  fi
fi

if [ "$connect_status" = "ok" ]; then
  if command -v node >/dev/null 2>&1; then
    if ! WS_ENDPOINT="$ws_endpoint" CDP_TIMEOUT_MS="$CDP_TIMEOUT_MS" node -e '
      const url = process.env.WS_ENDPOINT;
      const timeoutMs = Number(process.env.CDP_TIMEOUT_MS || 10000);
      if (!url) process.exit(2);
      const ws = new WebSocket(url);
      const timer = setTimeout(() => { process.exit(3); }, timeoutMs);
      ws.onopen = () => { clearTimeout(timer); ws.close(); process.exit(0); };
      ws.onerror = () => { clearTimeout(timer); process.exit(4); };
    ' >/dev/null 2>&1; then
      connect_status="error"
      error_message="websocket connect failed"
    fi
  else
    connect_status="skipped"
  fi
fi

cleanup_script="${CODEX_HOME:-$HOME/.codex}/skills/cdp/scripts/cleanup_cdp_targets.py"
if [ -f "$cleanup_script" ]; then
  if cleanup_raw="$(CDP_HOST="$CDP_HOST" CDP_PORT="$CDP_PORT" python3 "$cleanup_script" --dry-run 2>/dev/null)"; then
    cleanup_status="ok"
  else
    cleanup_status="error"
    cleanup_raw='{}'
  fi
else
  cleanup_raw='{}'
fi

PROBE_RAW="$probe_raw" HEALTH_RAW="$health_raw" WS_ENDPOINT="$ws_endpoint" PROBE_STATUS="$probe_status" HEALTH_STATUS="$health_status" CONNECT_STATUS="$connect_status" CLEANUP_STATUS="$cleanup_status" VERSION_URL="$VERSION_URL" LIST_URL="$LIST_URL" TOTAL="$targets_total" PAGE="$targets_page" IFRAME="$targets_iframe" HEALTH_WARNINGS="$health_warnings" ERROR_MESSAGE="$error_message" CLEANUP_RAW="$cleanup_raw" CDP_HOST="$CDP_HOST" CDP_PORT="$CDP_PORT" python3 - <<'PY'
import json, os

def parse_json(s, default):
    try:
        return json.loads(s)
    except Exception:
        return default

result = {
    'status': 'ok',
    'host': os.environ.get('CDP_HOST', ''),
    'port': int(os.environ.get('CDP_PORT', '0') or 0),
    'version_url': os.environ.get('VERSION_URL', ''),
    'list_url': os.environ.get('LIST_URL', ''),
    'ws_endpoint': os.environ.get('WS_ENDPOINT', ''),
    'probe': {
        'status': os.environ.get('PROBE_STATUS', 'error'),
        'raw': parse_json(os.environ.get('PROBE_RAW', ''), {}),
    },
    'healthcheck': {
        'status': os.environ.get('HEALTH_STATUS', 'error'),
        'targets': {
            'total': int(os.environ.get('TOTAL', '0') or 0),
            'page': int(os.environ.get('PAGE', '0') or 0),
            'iframe': int(os.environ.get('IFRAME', '0') or 0),
        },
        'warnings': parse_json(os.environ.get('HEALTH_WARNINGS', '[]'), []),
        'raw': parse_json(os.environ.get('HEALTH_RAW', ''), []),
    },
    'connect': {'status': os.environ.get('CONNECT_STATUS', 'error')},
    'cleanup_dry_run': {
        'status': os.environ.get('CLEANUP_STATUS', 'skipped'),
        'raw': parse_json(os.environ.get('CLEANUP_RAW', '{}'), {}),
    },
}

if result['probe']['status'] != 'ok' or result['healthcheck']['status'] not in {'ok', 'skipped'} or result['connect']['status'] == 'error':
    result['status'] = 'error'
    if os.environ.get('ERROR_MESSAGE'):
        result['message'] = os.environ.get('ERROR_MESSAGE')

print(json.dumps(result, ensure_ascii=True))
PY
