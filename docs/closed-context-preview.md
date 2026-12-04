# Closed context comparison

The CI-only caller in `backend/tests/services/test_closed_preview.py` runs the real SIM
reply-context builder on disposable persona and chat rows. Arm A is the unmodified prompt;
arm B adds one synthetic, explicitly selected record as data to the user message. An absent
record yields identical arms. The exact persona, chat, record reference and revision must
match; different chats of the same persona are not interchangeable. The original reply
context and stored data do not change.

The comparison helper has no endpoint, connector, queue, credentials, model calls, or
messenger delivery. No client or worker invokes it. The ordinary PR “Backend and PostgreSQL”
job runs the integration test on disposable PostgreSQL. This is a comparison of model
inputs, not an evaluation of model answers or proof of production integration.

Connecting a real provider is a separate activation: require an independently approved
allowlist and source-side read grant restricted to the preview dataset, authenticated
owner-only preview, and no path to channel delivery or shared personal history. A caller
must not construct its grant from the requested fact. Until those conditions are verified,
leave the provider disconnected.
