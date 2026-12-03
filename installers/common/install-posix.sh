#!/usr/bin/env bash
# Shared per-user lifecycle for the Linux and macOS front doors.
set -Eeuo pipefail

ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
ENTRY="${GOVAI_INSTALLER_ENTRY:-$ROOT/installers/common/install-posix.sh}"
PLATFORM="${GOVAI_INSTALL_PLATFORM:-$(uname -s | tr '[:upper:]' '[:lower:]')}"
PYTHON="${GOVAI_PYTHON:-}"
ACTION=menu
SOURCE="$ROOT"
COMPONENTS=(agent)
CLIENTS=(codex claude)
COMPONENT_SET=0
CLIENT_SET=0
ALIASES=0
NO_SERVICE=0
NO_START=0
PURGE_CONFIG=0
PURGE_DATA=0
PROFILE_PATH="${GOVAI_PROFILE:-}"
ADMIN_EMAIL=admin@local

if [ -z "$PYTHON" ]; then
  if command -v python3 >/dev/null 2>&1; then PYTHON=python3
  elif command -v python >/dev/null 2>&1; then PYTHON=python
  else printf 'Python 3 no está instalado.\n' >&2; exit 127
  fi
fi

case "$PLATFORM" in
  darwin|mac|macos) PLATFORM=macos ;;
  linux) PLATFORM=linux ;;
  *) printf 'Plataforma POSIX no soportada: %s\n' "$PLATFORM" >&2; exit 2 ;;
esac

if [ "$PLATFORM" = macos ]; then
  STATE_DIR="${GOVAI_STATE_DIR:-$HOME/Library/Application Support/governance-ai}"
  DEFAULT_PROFILE="$HOME/.zshrc"
else
  STATE_DIR="${GOVAI_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/governance-ai}"
  DEFAULT_PROFILE="$HOME/.bashrc"
fi
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/governance-ai"
ENV_FILE="$CONFIG_DIR/env"
PROFILE_PATH="${PROFILE_PATH:-$DEFAULT_PROFILE}"
PID_FILE="$STATE_DIR/proxy.pid"
UI_PID_FILE="$STATE_DIR/ui.pid"

info() { printf '  [govai] %s\n' "$*"; }
die() { printf 'govai: %s\n' "$*" >&2; exit 1; }

set_components() {
  [ "$COMPONENT_SET" -eq 1 ] || { COMPONENTS=(); COMPONENT_SET=1; }
  IFS=',' read -r -a values <<< "$1"
  COMPONENTS+=("${values[@]}")
}

set_clients() {
  [ "$CLIENT_SET" -eq 1 ] || { CLIENTS=(); CLIENT_SET=1; }
  IFS=',' read -r -a values <<< "$1"
  CLIENTS+=("${values[@]}")
}

if [ $# -gt 0 ] && [[ "$1" != --* ]]; then ACTION="$1"; shift; fi
ACTION_OPTIONS=("$@")
while [ $# -gt 0 ]; do
  case "$1" in
    --component) shift; set_components "${1:?falta valor para --component}" ;;
    --client) shift; set_clients "${1:?falta valor para --client}" ;;
    --source) shift; SOURCE="${1:?falta valor para --source}" ;;
    --python) shift; PYTHON="${1:?falta valor para --python}" ;;
    --profile) shift; PROFILE_PATH="${1:?falta valor para --profile}" ;;
    --admin-email) shift; ADMIN_EMAIL="${1:?falta valor para --admin-email}" ;;
    --aliases) ALIASES=1 ;;
    --no-service) NO_SERVICE=1 ;;
    --no-start) NO_START=1 ;;
    --purge-config) PURGE_CONFIG=1 ;;
    --purge-data) PURGE_DATA=1 ;;
    --all) COMPONENTS=(agent ui server); COMPONENT_SET=1 ;;
    --developer) COMPONENTS=(agent ui); COMPONENT_SET=1 ;;
    --organization) COMPONENTS=(server); COMPONENT_SET=1 ;;
    --menu) ACTION=menu ;;
    -h|--help) ACTION=help ;;
    *) die "opción desconocida: $1" ;;
  esac
  shift
done

lifecycle() { "$PYTHON" "$ROOT/installers/common/lifecycle.py" "$@"; }

json_field() {
  GOVAI_RESULT_JSON="$1" "$PYTHON" -c \
    'import json,os,sys; v=json.loads(os.environ["GOVAI_RESULT_JSON"]); x=v.get(sys.argv[1], ""); print(x[0] if isinstance(x,list) and x else x)' "$2"
}

setting() {
  PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}" "$PYTHON" -c \
    'import sys; from governance_ai.core.platform import merged_environment; print(merged_environment(strict=True).get(sys.argv[1], sys.argv[2]))' "$1" "$2"
}

credentials_ready() {
  [ -n "$(setting LANGFUSE_PUBLIC_KEY '')" ] \
    && [ -n "$(setting LANGFUSE_SECRET_KEY '')" ]
}

installed_command() {
  local status current old_pythonpath code
  status="$(lifecycle status)"
  [ "$(json_field "$status" installed)" = True ] || die 'GovernanceAIAdvisor no está instalado'
  current="$(json_field "$status" install_root)/current"
  old_pythonpath="${PYTHONPATH:-}"
  PYTHONPATH="$current/src${old_pythonpath:+:$old_pythonpath}" "$PYTHON" -m governance_ai.cli "$@" || {
    code=$?; return "$code"
  }
}

install_env() {
  mkdir -p "$CONFIG_DIR"
  chmod 700 "$CONFIG_DIR"
  if [ ! -f "$ENV_FILE" ]; then
    printf '%s\n' \
      'LANGFUSE_PUBLIC_KEY=' \
      'LANGFUSE_SECRET_KEY=' \
      'LANGFUSE_HOST=https://cloud.langfuse.com' \
      'LANGFUSE_PROXY_URL=http://127.0.0.1:4318/v1/traces' \
      'PROXY_COST_ONLY=1' \
      'GOVAI_LANGFUSE_MONTHLY_UNIT_LIMIT=50000' \
      'GOVAI_ADMIN_PASSWORD=' > "$ENV_FILE"
  fi
  chmod 600 "$ENV_FILE"
  for f in "$CONFIG_DIR"/*.toml; do
    if [ -f "$f" ]; then chmod 600 "$f"; fi
  done
  if [ -d "$CONFIG_DIR/backups" ]; then chmod 700 "$CONFIG_DIR/backups"; fi
}

shell_quote() {
  local value="${1//\'/\'\\\'\'}"
  printf "'%s'" "$value"
}

install_profile() {
  local begin='# >>> governance-ai >>>' end='# <<< governance-ai <<<' tmp shim quoted_shim quoted_bin
  shim="$1"
  quoted_shim="$(shell_quote "$shim")"
  quoted_bin="$(shell_quote "$(dirname -- "$shim")")"
  mkdir -p "$(dirname -- "$PROFILE_PATH")"
  touch "$PROFILE_PATH"
  tmp="$(mktemp)"
  awk -v b="$begin" -v e="$end" '$0==b {skip=1; next} $0==e {skip=0; next} !skip {print}' \
    "$PROFILE_PATH" > "$tmp"
  printf '%s\n' "$begin" "export PATH=$quoted_bin:\$PATH" >> "$tmp"
  if [ "$ALIASES" -eq 1 ]; then
    printf '%s\n' \
      "govai-claude() { $quoted_shim launch claude \"\$@\"; }" \
      "govai-codex() { $quoted_shim launch codex \"\$@\"; }" >> "$tmp"
  fi
  printf '%s\n' "$end" >> "$tmp"
  mv "$tmp" "$PROFILE_PATH"
}

remove_profile() {
  [ -f "$PROFILE_PATH" ] || return 0
  local tmp
  tmp="$(mktemp)"
  awk '$0=="# >>> governance-ai >>>" {skip=1; next} $0=="# <<< governance-ai <<<" {skip=0; next} !skip {print}' \
    "$PROFILE_PATH" > "$tmp"
  mv "$tmp" "$PROFILE_PATH"
}

proxy_health() {
  local status expected
  status="$(lifecycle status)"; expected="$(json_field "$status" version)"
  GOVAI_HEALTH_PORT="$(setting PROXY_PORT 4318)" GOVAI_EXPECTED_VERSION="$expected" "$PYTHON" -c 'import json,os,urllib.request; value=json.load(urllib.request.urlopen("http://127.0.0.1:%s/health" % os.environ["GOVAI_HEALTH_PORT"], timeout=.5)); raise SystemExit(0 if value.get("service")=="otel-langfuse-proxy" and str(value.get("version"))==os.environ["GOVAI_EXPECTED_VERSION"] else 1)' \
    >/dev/null 2>&1
}

proxy_health_any() {
  GOVAI_HEALTH_PORT="$(setting PROXY_PORT 4318)" "$PYTHON" -c 'import os,urllib.request; urllib.request.urlopen("http://127.0.0.1:%s/health" % os.environ["GOVAI_HEALTH_PORT"], timeout=.5)' \
    >/dev/null 2>&1
}

ui_health() {
  GOVAI_HEALTH_PORT="$(setting GOVAI_UI_PORT 4390)" "$PYTHON" -c 'import os,urllib.request; urllib.request.urlopen("http://127.0.0.1:%s/" % os.environ["GOVAI_HEALTH_PORT"], timeout=.5)' \
    >/dev/null 2>&1
}

installed_shim() {
  local status manifest
  status="$(lifecycle status)"
  manifest="$(json_field "$status" manifest)"
  GOVAI_RESULT_JSON="$(cat "$manifest" 2>/dev/null || printf '{}')" "$PYTHON" -c \
    'import json,os; print((json.loads(os.environ["GOVAI_RESULT_JSON"]).get("shims") or [""])[0])'
}

stop_direct() {
  local file="$1" component="$2" pid command owner
  [ -f "$file" ] || return 0
  IFS= read -r pid < "$file" || pid=''
  case "$pid" in
    *[!0-9]*|'') ;;
    *)
      command="$(ps -p "$pid" -o args= 2>/dev/null)" || command=''
      owner="$(ps -p "$pid" -o uid= 2>/dev/null)" || owner=''
      owner="${owner//[[:space:]]/}"
      if [ "$owner" = "$(id -u)" ]; then
        case "$command" in
          *" -m governance_ai.cli $component serve") kill "$pid" 2>/dev/null || true ;;
        esac
      fi
      ;;
  esac
  rm -f -- "$file"
}

stop_proxy_direct() { stop_direct "$PID_FILE" proxy; }

start_proxy_direct() {
  proxy_health && { info 'proxy ya está saludable'; return 0; }
  proxy_health_any && die "el puerto $(setting PROXY_PORT 4318) lo ocupa un proxy no gestionado o de otra versión; detén ese proceso y repite la instalación"
  local shim
  shim="$(installed_shim)"
  [ -x "$shim" ] || die 'no se encontró el shim instalado'
  mkdir -p "$STATE_DIR"
  env -u GOVAI_INSTALL_TRANSACTION nohup "$shim" proxy serve >"$STATE_DIR/proxy.stdout.log" 2>"$STATE_DIR/proxy.stderr.log" &
  printf '%s\n' "$!" > "$PID_FILE"
  for _ in $(seq 1 40); do proxy_health && { info 'proxy saludable'; return 0; }; sleep .25; done
  stop_proxy_direct
  die "el proxy no respondió; revisa $STATE_DIR/proxy.stderr.log"
}

stop_ui_direct() { stop_direct "$UI_PID_FILE" ui; }

start_ui_direct() {
  ui_health && { info 'panel ya está saludable'; return 0; }
  local shim
  shim="$(installed_shim)"
  [ -x "$shim" ] || die 'no se encontró el shim instalado'
  mkdir -p "$STATE_DIR"
  env -u GOVAI_INSTALL_TRANSACTION nohup "$shim" ui serve >"$STATE_DIR/ui.stdout.log" 2>"$STATE_DIR/ui.stderr.log" &
  printf '%s\n' "$!" > "$UI_PID_FILE"
  for _ in $(seq 1 40); do ui_health && { info "panel saludable en http://127.0.0.1:$(setting GOVAI_UI_PORT 4390)"; return 0; }; sleep .25; done
  stop_ui_direct
  die "el panel no respondió; revisa $STATE_DIR/ui.stderr.log"
}

systemd_escape_path() {
  local value="$1" escaped='' char code i
  local LC_ALL=C
  for ((i = 0; i < ${#value}; i++)); do
    char="${value:i:1}"
    case "$char" in
      [A-Za-z0-9_./:-]) escaped+="$char" ;;
      *)
        printf -v code '%02X' "'${char}"
        escaped+="\\x$code"
        ;;
    esac
  done
  printf '%s\n' "$escaped"
}

xml_escape() {
  local value="$1" escaped='' char i
  for ((i = 0; i < ${#value}; i++)); do
    char="${value:i:1}"
    case "$char" in
      '&') escaped+='&amp;' ;;
      '<') escaped+='&lt;' ;;
      '>') escaped+='&gt;' ;;
      '"') escaped+='&quot;' ;;
      "'") escaped+='&apos;' ;;
      *) escaped+="$char" ;;
    esac
  done
  printf '%s\n' "$escaped"
}

register_proxy() {
  [ "$NO_SERVICE" -eq 0 ] || return 0
  local shim="$1"
  if [ "$PLATFORM" = macos ]; then
    local plist_dir="$HOME/Library/LaunchAgents" plist="$HOME/Library/LaunchAgents/es.governance-ai.proxy.plist"
    local xml_shim xml_stdout xml_stderr
    xml_shim="$(xml_escape "$shim")"
    xml_stdout="$(xml_escape "$STATE_DIR/proxy.stdout.log")"
    xml_stderr="$(xml_escape "$STATE_DIR/proxy.stderr.log")"
    mkdir -p "$plist_dir" "$STATE_DIR"
    cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>es.governance-ai.proxy</string>
<key>ProgramArguments</key><array><string>$xml_shim</string><string>proxy</string><string>serve</string></array>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
<key>StandardOutPath</key><string>$xml_stdout</string>
<key>StandardErrorPath</key><string>$xml_stderr</string>
</dict></plist>
EOF
    if [ "$NO_START" -eq 0 ]; then
      launchctl bootout "gui/$(id -u)/es.governance-ai.proxy" >/dev/null 2>&1 || true
      launchctl bootstrap "gui/$(id -u)" "$plist"
      launchctl enable "gui/$(id -u)/es.governance-ai.proxy"
    fi
  elif command -v systemctl >/dev/null 2>&1; then
    local unit_dir unit escaped_env escaped_shim
    escaped_env="$(systemd_escape_path "$ENV_FILE")"
    escaped_shim="$(systemd_escape_path "$shim")"
    unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    unit="$unit_dir/governance-ai-proxy.service"
    mkdir -p "$unit_dir"
    cat > "$unit" <<EOF
[Unit]
Description=GovernanceAIAdvisor OTLP proxy
After=network-online.target
[Service]
Type=simple
EnvironmentFile=-$escaped_env
ExecStart=$escaped_shim proxy serve
Restart=on-failure
[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable governance-ai-proxy.service
  fi
}

register_ui() {
  [ "$NO_SERVICE" -eq 0 ] || return 0
  local shim="$1"
  if [ "$PLATFORM" = macos ]; then
    local plist_dir="$HOME/Library/LaunchAgents" plist="$HOME/Library/LaunchAgents/es.governance-ai.ui.plist"
    local xml_shim xml_stdout xml_stderr
    xml_shim="$(xml_escape "$shim")"
    xml_stdout="$(xml_escape "$STATE_DIR/ui.stdout.log")"
    xml_stderr="$(xml_escape "$STATE_DIR/ui.stderr.log")"
    mkdir -p "$plist_dir" "$STATE_DIR"
    cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>es.governance-ai.ui</string>
<key>ProgramArguments</key><array><string>$xml_shim</string><string>ui</string><string>serve</string></array>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
<key>StandardOutPath</key><string>$xml_stdout</string>
<key>StandardErrorPath</key><string>$xml_stderr</string>
</dict></plist>
EOF
    if [ "$NO_START" -eq 0 ]; then
      launchctl bootout "gui/$(id -u)/es.governance-ai.ui" >/dev/null 2>&1 || true
      launchctl bootstrap "gui/$(id -u)" "$plist"
      launchctl enable "gui/$(id -u)/es.governance-ai.ui"
    fi
  elif command -v systemctl >/dev/null 2>&1; then
    local unit_dir unit escaped_shim
    escaped_shim="$(systemd_escape_path "$shim")"
    unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    unit="$unit_dir/governance-ai-ui.service"
    mkdir -p "$unit_dir"
    cat > "$unit" <<EOF
[Unit]
Description=GovernanceAIAdvisor local UI
After=network-online.target
[Service]
Type=simple
ExecStart=$escaped_shim ui serve
Restart=on-failure
[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable governance-ai-ui.service
  fi
}

register_pilot() {
  [ "$NO_SERVICE" -eq 0 ] || return 0
  local shim="$1"
  if [ "$PLATFORM" = macos ]; then
    local plist_dir="$HOME/Library/LaunchAgents" plist="$HOME/Library/LaunchAgents/es.governance-ai.pilot.plist"
    local xml_shim xml_stdout xml_stderr
    xml_shim="$(xml_escape "$shim")"
    xml_stdout="$(xml_escape "$STATE_DIR/pilot.stdout.log")"
    xml_stderr="$(xml_escape "$STATE_DIR/pilot.stderr.log")"
    mkdir -p "$plist_dir" "$STATE_DIR"
    cat > "$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>es.governance-ai.pilot</string>
<key>ProgramArguments</key><array><string>$xml_shim</string><string>pilot</string><string>collect</string></array>
<key>StartCalendarInterval</key><dict><key>Hour</key><integer>18</integer><key>Minute</key><integer>0</integer></dict>
<key>StandardOutPath</key><string>$xml_stdout</string>
<key>StandardErrorPath</key><string>$xml_stderr</string>
</dict></plist>
EOF
    if [ "$NO_START" -eq 0 ]; then
      launchctl bootout "gui/$(id -u)/es.governance-ai.pilot" >/dev/null 2>&1 || true
      launchctl bootstrap "gui/$(id -u)" "$plist"
      launchctl enable "gui/$(id -u)/es.governance-ai.pilot"
    fi
  elif command -v systemctl >/dev/null 2>&1; then
    local unit_dir service timer escaped_env escaped_shim
    escaped_env="$(systemd_escape_path "$ENV_FILE")"
    escaped_shim="$(systemd_escape_path "$shim")"
    unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    service="$unit_dir/governance-ai-pilot.service"
    timer="$unit_dir/governance-ai-pilot.timer"
    mkdir -p "$unit_dir"
    cat > "$service" <<EOF
[Unit]
Description=GovernanceAIAdvisor daily pilot collection
[Service]
Type=oneshot
EnvironmentFile=-$escaped_env
ExecStart=$escaped_shim pilot collect
EOF
    cat > "$timer" <<'EOF'
[Unit]
Description=Run GovernanceAIAdvisor pilot daily
[Timer]
OnCalendar=*-*-* 18:00:00
Persistent=true
[Install]
WantedBy=timers.target
EOF
    systemctl --user daemon-reload
    if [ "$NO_START" -eq 0 ]; then
      systemctl --user enable --now governance-ai-pilot.timer
    else
      systemctl --user enable governance-ai-pilot.timer
    fi
  fi
}

start_proxy() {
  if [ "$PLATFORM" = macos ] && [ -f "$HOME/Library/LaunchAgents/es.governance-ai.proxy.plist" ]; then
    launchctl kickstart -k "gui/$(id -u)/es.governance-ai.proxy"
  elif command -v systemctl >/dev/null 2>&1 && systemctl --user cat governance-ai-proxy.service >/dev/null 2>&1; then
    systemctl --user start governance-ai-proxy.service
  else
    start_proxy_direct
    return
  fi
  for _ in $(seq 1 40); do proxy_health && { info 'proxy saludable'; return 0; }; sleep .25; done
  die 'el servicio del proxy no quedó saludable o ejecuta otra versión'
}

stop_proxy() {
  if [ "$PLATFORM" = macos ]; then launchctl bootout "gui/$(id -u)/es.governance-ai.proxy" >/dev/null 2>&1 || true
  elif command -v systemctl >/dev/null 2>&1; then systemctl --user stop governance-ai-proxy.service >/dev/null 2>&1 || true
  fi
  stop_proxy_direct
}

start_ui() {
  if [ "$PLATFORM" = macos ] && [ -f "$HOME/Library/LaunchAgents/es.governance-ai.ui.plist" ]; then
    launchctl kickstart -k "gui/$(id -u)/es.governance-ai.ui"
  elif command -v systemctl >/dev/null 2>&1 && systemctl --user cat governance-ai-ui.service >/dev/null 2>&1; then
    systemctl --user start governance-ai-ui.service
  else
    start_ui_direct
  fi
}

stop_ui() {
  if [ "$PLATFORM" = macos ]; then launchctl bootout "gui/$(id -u)/es.governance-ai.ui" >/dev/null 2>&1 || true
  elif command -v systemctl >/dev/null 2>&1; then systemctl --user stop governance-ai-ui.service >/dev/null 2>&1 || true
  fi
  stop_ui_direct
}

remove_proxy_service() {
  [ "$NO_SERVICE" -eq 0 ] || return 0
  if [ "$PLATFORM" = macos ]; then
    launchctl bootout "gui/$(id -u)/es.governance-ai.proxy" >/dev/null 2>&1 || true
    rm -f -- "$HOME/Library/LaunchAgents/es.governance-ai.proxy.plist"
  elif command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now governance-ai-proxy.service >/dev/null 2>&1 || true
    rm -f -- "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/governance-ai-proxy.service"
    systemctl --user daemon-reload >/dev/null 2>&1 || true
  fi
}

remove_ui_service() {
  [ "$NO_SERVICE" -eq 0 ] || return 0
  if [ "$PLATFORM" = macos ]; then
    launchctl bootout "gui/$(id -u)/es.governance-ai.ui" >/dev/null 2>&1 || true
    rm -f -- "$HOME/Library/LaunchAgents/es.governance-ai.ui.plist"
  elif command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now governance-ai-ui.service >/dev/null 2>&1 || true
    rm -f -- "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/governance-ai-ui.service"
    systemctl --user daemon-reload >/dev/null 2>&1 || true
  fi
}

remove_pilot_service() {
  [ "$NO_SERVICE" -eq 0 ] || return 0
  if [ "$PLATFORM" = macos ]; then
    launchctl bootout "gui/$(id -u)/es.governance-ai.pilot" >/dev/null 2>&1 || true
    rm -f -- "$HOME/Library/LaunchAgents/es.governance-ai.pilot.plist"
  elif command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now governance-ai-pilot.timer >/dev/null 2>&1 || true
    rm -f -- "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/governance-ai-pilot.service" \
      "${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/governance-ai-pilot.timer"
    systemctl --user daemon-reload >/dev/null 2>&1 || true
  fi
}

docker_compose() {
  local status compose
  status="$(lifecycle status)"
  compose="$(json_field "$status" install_root)/current/apps/server/compose.yml"
  docker compose -f "$compose" --env-file "$ENV_FILE" "$@"
}

reset_admin() {
  local status rc=0
  status="$(lifecycle status)"
  has_component "$status" server || die 'el componente server no está instalado'
  [ -n "$(setting GOVAI_ADMIN_PASSWORD '')" ] || die "GOVAI_ADMIN_PASSWORD está vacío en $ENV_FILE"
  docker_compose stop govai-server
  docker_compose run --rm --no-deps govai-server python3 -m apps.server.main \
    --reset-admin-password "$ADMIN_EMAIL" --confirm RESET-ADMIN || rc=$?
  docker_compose up -d govai-server proxy
  [ "$rc" -eq 0 ] || return "$rc"
  info "contraseña recuperada para $ADMIN_EMAIL; sesiones anteriores revocadas"
}

install_all() {
  install_env
  local args=(install --source "$SOURCE" --defer-commit) state before shim component client old_shim
  before="$(lifecycle status)"
  for component in "${COMPONENTS[@]}"; do args+=(--component "$component"); done
  state="$(lifecycle "${args[@]}")"
  shim="$(json_field "$state" shims)"
  rollback_install() {
    local failed=$?
    trap - ERR
    stop_proxy_direct || true
    stop_ui_direct || true
    if [[ " ${COMPONENTS[*]} " == *' server '* ]] && [ "$NO_START" -eq 0 ]; then
      docker_compose down >/dev/null || exit "$failed"
    fi
    if [[ " ${COMPONENTS[*]} " == *' agent '* ]] && ! has_component "$before" agent; then
      for client in "${CLIENTS[@]}"; do installed_command agent unconfigure "$client" >/dev/null 2>&1 || true; done
      remove_proxy_service
      remove_pilot_service
    fi
    if [[ " ${COMPONENTS[*]} " == *' ui '* ]] && ! has_component "$before" ui; then
      remove_ui_service
    fi
    if [ "$(json_field "$before" installed)" = True ]; then
      lifecycle rollback >/dev/null || exit "$failed"
    else
      local abort_args=(uninstall)
      for component in "${COMPONENTS[@]}"; do abort_args+=(--component "$component"); done
      lifecycle "${abort_args[@]}" >/dev/null || exit "$failed"
    fi
    if has_component "$before" agent; then
      old_shim="$(installed_shim)"; register_proxy "$old_shim"; register_pilot "$old_shim"
      [ "$NO_START" -eq 1 ] || start_proxy
    fi
    if has_component "$before" ui; then
      old_shim="$(installed_shim)"; register_ui "$old_shim"
      [ "$NO_START" -eq 1 ] || start_ui
    fi
    if has_component "$before" server && [ "$NO_START" -eq 0 ]; then
      docker_compose up -d >/dev/null 2>&1 || true
    fi
    exit "$failed"
  }
  trap rollback_install ERR
  if [[ " ${COMPONENTS[*]} " == *' agent '* ]]; then
    has_component "$before" agent && stop_proxy
    for client in "${CLIENTS[@]}"; do installed_command agent configure "$client" --command "$shim" >/dev/null; done
    if credentials_ready; then
      register_proxy "$shim"
      register_pilot "$shim"
      [ "$NO_START" -eq 1 ] || start_proxy
    else
      info "credenciales Langfuse vacías; configura $ENV_FILE y ejecuta start"
    fi
  fi
  if [[ " ${COMPONENTS[*]} " == *' ui '* ]]; then
    has_component "$before" ui && stop_ui
    register_ui "$shim"
    [ "$NO_START" -eq 1 ] || start_ui
  fi
  if [[ " ${COMPONENTS[*]} " == *' server '* ]] && [ "$NO_START" -eq 0 ]; then
    if [ -z "$(setting GOVAI_SERVER_IMAGE '')" ]; then
      docker_compose up -d --build
    else
      docker_compose up -d
    fi
  fi
  install_profile "$shim"
  lifecycle commit >/dev/null
  trap - ERR
  info "instalado fuera del checkout en $(json_field "$state" current)"
  [[ " ${CLIENTS[*]} " == *' codex '* ]] && info 'abre Codex y ejecuta /hooks para confiar el hook'
}

purge_runtime_state() {
  [ "$(basename -- "$STATE_DIR")" = governance-ai ] || die "ruta de estado inesperada: $STATE_DIR"
  rm -rf -- "$STATE_DIR"
}

uninstall_all() {
  local component client args=(uninstall) result status volumes=() purge_scope_ok
  status="$(lifecycle status)"
  if [ "$PURGE_CONFIG" -eq 1 ] || [ "$PURGE_DATA" -eq 1 ]; then
    purge_scope_ok="$(GOVAI_RESULT_JSON="$status" GOVAI_SELECTED="$(IFS=,; printf '%s' "${COMPONENTS[*]}")" "$PYTHON" -c 'import json,os; installed=set(json.loads(os.environ["GOVAI_RESULT_JSON"]).get("components", [])); selected=set(filter(None, os.environ["GOVAI_SELECTED"].split(","))); print(int(installed <= selected))')"
    [ "$purge_scope_ok" -eq 1 ] || die 'purge-config/purge-data requieren seleccionar todos los componentes instalados'
  fi
  if [[ " ${COMPONENTS[*]} " == *' server '* ]] && has_component "$status" server; then
    command -v docker >/dev/null 2>&1 || die 'Docker no está disponible; el Server no se desinstaló'
    [ "$PURGE_DATA" -eq 0 ] || volumes=(--volumes)
    docker_compose down "${volumes[@]}" >/dev/null 2>&1 \
      || die 'docker compose down falló; runtime y manifiesto conservados; corrige Docker y reintenta'
  fi
  if [[ " ${COMPONENTS[*]} " == *' agent '* ]] && has_component "$status" agent; then
    stop_proxy
    remove_proxy_service
    remove_pilot_service
    for client in "${CLIENTS[@]}"; do
      installed_command agent unconfigure "$client" >/dev/null || return $?
    done
  fi
  if [[ " ${COMPONENTS[*]} " == *' ui '* ]] && has_component "$status" ui; then
    stop_ui
    remove_ui_service
  fi
  for component in "${COMPONENTS[@]}"; do args+=(--component "$component"); done
  [ "$PURGE_CONFIG" -eq 0 ] || args+=(--purge-config)
  result="$(lifecycle "${args[@]}")"
  if [ "$(GOVAI_RESULT_JSON="$result" "$PYTHON" -c 'import json,os; print(len(json.loads(os.environ["GOVAI_RESULT_JSON"]).get("components", [])))')" -eq 0 ]; then
    remove_profile
  fi
  [ "$PURGE_DATA" -eq 0 ] || purge_runtime_state
  info "desinstalado; archivos modificados conservados: $(GOVAI_RESULT_JSON="$result" "$PYTHON" -c 'import json,os; print(len(json.loads(os.environ["GOVAI_RESULT_JSON"]).get("preserved", [])))')"
}

show_status() {
  local status
  status="$(lifecycle status)"
  printf 'Instalado: %s\nVersión: %s\nComponentes: %s\nRaíz: %s\nProxy saludable: %s\n' \
    "$(json_field "$status" installed)" "$(json_field "$status" version)" \
    "$(GOVAI_RESULT_JSON="$status" "$PYTHON" -c 'import json,os; print(",".join(json.loads(os.environ["GOVAI_RESULT_JSON"]).get("components", [])))')" \
    "$(json_field "$status" install_root)" "$(proxy_health && printf sí || printf no)"
  printf 'Panel saludable: %s\n' "$(ui_health && printf sí || printf no)"
  printf 'Servidor saludable: %s\n' "$(server_health_status "$status")"
}

server_health_status() {
  local status="$1"
  if ! has_component "$status" server; then
    printf 'N/A'
    return 0
  fi
  GOVAI_HEALTH_PORT="$(setting GOVAI_SERVER_PORT 4490)" "$PYTHON" -c \
    'import json,os,urllib.request; response=urllib.request.urlopen("http://127.0.0.1:%s/health" % os.environ["GOVAI_HEALTH_PORT"], timeout=.8); json.load(response)' \
    >/dev/null 2>&1 && printf sí || printf no
}

has_component() {
  GOVAI_RESULT_JSON="$1" COMPONENT_NAME="$2" "$PYTHON" -c \
    'import json,os,sys; sys.exit(0 if os.environ["COMPONENT_NAME"] in json.loads(os.environ["GOVAI_RESULT_JSON"]).get("components", []) else 1)'
}

show_menu() {
  while true; do
    printf '\nGovernanceAIAdvisor — instalador %s\n' "$( [ "$PLATFORM" = macos ] && printf macOS || printf Linux )"
    printf '%s\n' \
      '  1) Configuración guiada + instalación' \
      '  2) Developer Agent (Codex + Claude)' \
      '  3) Developer Agent + panel local' \
      '  4) Organization Server (Docker Compose)' \
      '  5) Agent + panel + Server' \
      '  6) Estado' \
      '  7) Desinstalar conservando configuración/datos' \
      '  8) Purgar instalación, configuración y datos' \
      '  9) Recuperar contraseña de admin del Server' \
      '  0) Salir'
    printf 'Elige una opción: '
    IFS= read -r choice || choice=0
    case "$choice" in
      1) "$ENTRY" setup ;;
      2) "$ENTRY" install --component agent ;;
      3) "$ENTRY" install --developer ;;
      4) "$ENTRY" install --organization ;;
      5) "$ENTRY" install --all ;;
      6) "$ENTRY" status ;;
      7) "$ENTRY" uninstall --all ;;
      8) "$ENTRY" uninstall --all --purge-config --purge-data ;;
      9) "$ENTRY" reset-admin ;;
      0) return 0 ;;
      *) printf 'Opción no válida.\n' ;;
    esac
  done
}

show_help() {
  cat <<EOF
Uso: $ENTRY {menu|setup|install|start|stop|restart|status|reset-admin|uninstall} [opciones]
  --component agent|ui|server   repetible o separado por comas
  --client codex|claude         repetible o separado por comas
  --developer | --organization | --all
  --aliases --no-service --no-start
  --purge-config --purge-data
  --admin-email EMAIL             admin existente a recuperar
EOF
}

case "$ACTION" in
  setup|install|start|stop|restart|reset-admin|uninstall)
    if [ "${GOVAI_INSTALL_TRANSACTION+x}" != x ]; then
      exec "$PYTHON" "$ROOT/installers/common/lifecycle.py" transaction-run -- \
        bash "${BASH_SOURCE[0]}" "$ACTION" "${ACTION_OPTIONS[@]}"
    fi
    lifecycle transaction-check >/dev/null
    ;;
esac

case "$ACTION" in
  menu) show_menu ;;
  setup) "$PYTHON" "$ROOT/installers/common/setup_wizard.py" ;;
  install) install_all ;;
  start)
    status="$(lifecycle status)"
    if has_component "$status" agent; then
      credentials_ready || die "faltan credenciales Langfuse en $ENV_FILE"
      shim="$(installed_shim)"
      register_proxy "$shim"
      register_pilot "$shim"
      start_proxy
    fi
    if has_component "$status" ui; then start_ui; fi
    if has_component "$status" server; then docker_compose up -d; fi
    ;;
  stop)
    status="$(lifecycle status)"
    if has_component "$status" agent; then stop_proxy; fi
    if has_component "$status" ui; then stop_ui; fi
    if has_component "$status" server; then docker_compose stop; fi
    ;;
  restart)
    "$ENTRY" stop "${ACTION_OPTIONS[@]}"
    "$ENTRY" start "${ACTION_OPTIONS[@]}"
    ;;
  reset-admin) reset_admin ;;
  status) show_status ;;
  uninstall) uninstall_all ;;
  help) show_help ;;
  *) die "acción desconocida: $ACTION" ;;
esac
