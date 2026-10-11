#!/bin/sh
# Interview Cockpit — energy-saving scheduled wake (owner 2026-10-12).
# Root LaunchDaemon ProgramArguments target. Triggered by WatchPaths when the server drops an epoch
# into the trigger file; re-arms exactly ONE real wake-from-sleep via pmset (the only mechanism that
# wakes a sleeping Apple-Silicon Mac). No per-call sudo: the daemon is root, installed once. The Mac
# sleeps normally and only wakes ~6 min before a собес.
F="/Library/Application Support/Cockpit/next_wake"
LOG="/var/log/cockpit-wake.log"
[ -r "$F" ] || exit 0
EPOCH=$(head -n1 "$F" | tr -cd '0-9')
[ -n "$EPOCH" ] || exit 0
# ignore a stale/past time (don't arm a wake in the past)
NOW=$(date +%s)
[ "$EPOCH" -gt "$NOW" ] || { echo "$(date) skip past epoch $EPOCH" >> "$LOG"; exit 0; }
WHEN=$(date -r "$EPOCH" "+%m/%d/%y %H:%M:%S")      # Mac-local tz, pmset's required format
/usr/bin/pmset schedule cancelall 2>/dev/null       # one armed event, no pile-up
/usr/bin/pmset schedule wake "$WHEN"
echo "$(date) armed wake for $WHEN (epoch $EPOCH)" >> "$LOG"
/usr/bin/pmset -g sched >> "$LOG" 2>&1
