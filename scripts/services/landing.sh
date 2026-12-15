#!/usr/bin/env bash
# Installs nginx on the Pi and serves landing/index.html on port 80.
# Run via: ./lightsctl.sh landing-setup
# Update the page later with: ./lightsctl.sh landing-deploy
set -euo pipefail

PI_HOST="${PI_HOST:-}"
PI_USER="${PI_USER:-pi}"
QLC_PORT="${QLC_PORT:-9999}"
LANDING_SRC="${LANDING_SRC:-}"   # set by lightsctl.sh to SCRIPT_DIR/landing/index.html

# QLC+ URL - use custom if set, otherwise default to http://PI_HOST:QLC_PORT
QLC_URL="${QLC_URL:-http://${PI_HOST}:${QLC_PORT}}"
CONTROL_PORT="${CONTROL_PORT:-5000}"
CONTROL_URL="${CONTROL_URL:-http://${PI_HOST}:${CONTROL_PORT}}"

# Landing page branding variables with defaults
LANDING_TITLE="${LANDING_TITLE:-Lighting Controller}"
LANDING_STUDIO_NAME="${LANDING_STUDIO_NAME:-Your Studio}"
LANDING_SUBTITLE="${LANDING_SUBTITLE:-Lighting Controller}"
LANDING_BUTTON_TEXT="${LANDING_BUTTON_TEXT:-Lighting Control}"
LANDING_FOOTER_TEXT="${LANDING_FOOTER_TEXT:-lights.local}"

if [[ -z "$PI_HOST" ]]; then
  echo "Set PI_HOST to the Pi's IP or hostname."
  exit 1
fi

if [[ -z "$LANDING_SRC" || ! -f "$LANDING_SRC" ]]; then
  echo "landing/index.html not found at ${LANDING_SRC}" >&2
  exit 1
fi

REMOTE_HTML="/var/www/html/index.html"
NGINX_SITE="/etc/nginx/sites-available/lights"

# Inject all variables into the HTML before uploading
RENDERED="$(mktemp /tmp/qlc-landing-XXXXXX.html)"
trap "rm -f '$RENDERED'" EXIT
sed -e "s|__QLC_PORT__|${QLC_PORT}|g" \
    -e "s|__CONTROL_PORT__|${CONTROL_PORT}|g" \
    -e "s|__QLC_TLS_PORT__|${QLC_TLS_PORT:-9443}|g" \
    -e "s|__QLC_WEB_LAN__|${QLC_WEB_LAN:-0}|g" \
    -e "s|__CONTROL_TLS_PORT__|${CONTROL_TLS_PORT:-5443}|g" \
    -e "s|__LANDING_TITLE__|${LANDING_TITLE}|g" \
    -e "s|__LANDING_STUDIO_NAME__|${LANDING_STUDIO_NAME}|g" \
    -e "s|__LANDING_SUBTITLE__|${LANDING_SUBTITLE}|g" \
    -e "s|__LANDING_BUTTON_TEXT__|${LANDING_BUTTON_TEXT}|g" \
    -e "s|__LANDING_FOOTER_TEXT__|${LANDING_FOOTER_TEXT}|g" \
    "$LANDING_SRC" > "$RENDERED"

# Install nginx if not already present
ssh "${PI_USER}@${PI_HOST}" "sudo bash -s" <<EOF
set -euo pipefail
if ! command -v nginx >/dev/null 2>&1; then
  apt-get update -q
  apt-get install -y -q nginx
fi
systemctl enable nginx
systemctl start nginx || true
EOF

# Push the rendered HTML
scp "$RENDERED" "${PI_USER}@${PI_HOST}:/tmp/qlc-landing.html"
ssh "${PI_USER}@${PI_HOST}" "sudo mv /tmp/qlc-landing.html ${REMOTE_HTML} && sudo chmod 644 ${REMOTE_HTML}"

# Write nginx site config (only once — skip if already configured)
ssh "${PI_USER}@${PI_HOST}" "sudo bash -s" <<EOF
set -euo pipefail
if [[ ! -f "${NGINX_SITE}" ]]; then
  cat > "${NGINX_SITE}" <<NGINX
server {
    listen 80 default_server;
    listen [::]:80 default_server;
    root /var/www/html;
    index index.html;
    server_name _;
    location / { try_files \\\$uri \\\$uri/ =404; }
}
NGINX
  ln -sf "${NGINX_SITE}" /etc/nginx/sites-enabled/lights
  rm -f /etc/nginx/sites-enabled/default
  nginx -t && systemctl reload nginx
fi
EOF

# Open ufw port 80 if ufw is active
ssh "${PI_USER}@${PI_HOST}" "sudo bash -s" <<'EOF'
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  ufw allow 80/tcp comment 'HTTP landing page' 2>/dev/null || true
fi
EOF

echo "Landing page live at http://${PI_HOST}"
echo "Control server:    http://<origin>:${CONTROL_PORT}/"
if [[ "${QLC_WEB_LAN:-0}" == "1" ]]; then
  echo "QLC+ dashboard:    http://<origin>:${QLC_PORT}/"
else
  echo "QLC+ dashboard:    hidden on the LAN (port ${QLC_PORT} is closed; ./lightsctl.sh open-web)"
fi
echo "(Links resolve dynamically based on visitor's hostname)"
echo ""
echo "Branding:"
echo "  Title: ${LANDING_TITLE}"
echo "  Studio: ${LANDING_STUDIO_NAME}"
echo "  Subtitle: ${LANDING_SUBTITLE}"
echo "  Button: ${LANDING_BUTTON_TEXT}"
echo "  Footer: ${LANDING_FOOTER_TEXT}"
