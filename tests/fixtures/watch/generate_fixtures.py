#!/usr/bin/env python3
"""Regenerate the `hermes cron` output fixtures next to this file.

The fixtures carry invisible SGR escapes, so they are generated rather than
hand-edited. Their shape is copied from hermes v0.19.1: hermes_cli/cron.py's
cron_list() prints the box header, a two-space job header, four-space fields,
`Last run:  <timestamp>  <status>`, `Execution: <status>  <id>`, and the
yellow `Delivery failed:` marker, then _warn_if_gateway_not_running() may
append its block; cron_runs() prints one record per line with the status
left-justified to nine columns and the error indented under it.

hermes_cli/colors.py only emits escapes when stdout is a TTY, so the piped
fixtures carry none and the TTY ones carry SGR only.
"""

import os

FIX = os.path.dirname(os.path.abspath(__file__))

RESET = "\033[0m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
CYAN = "\033[36m"

BOX_TOP = "┌─────────────────────────────────────────────────────────────────────────┐"
BOX_MID = "│                         Scheduled Jobs                                  │"
BOX_BOT = "└─────────────────────────────────────────────────────────────────────────┘"

WATCH_ID = "a3f9c21b4e77"
OTHER_ID = "71c4de90aa12"
WORKDIR = "/srv/watch/project"

CUR_EXEC = "6b1d0d0c9a4f4d5f8e2b7c3a1f0e9d88"
PRIOR_EXEC = "5a0c9e7d2b3f41a6b8d4c2e0f1a39b77"
OLDER_EXEC = "4e8b7a6c5d4f39a2b1c0d9e8f7a65544"
OTHER_EXEC = "0d6f0a1e8c7b4a2d9e5f3c1b0a998877"


def write(name, lines):
    with open(os.path.join(FIX, name), "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


# --- hermes cron list --all, piped (should_use_color() False -> no escapes)
write("cron_list_ok.txt", [
    "",
    BOX_TOP,
    BOX_MID,
    BOX_BOT,
    "",
    f"  {WATCH_ID} [active]",
    "    Name:      deepsearch-watch-all",
    "    Schedule:  every 6 hours",
    "    Repeat:    ∞",
    "    Next run:  2026-08-27T18:00:00+00:00",
    "    Deliver:   telegram",
    "    Skills:    deepsearch",
    f"    Workdir:   {WORKDIR}",
    "    Last run:  2026-08-27T12:00:04+00:00  ok",
    f"    Execution: running  {CUR_EXEC}",
    "",
    f"  {OTHER_ID} [active]",
    "    Name:      morning-briefing",
    "    Schedule:  every day at 07:00",
    "    Repeat:    ∞",
    "    Next run:  2026-08-28T07:00:00+00:00",
    "    Deliver:   local",
    "    Skills:    news",
    "    Workdir:   /srv/briefing",
    "    Last run:  2026-08-27T07:00:11+00:00  ok",
    f"    Execution: completed  {OTHER_EXEC}",
    "",
])

# --- hermes cron list --all, attached to a TTY: hermes_cli.colors is on, so
# the job id, the state tag, the failed last-run line and the delivery-failure
# marker all carry SGR codes. Also carries the gateway-not-running warning.
write("cron_list_failed.txt", [
    "",
    CYAN + BOX_TOP + RESET,
    CYAN + BOX_MID + RESET,
    CYAN + BOX_BOT + RESET,
    "",
    f"  {YELLOW}{WATCH_ID}{RESET} {GREEN}[active]{RESET}",
    "    Name:      deepsearch-watch-all",
    "    Schedule:  every 6 hours",
    "    Repeat:    ∞",
    "    Next run:  2026-08-27T18:00:00+00:00",
    "    Deliver:   telegram",
    "    Skills:    deepsearch",
    f"    Workdir:   {WORKDIR}",
    f"    Last run:  2026-08-27T12:00:04+00:00  {RED}error: delivery failed{RESET}",
    f"    Execution: running  {CUR_EXEC}",
    f"    {YELLOW}⚠ Delivery failed:{RESET} telegram gateway returned HTTP 502",
    "",
    f"  {YELLOW}{OTHER_ID}{RESET} {YELLOW}[paused]{RESET}",
    "    Name:      morning-briefing",
    "    Schedule:  every day at 07:00",
    "    Repeat:    ∞",
    "    Next run:  2026-08-28T07:00:00+00:00",
    "    Deliver:   local",
    "    Skills:    news",
    "    Workdir:   /srv/briefing",
    "",
    YELLOW + "  ⚠  Gateway is not running — jobs won't fire automatically." + RESET,
    DIM + "     Start it with: hermes gateway install" + RESET,
    DIM + "                    sudo hermes gateway install --system  # Linux servers" + RESET,
    DIM + "     Check status:  hermes cron status" + RESET,
])

# --- hermes cron runs <job-id>: newest first (claimed_at DESC), status
# left-justified to 9 columns, error text on its own indented line.
write("cron_runs_ok.txt", [
    f"{CUR_EXEC}  {'running':<9}  job={WATCH_ID}  source=cron  2026-08-27T18:00:00.418293+00:00",
    f"{PRIOR_EXEC}  {'completed':<9}  job={WATCH_ID}  source=cron  2026-08-27T12:00:00.201884+00:00",
    f"{OLDER_EXEC}  {'completed':<9}  job={WATCH_ID}  source=cron  2026-08-27T06:00:00.117420+00:00",
])

write("cron_runs_failed.txt", [
    f"{CUR_EXEC}  {'running':<9}  job={WATCH_ID}  source=cron  2026-08-27T18:00:00.418293+00:00",
    f"{PRIOR_EXEC}  {'failed':<9}  job={WATCH_ID}  source=cron  2026-08-27T12:00:00.201884+00:00",
    "    delivery failed: telegram gateway returned HTTP 502",
    f"{OLDER_EXEC}  {'completed':<9}  job={WATCH_ID}  source=cron  2026-08-27T06:00:00.117420+00:00",
])

# --- the same records seen through a colourising pager/wrapper: cron_runs()
# itself prints unstyled, so every escape here is injected downstream. The
# parser has to strip before it reads, whatever the provenance.
write("cron_runs_ansi.txt", [
    f"{DIM}{CUR_EXEC}{RESET}  {'running':<9}  job={WATCH_ID}  source=cron  2026-08-27T18:00:00.418293+00:00",
    f"{DIM}{PRIOR_EXEC}{RESET}  {GREEN}{'completed':<9}{RESET}  job={WATCH_ID}  source=cron  2026-08-27T12:00:00.201884+00:00",
    f"{DIM}{OLDER_EXEC}{RESET}  {GREEN}{'completed':<9}{RESET}  job={WATCH_ID}  source=cron  2026-08-27T06:00:00.117420+00:00",
])

print("written:", sorted(os.listdir(FIX)))
