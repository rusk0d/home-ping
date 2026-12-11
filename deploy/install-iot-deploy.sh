#!/bin/bash
# Install the deploy helper for a deploy user without a root login (#522), as root:
#
#   sudo bash deploy/install-iot-deploy.sh USER
#
# Shows the current state first and asks before changing anything. Then:
#   - deploy/iot-deploy -> /usr/local/sbin/iot-deploy (root:root 755)
#   - /etc/sudoers.d/iot-deploy: USER may run that script, and only it, without a password
#     (written to a temporary file and checked with visudo -c before it is moved in place)
#   - the code folders in /opt/iot that the deploy writes into are owned by iot (earlier deploys
#     unpacked as root, so a folder can still be root's; the files in them already are iot's)
# Files it replaces are kept in /root/iot-deploy-backup-<time>/. Ends by running the helper as
# USER through sudo -n, the way backend/deploy.sh does.
set -euo pipefail

user=${1:-}
[ -n "$user" ] || { echo "usage: sudo bash $0 USER" >&2; exit 2; }
[ "$(id -u)" -eq 0 ] || { echo "run as root (sudo bash $0 $user)" >&2; exit 2; }
id "$user" >/dev/null 2>&1 || { echo "no such user: $user" >&2; exit 2; }
[[ $user =~ ^[a-z_][a-z0-9_-]*$ ]] || { echo "unexpected user name: $user" >&2; exit 2; }

here=$(cd "$(dirname "$0")" && pwd)
src="$here/iot-deploy"
[ -f "$src" ] || { echo "missing $src" >&2; exit 2; }
APP=/opt/iot
BIN=/usr/local/sbin/iot-deploy
SUDOERS=/etc/sudoers.d/iot-deploy
rule="$user ALL=(root) NOPASSWD: $BIN"
code_dirs=(tools systemd fail2ban nginx)

echo "== Now"
if [ -f "$BIN" ]; then
  if cmp -s "$src" "$BIN"; then echo "  $BIN: same as the repo"; else echo "  $BIN: differs, will be replaced"; fi
else
  echo "  $BIN: missing, will be installed"
fi
if [ -f "$SUDOERS" ]; then
  if [ "$(cat "$SUDOERS")" = "$rule" ]; then echo "  $SUDOERS: same"; else echo "  $SUDOERS: differs, will be replaced:"; sed 's/^/      /' "$SUDOERS"; fi
else
  echo "  $SUDOERS: missing, will be added: $rule"
fi
for d in "${code_dirs[@]}"; do
  [ -d "$APP/$d" ] || continue
  owner=$(stat -c %U:%G "$APP/$d")
  [ "$owner" = iot:iot ] && echo "  $APP/$d: iot:iot" || echo "  $APP/$d: $owner, will be chowned to iot:iot (the folder only)"
done
others=$(find "$APP" -maxdepth 2 \( -path "$APP/venv" -o -path "$APP/backups" \) -prune -o ! -user iot -print 2>/dev/null || true)
if [ -n "$others" ]; then
  echo "  Not owned by iot (left alone, unless listed above):"
  sed 's/^/      /' <<< "$others"
fi

read -r -p "Install? [y/N] " answer
[ "$answer" = y ] || [ "$answer" = Y ] || { echo "Nothing changed."; exit 1; }

backup=/root/iot-deploy-backup-$(date +%Y%m%d-%H%M%S)
mkdir -p "$backup"
if [ -f "$BIN" ]; then cp -p "$BIN" "$backup/iot-deploy"; fi
if [ -f "$SUDOERS" ]; then cp -p "$SUDOERS" "$backup/sudoers.d-iot-deploy"; fi

install -o root -g root -m 755 "$src" "$BIN"

tmp=$(mktemp)
printf '%s\n' "$rule" > "$tmp"
chmod 440 "$tmp"
if ! visudo -cf "$tmp" >/dev/null; then
  rm -f "$tmp"
  echo "sudoers rule rejected by visudo, not installed" >&2
  exit 1
fi
chown root:root "$tmp"
mv "$tmp" "$SUDOERS"
if ! visudo -c >/dev/null; then
  echo "visudo -c fails with the new rule: putting the old one back" >&2
  rm -f "$SUDOERS"
  if [ -f "$backup/sudoers.d-iot-deploy" ]; then cp -p "$backup/sudoers.d-iot-deploy" "$SUDOERS"; fi
  exit 1
fi

for d in "${code_dirs[@]}"; do
  if [ -d "$APP/$d" ]; then chown iot:iot "$APP/$d"; fi
done
echo "Installed. Backup of replaced files: $backup"

echo "== Check: as $user, through sudo -n"
runuser -u "$user" -- sudo -n "$BIN" sums "$APP/server.py" | head -1
echo "OK: backend/deploy.sh can deploy as $user now"
