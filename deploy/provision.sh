#!/usr/bin/env bash
# Sets up (or re-checks) the server from the files in deploy/, backend/ and web/ (#507).
# Run as root on the server (Ubuntu 24.04), from a copy of the repo:
#
#   deploy/provision.sh --domain example.com --check   # show what would change, change nothing
#   deploy/provision.sh --domain example.com           # do it
#
# --broker-host HOST: the host the web page's MQTT connection goes to (MQTT_CONFIG.url in
# web/config.js), for the CSP in the headers snippet; default www.<domain>.
# --deploy-user USER: the login backend/deploy.sh uses; gets the sudoers entry for the deploy
# helper /usr/local/sbin/iot-deploy (#524). Without it an existing entry is left alone.
#
# Safe to run again: a file that is already the same is left alone, one that differs is
# backed up to /root/provision-backup-<time>/ first. nginx and fail2ban are validated before
# they are reloaded, and the backed-up files are put back if the check fails.
#
# Files that are only installed when missing, never overwritten (the server's copy has
# more than the repo's):
#   - the nginx site: certbot adds the TLS lines to it on its first run
#   - /etc/mosquitto/acl: the repo has an example with a placeholder account
#
# What it does NOT do (it prints these as next steps): issue the certificate (certbot asks
# questions), create the Mosquitto accounts, write /opt/iot/.env or the Firebase JSON, copy
# the backend (backend/deploy.sh does that), restore the database (README "Backups").
#
# --root DIR installs under DIR and skips apt, ufw, useradd and every service command. It is
# for testing the script on a PC, not for use on the server.
set -euo pipefail

usage() { sed -n '2,6p' "$0"; exit 2; }

DOMAIN="" BROKER="" CHECK=0 ROOT="" DEPLOY_USER=""
while [ $# -gt 0 ]; do
    case "$1" in
        --domain) DOMAIN="${2:-}"; shift 2 ;;
        --broker-host) BROKER="${2:-}"; shift 2 ;;
        --deploy-user) DEPLOY_USER="${2:-}"; shift 2 ;;
        --check) CHECK=1; shift ;;
        --root) ROOT="${2:-}"; shift 2 ;;
        *) usage ;;
    esac
done
[ -n "$DOMAIN" ] || usage
BROKER="${BROKER:-www.$DOMAIN}"
for h in "$DOMAIN" "$BROKER"; do
    case "$h" in *[!a-z0-9.-]*|.*|*.) echo "not a host name: $h" >&2; exit 2 ;; esac
done
if [ -n "$DEPLOY_USER" ] && ! [[ $DEPLOY_USER =~ ^[a-z_][a-z0-9_-]*$ ]]; then
    echo "not a user name: $DEPLOY_USER" >&2; exit 2
fi
if [ -z "$ROOT" ] && [ "$(id -u)" -ne 0 ]; then echo "run as root" >&2; exit 1; fi
if [ -n "$DEPLOY_USER" ] && [ -z "$ROOT" ] && ! id "$DEPLOY_USER" >/dev/null 2>&1; then
    echo "no such user: $DEPLOY_USER" >&2; exit 2
fi

REPO="$(cd "$(dirname "$0")/.." && pwd)"
BACKUP="$ROOT/root/provision-backup-$(date +%Y%m%d-%H%M%S)"
CHANGED=()      # files installed or replaced in this run
NEXT=()         # steps left for the person running it
real() { [ -z "$ROOT" ]; }                       # on a real server, not a --root test
say() { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }

# install_file SRC DEST MODE OWNER [missing-only]: SRC with the placeholders filled in
# (example.org: the domain; BROKER_HOST: the broker host). A file that still has one left
# after that is never installed (#511): nginx -t wouldn't notice a CSP for wss://BROKER_HOST.
install_file() {
    local src="$1" dest="$ROOT$2" mode="$3" owner="$4" only_missing="${5:-}" tmp
    tmp="$(mktemp)"
    sed -e "s/example\.org/$DOMAIN/g" -e "s/BROKER_HOST/$BROKER/g" "$src" > "$tmp"
    if grep -qE 'example\.org|BROKER_HOST' "$tmp"; then
        echo "placeholder left in $2 after filling in; not installing anything more" >&2
        rm -f "$tmp"; exit 1
    fi
    if [ -e "$dest" ] && cmp -s "$tmp" "$dest"; then
        say "  same     $2"; rm -f "$tmp"; return 0
    fi
    if [ -e "$dest" ] && [ -n "$only_missing" ]; then
        say "  kept     $2 (exists and differs from the repo; never overwritten)"
        if [ "$CHECK" = 1 ]; then diff -u "$dest" "$tmp" | sed 's/^/           /' | head -40 || true; fi
        rm -f "$tmp"; return 0
    fi
    if [ "$CHECK" = 1 ]; then
        if [ -e "$dest" ]; then
            say "  differs  $2"; diff -u "$dest" "$tmp" | sed 's/^/           /' | head -40 || true
        else
            say "  missing  $2"
        fi
        rm -f "$tmp"; return 0
    fi
    if [ -e "$dest" ]; then
        mkdir -p "$BACKUP$(dirname "$2")"; cp -a "$dest" "$BACKUP$2"
    fi
    mkdir -p "$(dirname "$dest")"
    install -m "$mode" "$tmp" "$dest"
    real && chown "$owner" "$dest"
    rm -f "$tmp"
    CHANGED+=("$2"); say "  wrote    $2"
}

changed_any() {   # changed_any PREFIX...: was a file under one of these paths written?
    local f p
    for f in "${CHANGED[@]+"${CHANGED[@]}"}"; do for p in "$@"; do
        case "$f" in "$p"*) return 0 ;; esac
    done; done
    return 1
}

restore_backup() {   # put back the files backed up under these paths
    local p f
    for p in "$@"; do
        [ -e "$BACKUP$p" ] || continue
        while IFS= read -r -d '' f; do
            cp -a "$f" "$ROOT${f#"$BACKUP"}"; say "  restored ${f#"$BACKUP"}"
        done < <(find "$BACKUP$p" -type f -print0)
    done
}

run() { if [ "$CHECK" = 1 ]; then say "  would run: $*"; elif real; then "$@"; else say "  (test) $*"; fi; }

# ---------------------------------------------------------------------------
step "Packages"
PKGS=(nginx mosquitto mosquitto-clients fail2ban python3-venv sqlite3 ufw)
MISSING=()
if real; then
    for p in "${PKGS[@]}"; do dpkg -s "$p" >/dev/null 2>&1 || MISSING+=("$p"); done
fi
if [ ${#MISSING[@]} -eq 0 ]; then say "  all installed"; else run apt-get install -y "${MISSING[@]}"; fi
if real && ! command -v certbot >/dev/null; then
    NEXT+=("Install certbot with its nginx plugin (the current server doesn't use apt's).")
fi

step "User iot and /opt/iot"
if real && ! id iot >/dev/null 2>&1; then
    run useradd --system --home-dir /opt/iot --shell /usr/sbin/nologin iot
else
    say "  user iot exists"
fi
if [ ! -d "$ROOT/opt/iot" ]; then
    if [ "$CHECK" = 1 ]; then say "  missing  /opt/iot"
    else
        mkdir -p "$ROOT/opt/iot"; chmod 750 "$ROOT/opt/iot"
        if real; then chown iot:iot /opt/iot; fi
        say "  created  /opt/iot"
    fi
fi

step "Firewall"
if real; then
    for r in 22/tcp 80/tcp 443/tcp 8883/tcp; do
        ufw status | grep -qE "^$r +ALLOW" || run ufw allow "$r"
    done
    if ip link show tailscale0 >/dev/null 2>&1; then
        ufw status | grep -qE "^9105/tcp on tailscale0 +ALLOW" || run ufw allow in on tailscale0 to any port 9105 proto tcp
    else
        NEXT+=("Tailscale isn't up: the metrics site (9105) stays closed until 'ufw allow in on tailscale0 to any port 9105 proto tcp'.")
    fi
    ufw status | grep -q "^Status: active" || run ufw --force enable
fi
say "  22, 80, 443, 8883 open; 9105 only on tailscale0"

# ---------------------------------------------------------------------------
step "nginx"
install_file "$REPO/deploy/nginx/home-ping.conf" "/etc/nginx/sites-available/$DOMAIN" 644 root:root missing-only
install_file "$REPO/deploy/nginx/home-ping-limits.conf" /etc/nginx/conf.d/home-ping-limits.conf 644 root:root
install_file "$REPO/web/nginx/security-headers.conf" /etc/nginx/snippets/home-ping-headers.conf 644 root:root
install_file "$REPO/backend/nginx/home-ping-metrics.conf" /etc/nginx/sites-available/home-ping-metrics.conf 644 root:root
NEW_LINKS=()
for site in "$DOMAIN" home-ping-metrics.conf; do
    if [ ! -e "$ROOT/etc/nginx/sites-enabled/$site" ] && [ ! -L "$ROOT/etc/nginx/sites-enabled/$site" ]; then
        if [ "$CHECK" = 1 ]; then say "  missing  /etc/nginx/sites-enabled/$site"; continue; fi
        ln -s "/etc/nginx/sites-available/$site" "$ROOT/etc/nginx/sites-enabled/$site"
        say "  linked   /etc/nginx/sites-enabled/$site"
        CHANGED+=("/etc/nginx/sites-enabled/$site"); NEW_LINKS+=("/etc/nginx/sites-enabled/$site")
    fi
done
[ -d "$ROOT/var/www/$DOMAIN" ] || NEXT+=("Web page: copy web/ to /var/www/$DOMAIN and create config.js from config.example.js.")
if [ "$CHECK" = 0 ] && changed_any /etc/nginx; then
    if ! real; then say "  (test) nginx -t && systemctl reload nginx"
    elif nginx -t; then systemctl reload nginx; say "  nginx reloaded"
    else
        say "  nginx -t failed: putting the old files back"
        restore_backup /etc/nginx
        for l in "${NEW_LINKS[@]+"${NEW_LINKS[@]}"}"; do rm -f "$l"; say "  removed  $l"; done
        nginx -t && systemctl reload nginx
        exit 1
    fi
fi
if [ ! -d "$ROOT/etc/letsencrypt/live/$DOMAIN" ]; then
    NEXT+=("Certificate: certbot --nginx -d $DOMAIN -d www.$DOMAIN, then run this script again (it installs Mosquitto's copy).")
fi

# ---------------------------------------------------------------------------
step "Certificate hook for Mosquitto"
install_file "$REPO/deploy/certbot/mosquitto.sh" /etc/letsencrypt/renewal-hooks/deploy/mosquitto.sh 755 root:root
if [ -d "$ROOT/etc/letsencrypt/live/$DOMAIN" ] && [ ! -e "$ROOT/etc/mosquitto/certs/fullchain.pem" ]; then
    run mkdir -p "$ROOT/etc/mosquitto/certs"
    if [ "$CHECK" = 0 ] && real; then
        RENEWED_LINEAGE="/etc/letsencrypt/live/$DOMAIN" /etc/letsencrypt/renewal-hooks/deploy/mosquitto.sh
        say "  copied the certificate to /etc/mosquitto/certs/"
    fi
fi

# ---------------------------------------------------------------------------
step "Mosquitto"
install_file "$REPO/deploy/mosquitto/mosquitto.conf" /etc/mosquitto/mosquitto.conf 644 root:root
install_file "$REPO/deploy/mosquitto/acl.example" /etc/mosquitto/acl 640 mosquitto:mosquitto missing-only
if changed_any /etc/mosquitto/acl; then
    NEXT+=("Mosquitto ACL: /etc/mosquitto/acl is the example; replace 'user <name>' with each web account.")
fi
for f in passwd passwd-nodes; do
    [ -e "$ROOT/etc/mosquitto/$f" ] || NEXT+=("Mosquitto accounts: /etc/mosquitto/$f is missing (deploy/README.md step 4).")
done
if [ "$CHECK" = 0 ] && changed_any /etc/mosquitto; then
    if [ ! -e "$ROOT/etc/mosquitto/certs/fullchain.pem" ] || [ ! -e "$ROOT/etc/mosquitto/passwd-nodes" ]; then
        say "  not restarted: the certificate or a password file is still missing"
    elif ! real; then say "  (test) systemctl restart mosquitto"
    else
        # No config test in Mosquitto 2.0: restart, and go back if it doesn't come up
        systemctl restart mosquitto; sleep 2
        if systemctl is-active --quiet mosquitto; then say "  mosquitto restarted"
        else
            say "  mosquitto didn't start: putting the old files back"
            journalctl -u mosquitto -n 20 --no-pager || true
            restore_backup /etc/mosquitto; systemctl restart mosquitto; exit 1
        fi
    fi
fi

# ---------------------------------------------------------------------------
step "systemd units"
for u in "$REPO"/backend/systemd/*.service "$REPO"/backend/systemd/*.timer; do
    install_file "$u" "/etc/systemd/system/$(basename "$u")" 644 root:root
done
if [ "$CHECK" = 0 ] && changed_any /etc/systemd/system; then
    if real; then
        systemctl daemon-reload
        systemd-analyze verify /etc/systemd/system/iot-*.service /etc/systemd/system/iot-*.timer || true
        systemctl enable iot-backup.timer iot-backup-drill.timer
        if [ -e /opt/iot/server.py ]; then
            systemctl enable iot-backend
            NEXT+=("A unit changed: systemctl restart iot-backend (a short gap in ingestion).")
        fi
    else
        say "  (test) systemctl daemon-reload; enable the timers"
    fi
fi
[ -e "$ROOT/opt/iot/server.py" ] || NEXT+=("Backend: README 'Production setup' (.env, Firebase JSON, venv), then backend/deploy.sh.")

# ---------------------------------------------------------------------------
step "fail2ban"
install_file "$REPO/backend/fail2ban/home-ping-api.conf" /etc/fail2ban/filter.d/home-ping-api.conf 644 root:root
install_file "$REPO/backend/fail2ban/home-ping-api.local" /etc/fail2ban/jail.d/home-ping-api.local 644 root:root
if [ "$CHECK" = 0 ] && changed_any /etc/fail2ban; then
    if ! real; then say "  (test) fail2ban-client -t && systemctl reload fail2ban"
    elif fail2ban-client -t >/dev/null; then
        systemctl reload fail2ban
        fail2ban-client status home-ping-api | grep -q "access.log" \
            || NEXT+=("fail2ban: the jail doesn't list /var/log/nginx/access.log (README 'API brute-force protection').")
        say "  fail2ban reloaded"
    else
        say "  fail2ban-client -t failed: putting the old files back"
        restore_backup /etc/fail2ban; exit 1
    fi
fi

# ---------------------------------------------------------------------------
# The deploy helper (#522, #524): backend/deploy.sh runs every server step through it with
# sudo -n, so its login needs no root. Same files as deploy/install-iot-deploy.sh.
step "Deploy helper"
install_file "$REPO/deploy/iot-deploy" /usr/local/sbin/iot-deploy 755 root:root
SUDOERS=/etc/sudoers.d/iot-deploy
if [ -n "$DEPLOY_USER" ]; then
    rule="$(mktemp)"
    printf '%s ALL=(root) NOPASSWD: /usr/local/sbin/iot-deploy\n' "$DEPLOY_USER" > "$rule"
    if real && ! visudo -cf "$rule" >/dev/null; then
        echo "visudo rejects the sudoers entry for $DEPLOY_USER; not installing it" >&2
        rm -f "$rule"; exit 1
    fi
    install_file "$rule" "$SUDOERS" 440 root:root
    rm -f "$rule"
    if [ "$CHECK" = 0 ] && changed_any "$SUDOERS"; then
        if ! real; then say "  (test) visudo -c"
        elif ! visudo -c >/dev/null; then
            say "  visudo -c failed: putting the old entry back"
            rm -f "$SUDOERS"; restore_backup "$SUDOERS"; exit 1
        fi
    fi
elif [ -e "$ROOT$SUDOERS" ]; then
    say "  kept     $SUDOERS (no --deploy-user given)"
else
    say "  missing  $SUDOERS"
    NEXT+=("Deploy user: run again with --deploy-user USER, so backend/deploy.sh can deploy as USER.")
fi
# Earlier root deploys left these folders root's; the helper unpacks as iot
for d in tools systemd fail2ban nginx; do
    [ -d "$ROOT/opt/iot/$d" ] || continue
    if real && [ "$(stat -c %U:%G "/opt/iot/$d")" = iot:iot ]; then continue; fi
    if [ "$CHECK" = 1 ]; then say "  would chown iot:iot /opt/iot/$d"
    elif real; then chown iot:iot "/opt/iot/$d"; say "  chowned  /opt/iot/$d"
    else say "  (test) chown iot:iot /opt/iot/$d"
    fi
done

# ---------------------------------------------------------------------------
step "Summary"
if [ "$CHECK" = 1 ]; then
    say "  --check: nothing was changed"
elif [ ${#CHANGED[@]} -eq 0 ]; then
    say "  nothing to change"
else
    say "  changed: ${CHANGED[*]}"
    [ -d "$BACKUP" ] && say "  old copies in ${BACKUP#"$ROOT"}"
fi
if [ ${#NEXT[@]} -gt 0 ]; then
    say ""; say "Left to do by hand:"
    for n in "${NEXT[@]}"; do say "  - $n"; done
fi
