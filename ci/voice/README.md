# Offline verification of the stacked voice change

This evidence-only PR runs the Joint voice jobs on GitHub Actions. Do not merge
the harness into the release branches. Both jobs use SIM #294 with #296 as an
ancestor and AIbroker #210. The combined job also merges the pinned base revisions
in the disposable workspace. The job logs identify the sources and trees.

The existing SIM Telegram test world uses disposable PostgreSQL. The SIM client
connects via loopback to real Broker routers. Project lookup, key selection, billing,
the upstream session, tempo and Telegram are test doubles. No production credentials
or provider calls are used. The switches remain off. The control omits turn endings,
the next runs include them and an interruption. A separate explicit wrapper probe
exercises the disabled route and Live fallback before a final ordinary call.
Synthetic frame counts do not measure provider latency or sound quality.
