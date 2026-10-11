#!/bin/sh
# ONE-TIME install of the Interview Cockpit energy-saving wake daemon (owner 2026-10-12).
# Run ONCE on Alan's Mac (the ONLY time a sudo password is needed). After this, the server arms a
# real wake-from-sleep per собес by writing an epoch to the trigger file — NO per-call sudo, Mac
# sleeps normally and wakes only ~6 min before a собес.
#
#   cd <dir with these files> && sudo sh install.sh
#
# Uninstall:  sudo sh install.sh --uninstall
set -e
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
PLIST=/Library/LaunchDaemons/kz.systeam.cockpit.wake.plist
SCRIPT=/usr/local/libexec/cockpit-schedule-wake.sh
SUPPORT="/Library/Application Support/Cockpit"
SSH_USER="${COCKPIT_SSH_USER:-alanbaimukhan}"

if [ "$1" = "--uninstall" ]; then
  launchctl bootout system "$PLIST" 2>/dev/null || true
  rm -f "$PLIST" "$SCRIPT"
  /usr/bin/pmset schedule cancelall 2>/dev/null || true
  echo "cockpit wake daemon removed (support dir + log left in place)"
  exit 0
fi

mkdir -p "$SUPPORT" /usr/local/libexec
chown "$SSH_USER" "$SUPPORT"                 # the ssh user must be able to write the trigger file
install -m 755 "$SRC_DIR/cockpit-schedule-wake.sh" "$SCRIPT"
install -m 644 "$SRC_DIR/kz.systeam.cockpit.wake.plist" "$PLIST"
chown root:wheel "$PLIST" "$SCRIPT"
launchctl bootout system "$PLIST" 2>/dev/null || true
launchctl bootstrap system "$PLIST"
echo "installed: $PLIST + $SCRIPT ; trigger file -> $SUPPORT/next_wake (writable by $SSH_USER)"
echo "done — the Cockpit can now arm real wake-from-sleep with NO per-call sudo."
