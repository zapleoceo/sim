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

## Offline audio replay

On the combined stack a second test uses the actual FFmpeg tempo and phone
filter with two pre-rendered, non-personal eSpeak NG phrases mixed with the
bundled cafe asset. HTTP and WebSocket transports are fakes. It measures from
injection of a ready model turn until the first frame above -48 dBFS, intervals
between writes, and the longest internal silence. Audio is mono 48 kHz at output.
The streamed sample is replayed in 4799-byte chunks with 25 ms between chunks.
No runtime flags or providers are used. The four fallback cases must play
the same bytes as Live with turn ends. Before framing, PCM must also match
ordinary Live exactly. Ordinary Live plays complete 10 ms frames. With turn
ends the bridge preserves and zero-pads the final partial frame. The artifact contains inputs, PCM output in
WAV, timed WAVs including startup, frame timestamps and a Markdown report.
These are bridge timings only. Voice identity and service latency are outside
the scope of playback tests.
