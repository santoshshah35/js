#!/bin/bash
# AI Money Engine — one-command installer for macOS (also works on Linux).
#
#   curl -fsSL https://raw.githubusercontent.com/santoshshah35/js/main/money-engine/mac/install.sh | bash
#
# Installs into ~/MoneyEngine:
#   code/   the engine (replaced on every update)
#   .env    your keys and settings (kept; asked for on the first install only)
#   data/   database, websites, products (kept)
#   tools/  Python environment, Node.js and Wrangler (for Cloudflare Pages)
#   logs/   engine.log
# On macOS it also installs a login item that starts the engine whenever you log in,
# restarts it if it stops, and keeps the Mac from sleeping while it runs.
# Re-run the same command to update. Add --reconfigure to enter your keys again.
set -euo pipefail

REPO_ZIP="${ME_REPO_ZIP:-https://codeload.github.com/santoshshah35/js/zip/refs/heads/main}"
HOME_DIR="${MONEY_ENGINE_HOME:-$HOME/MoneyEngine}"
TTY="${ME_TTY:-/dev/tty}"          # questions are read from the keyboard even when piped from curl
LABEL="com.moneyengine.engine"
PORT=8000
RECONFIGURE=0
[[ "${1:-}" == "--reconfigure" ]] && RECONFIGURE=1

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
info() { printf '  %s\n' "$*"; }
die()  { printf '\n\033[31mError: %s\033[0m\n' "$*" >&2; exit 1; }
exec 3<"$TTY"                      # open the keyboard once; every question reads from it
ask()  { # ask "Question" [default] -> REPLY
  local q="$1" def="${2:-}"
  if [[ -n "$def" ]]; then printf '  %s [%s]: ' "$q" "$def" >&2; else printf '  %s: ' "$q" >&2; fi
  IFS= read -r -u 3 REPLY || die "no keyboard input (run the installer in Terminal)"
  [[ -z "$REPLY" ]] && REPLY="$def"
  return 0
}
ask_number() { # re-asks until the answer is a positive number
  while true; do
    ask "$1" "$2"
    [[ "$REPLY" =~ ^[0-9]+([.][0-9]+)?$ ]] && return 0
    printf '  Please type a number, like %s.\n' "$2" >&2
  done
}
ask_secret() { # hidden input
  printf '  %s: ' "$1" >&2
  if [[ -t 3 ]]; then stty -echo <&3; fi
  IFS= read -r -u 3 REPLY || die "no keyboard input (run the installer in Terminal)"
  if [[ -t 3 ]]; then stty echo <&3; fi
  printf '\n' >&2
  return 0
}
trim() { local v="$1"; v="${v#"${v%%[![:space:]]*}"}"; v="${v%"${v##*[![:space:]]}"}"; printf '%s' "$v"; }
# Live key checks. Print "ok", "bad" or "unknown" (no internet / service unreachable).
check_gemini() {
  local c; c="$(curl -s -o /dev/null -w '%{http_code}' -H "x-goog-api-key: $1" \
    "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1")"
  case "$c" in 200) echo ok ;; 400|401|403) echo bad ;; *) echo unknown ;; esac
}
check_anthropic() {
  local c; c="$(curl -s -o /dev/null -w '%{http_code}' -H "x-api-key: $1" -H "anthropic-version: 2023-06-01" \
    "https://api.anthropic.com/v1/models")"
  case "$c" in 200) echo ok ;; 401|403) echo bad ;; *) echo unknown ;; esac
}
check_cloudflare() { # account token first, then user token
  local b
  b="$(curl -s -H "Authorization: Bearer $2" "https://api.cloudflare.com/client/v4/accounts/$1/tokens/verify")" || { echo unknown; return; }
  if [[ "$b" == *'"success":true'* ]]; then echo ok; return; fi
  b="$(curl -s -H "Authorization: Bearer $2" "https://api.cloudflare.com/client/v4/user/tokens/verify")" || { echo unknown; return; }
  if [[ "$b" == *'"success":true'* ]]; then echo ok; elif [[ -n "$b" ]]; then echo bad; else echo unknown; fi
}
# ask_key "NAME" checker [optional] -> REPLY ; re-asks while the service says the key is wrong
ask_key() {
  local name="$1" checker="$2" optional="${3:-}" result
  while true; do
    ask_secret "$name${optional:+ (optional now)}"; REPLY="$(trim "$REPLY")"
    if [[ -z "$REPLY" ]]; then
      [[ -n "$optional" ]] && return 0
      printf '  This one is required. Paste it, then press Enter.\n' >&2; continue
    fi
    result="$($checker "$REPLY")"
    case "$result" in
      ok) printf '  \033[32m✓ key works\033[0m\n' >&2; return 0 ;;
      unknown) printf '  (could not check it right now; saving it anyway)\n' >&2; return 0 ;;
      *) printf '  \033[31m✗ that key was rejected.\033[0m Copy it again (whole key, nothing extra) and paste.\n' >&2 ;;
    esac
  done
}

sha256() { if command -v shasum >/dev/null; then shasum -a 256 "$1"; else sha256sum "$1"; fi | cut -d' ' -f1; }
q() { printf "'%s'" "${1//\'/\'\\\'\'}"; }   # single-quote a value for .env

OS="$(uname -s)"; ARCH="$(uname -m)"
case "$OS-$ARCH" in
  Darwin-arm64) NODE_PLAT="darwin-arm64" ;;
  Darwin-x86_64) NODE_PLAT="darwin-x64" ;;
  Linux-x86_64) NODE_PLAT="linux-x64" ;;
  Linux-aarch64) NODE_PLAT="linux-arm64" ;;
  *) die "unsupported system $OS $ARCH" ;;
esac

say "AI Money Engine installer"
info "Install folder: $HOME_DIR"
mkdir -p "$HOME_DIR"/{data,logs,tools}
cd "$HOME_DIR"

# ---------------------------------------------------------------- 1. code
say "1/5  Downloading the engine from GitHub"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
curl -fsSL "$REPO_ZIP" -o "$TMP/repo.zip"
(cd "$TMP" && unzip -q repo.zip)
SRC="$(find "$TMP" -maxdepth 2 -type d -name money-engine | head -1)"
[[ -d "$SRC/app" ]] || die "download did not contain money-engine/app"
rm -rf code.new && cp -R "$SRC" code.new && rm -rf code && mv code.new code
info "done"

# ---------------------------------------------------------------- 2. python
say "2/5  Setting up Python (this can take a few minutes the first time)"
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
if ! command -v uv >/dev/null; then
  info "installing uv (Python manager)"
  curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi
command -v uv >/dev/null || die "could not install uv"
[[ -x tools/venv/bin/python ]] || uv venv --quiet --python 3.13 tools/venv
uv pip install --quiet --python tools/venv/bin/python -r code/requirements.txt
info "done"

# ---------------------------------------------------------------- 3. node + wrangler
say "3/5  Installing Node.js and Wrangler (to publish websites on Cloudflare)"
if [[ ! -x tools/node/bin/node ]]; then
  SUMS="$(curl -fsSL https://nodejs.org/dist/latest-v22.x/SHASUMS256.txt)"
  FILE="$(printf '%s\n' "$SUMS" | awk '{print $2}' | grep -E "^node-v[0-9.]+-${NODE_PLAT}\.tar\.gz$" | head -1)"
  [[ -n "$FILE" ]] || die "could not find a Node.js download for $NODE_PLAT"
  curl -fsSL "https://nodejs.org/dist/latest-v22.x/$FILE" -o "$TMP/$FILE"
  WANT="$(printf '%s\n' "$SUMS" | awk -v f="$FILE" '$2==f{print $1}')"
  [[ "$(sha256 "$TMP/$FILE")" == "$WANT" ]] || die "Node.js download failed its checksum"
  rm -rf tools/node && mkdir -p tools/node
  tar -xzf "$TMP/$FILE" -C tools/node --strip-components 1
fi
PATH="$HOME_DIR/tools/node/bin:$PATH" tools/node/bin/npm install --silent --no-fund --no-audit \
  --prefix tools/wrangler wrangler@4 >/dev/null
info "done"

# ---------------------------------------------------------------- 4. settings
say "4/5  Your settings"
if [[ -f .env ]] && ! bash -n .env 2>/dev/null; then
  info "Your settings file is damaged (probably a missing or curly quote mark), so let's enter the keys again."
  mv .env ".env.damaged.$(date +%s)"
fi
if [[ -f .env && $RECONFIGURE -eq 0 ]]; then
  info "Keeping your existing settings in $HOME_DIR/.env (re-run with --reconfigure to change them)."
else
  info "Paste each key and press Enter. Keys are hidden while you paste. Press Enter to skip optional ones."
  echo
  info "Which AI should the agents use?"
  info "  1 = Google Gemini, FREE (key: aistudio.google.com/apikey -> Create API key)"
  info "  2 = Anthropic Claude, paid, best quality (key: console.anthropic.com -> API Keys)"
  while true; do ask "Type 1 or 2" "1"; [[ "$REPLY" == 1 || "$REPLY" == 2 ]] && break; done
  AI="$REPLY"; ANTHROPIC=""; GEMINI=""
  if [[ "$AI" == 1 ]]; then
    ask_key "GEMINI_API_KEY" check_gemini; GEMINI="$REPLY"
  else
    ask_key "ANTHROPIC_API_KEY" check_anthropic; ANTHROPIC="$REPLY"
  fi
  echo
  info "Stripe secret key, so businesses can take payments: dashboard.stripe.com -> Developers -> API keys"
  ask_secret "STRIPE_SECRET_KEY (optional now)"; STRIPE="$(trim "$REPLY")"
  echo
  info "Cloudflare, so the websites are online: see the money-engine README"
  ask "CLOUDFLARE_ACCOUNT_ID (optional now)"; CF_ID="$(trim "$REPLY")"
  CF_TOKEN=""
  if [[ -n "$CF_ID" ]]; then
    check_cf() { check_cloudflare "$CF_ID" "$1"; }
    ask_key "CLOUDFLARE_API_TOKEN" check_cf optional; CF_TOKEN="$REPLY"
  fi
  echo
  info "Gmail, to email buyers their product: Google Account -> Security -> 2-Step Verification -> App passwords"
  ask "Gmail address (optional now)"; GMAIL="$(trim "$REPLY")"
  GMAIL_PW=""
  if [[ -n "$GMAIL" ]]; then ask_secret "Gmail app password (16 letters)"; GMAIL_PW="${REPLY// /}"; fi
  ask "Your business postal address, required by law in marketing emails (optional)"; POSTAL="$REPLY"
  echo
  ask_number "Maximum the whole system may spend per day, in USD" "20"; CAP="$REPLY"
  ask_number "Budget for the first agent, in USD" "10"; START="$REPLY"
  TOKEN="$(tools/venv/bin/python -c 'import secrets;print(secrets.token_urlsafe(24))')"
  umask 077
  {
    echo "# AI Money Engine settings. Keep this file private."
    echo "MODE=production"
    echo "EMBEDDED_WORKER=true"
    echo "ADMIN_TOKEN=$(q "$TOKEN")"
    if [[ "$AI" == 1 ]]; then
      echo "LLM_PROVIDER=gemini"
      echo "GEMINI_API_KEY=$(q "$GEMINI")"
    else
      echo "LLM_PROVIDER=anthropic"
      echo "LLM_MODEL=claude-opus-5-5"
      echo "ANTHROPIC_API_KEY=$(q "$ANTHROPIC")"
    fi
    echo "STRIPE_SECRET_KEY=$(q "$STRIPE")"
    echo "SITE_HOST=auto"
    echo "CLOUDFLARE_ACCOUNT_ID=$(q "$CF_ID")"
    echo "CLOUDFLARE_API_TOKEN=$(q "$CF_TOKEN")"
    if [[ -n "$GMAIL" ]]; then
      echo "SMTP_HOST=smtp.gmail.com"
      echo "SMTP_PORT=587"
      echo "SMTP_USER=$(q "$GMAIL")"
      echo "SMTP_PASSWORD=$(q "$GMAIL_PW")"
      echo "SMTP_FROM=$(q "$GMAIL")"
      echo "SUPPORT_EMAIL=$(q "$GMAIL")"
    fi
    echo "BUSINESS_POSTAL_ADDRESS=$(q "$POSTAL")"
    echo "AUTONOMY=full"
    echo "HARD_DAILY_SPEND_CAP=$(q "$CAP")"
    echo "AUTO_START_BUDGET=$(q "$START")"
  } > .env
  umask 022
  info "Saved to $HOME_DIR/.env"
fi

# ---------------------------------------------------------------- 5. run + auto-start
say "5/5  Starting the engine"
cat > run.sh <<RUN
#!/bin/bash
# Starts the engine in the foreground (used by the login item). Settings come from .env.
cd "$HOME_DIR"
if ! bash -n .env; then
  echo "SETTINGS FILE IS DAMAGED (\$(date)): fix $HOME_DIR/.env or run the installer with --reconfigure"
  sleep 300; exit 1
fi
set -a; . ./.env; set +a
export PATH="$HOME_DIR/tools/node/bin:\$PATH"
export DATABASE_URL="sqlite:///$HOME_DIR/data/money_engine.db"
export SITES_DIR="$HOME_DIR/data/sites" WORKSPACES_DIR="$HOME_DIR/data/workspaces"
export PUBLIC_BASE_URL="\${PUBLIC_BASE_URL:-http://localhost:$PORT}"
export WRANGLER_CMD="$HOME_DIR/tools/node/bin/node $HOME_DIR/tools/wrangler/node_modules/wrangler/bin/wrangler.js"
export WRANGLER_SEND_METRICS=false
cd code
CMD=("$HOME_DIR/tools/venv/bin/uvicorn" app.api:create_app --factory --host 127.0.0.1 --port $PORT)
if command -v caffeinate >/dev/null; then exec caffeinate -i -s "\${CMD[@]}"; else exec "\${CMD[@]}"; fi
RUN
chmod +x run.sh

cat > open-dashboard.sh <<S
#!/bin/bash
# Opens the dashboard already logged in (the password travels in the link's #fragment, which stays in the browser).
TOKEN="\$(set -a; . "$HOME_DIR/.env"; printf '%s' "\$ADMIN_TOKEN")"
URL="http://localhost:$PORT/#token=\$TOKEN"
if command -v open >/dev/null; then open "\$URL"; else echo "\$URL"; fi
S
cat > status.sh <<S
#!/bin/bash
# Plain-language status of the running engine. Prints no secrets.
cd "$HOME_DIR" && set -a && . ./.env && set +a && exec "$HOME_DIR/tools/venv/bin/python" "$HOME_DIR/code/mac/status.py"
S
chmod +x open-dashboard.sh status.sh

if [[ "$OS" == "Darwin" ]]; then
  PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
  mkdir -p "$HOME/Library/LaunchAgents"
  cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>$HOME_DIR/run.sh</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$HOME_DIR/logs/engine.log</string>
  <key>StandardErrorPath</key><string>$HOME_DIR/logs/engine.log</string>
</dict></plist>
PL
  cat > stop.sh <<S
#!/bin/bash
# Stops the engine and waits until macOS has fully unloaded it.
U="gui/\$(id -u)"
launchctl bootout "\$U/$LABEL" 2>/dev/null
for _ in \$(seq 1 20); do launchctl print "\$U/$LABEL" >/dev/null 2>&1 || break; sleep 1; done
echo "Engine stopped. Run start.sh to start it again."
S
  cat > start.sh <<S
#!/bin/bash
# (Re)starts the engine. macOS needs a moment to unload the old copy ("Bootstrap failed: 5"
# means it wasn't finished yet), so wait for that and retry.
U="gui/\$(id -u)"
launchctl bootout "\$U/$LABEL" 2>/dev/null
for _ in \$(seq 1 20); do launchctl print "\$U/$LABEL" >/dev/null 2>&1 || break; sleep 1; done
for _ in 1 2 3; do
  if launchctl bootstrap "\$U" "$PLIST" 2>/dev/null; then echo "Engine started: http://localhost:$PORT"; exit 0; fi
  if launchctl kickstart -k "\$U/$LABEL" 2>/dev/null; then echo "Engine restarted: http://localhost:$PORT"; exit 0; fi
  sleep 3
done
launchctl unload "$PLIST" 2>/dev/null; sleep 2
if launchctl load -w "$PLIST"; then echo "Engine started: http://localhost:$PORT"; exit 0; fi
echo "Could not start the engine. Restart the Mac, then run: $HOME_DIR/start.sh"; exit 1
S
  chmod +x stop.sh start.sh
  ./start.sh || die "macOS would not start the engine; restart the Mac and run $HOME_DIR/start.sh"
else
  # Linux: run in the background now (use a systemd user service for start-on-boot).
  pkill -f "$HOME_DIR/tools/venv/bin/uvicorn" 2>/dev/null || true
  nohup "$HOME_DIR/run.sh" >>"$HOME_DIR/logs/engine.log" 2>&1 &
  printf '#!/bin/bash\npkill -f "%s/tools/venv/bin/uvicorn" && echo stopped\n' "$HOME_DIR" > stop.sh
  printf '#!/bin/bash\nnohup "%s/run.sh" >>"%s/logs/engine.log" 2>&1 &\necho started\n' "$HOME_DIR" "$HOME_DIR" > start.sh
fi
chmod +x stop.sh start.sh

for _ in $(seq 1 60); do
  curl -fs "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && break
  sleep 1
done
curl -fs "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 || die "the engine did not start; see $HOME_DIR/logs/engine.log"

TOKEN_NOW="$(set -a; . ./.env; printf '%s' "$ADMIN_TOKEN")"
# Make sure the server answering on the port is THIS engine (another program may hold the port).
CODE="000"
for _ in $(seq 1 20); do
  CODE="$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $TOKEN_NOW" "http://127.0.0.1:$PORT/api/overview")"
  [[ "$CODE" == 200 ]] && break
  sleep 1
done
if [[ "$CODE" != 200 ]]; then
  OTHER="$(lsof -nP -iTCP:$PORT -sTCP:LISTEN 2>/dev/null | awk 'NR>1{print $2}' | sort -u | tr '\n' ' ')"
  die "another program is using port $PORT (process ID: ${OTHER:-unknown}), so your engine cannot start.
  Stop it with:  kill ${OTHER:-<process ID>}   then run:  $HOME_DIR/start.sh"
fi
say "✅ The AI Money Engine is running"
info "Dashboard:           http://localhost:$PORT"
info "Dashboard password:  $TOKEN_NOW   (paste it in the 'Admin token' box, then Save)"
info "Settings file:       $HOME_DIR/.env"
info "Log file:            $HOME_DIR/logs/engine.log"
info "Stop / start:        $HOME_DIR/stop.sh   /   $HOME_DIR/start.sh"
if [[ "$OS" == "Darwin" ]]; then
  info "It starts by itself whenever you log in, and keeps the Mac awake while it runs."
  info "Keep the Mac plugged in. A MacBook with its lid closed still sleeps unless an external display is attached."
  info "To open the dashboard already logged in at any time: $HOME_DIR/open-dashboard.sh"
  info "To see a plain-language status report:               $HOME_DIR/status.sh"
  "$HOME_DIR/open-dashboard.sh" || true
fi
