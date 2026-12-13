# Office v2 `AgentRunner` in SIM

Office v2 (muai, stage E9) describes every agent — an Office executor or a SIM persona — with
one schema: a Broker model + hub connectors + assignments (muai `vera3/docs/office-agents.md`,
`vera3/docs/agent-def.schema.json`). Running one goes through one port, `AgentRunner`, with two
implementations: Vera's (muai `VeraAgentRunner`) and SIM's, checked by one contract suite.
Baseline v1 §3: a shared contract and two implementations now; a shared package only once the
contract has settled and a second live adapter exists.

## Port

`sim/domain/office_agent.py` — the same shape as muai `vera_shared/office/ports/agent_runner.py`
(`CONTRACT_VERSION = "e0-1"`): `AgentDef(agent_def_id, version, model, connectors, persona)`,
`Assignment(assignment_id, agent_def_id, prompt, output_schema, priority, deadline_s)`,
`RunResult(status ok|invalid_output|quota_wait|failed, output, model, details)`,
`AgentRunner.run(agent_def, assignment, payload)`. Change it only together with muai.

## SIM's implementation

`sim/services/office_agent_runner.py` — `OfficeAgentRunner(runner, purpose, key_tier,
max_tokens)` on top of SIM's own `AgentRunner.ask` (journal `llm_call`, key tier), so an Office
agent call is logged like any role's. `ask` now takes either a role's pydantic model or a ready
JSON Schema (an assignment's `output_schema`).

- Prompt is minimal (owner, room #8616): the persona as the system message, the assignment and
  its input JSON as the user message (`office_messages`), nothing else.
- `ok` only with an output that passed `output_schema` (jsonschema, draft 2020-12); the answer
  is read with `plan_check.extract_json` (fences and stray words tolerated); otherwise
  `invalid_output` with up to 5 errors.
- A Broker `PortError` → `quota_wait` when it is a quota refusal (`is_quota`: HTTP 429 or a
  quota code/text — the Broker has no separate quota error for SIM yet), else `failed`. No
  other model is tried.
- An assignment of another agent → `ValueError` before any call: the scope is not shared, a
  persona never gets another agent's access.
- `purpose` is the journal purpose of the SIM role this agent stands for.
- Capabilities are explicit (`capabilities`, empty here; Vera's runner declares `lanes`). SIM's
  `LlmPort` has no Broker lanes yet (plan step S1), so an `interactive` assignment is refused
  before any call (`failed`, `reason = "unsupported_priority"`) instead of silently running as
  batch (Dot #8688).
- The runner enforces the assignment's `deadline_s` itself (`failed`, `reason = "deadline"`),
  the same as Vera's runner; answers are read the same way (`extract_json`).

## Contract suite

`tests/office/agent_runner_contract.py` is muai `vera3/tests/unit/agent_runner_contract.py`
copied verbatim, except the line marked `port-import` (suite `e9-2`). `tests/office/test_office_agent_runner.py`
runs every case against `OfficeAgentRunner` with a scripted `LlmPort` and pins the suite
version and digest (`suite_digest()`: sha256 without the `port-import` line and blank lines) that
muai publishes in `vera3/docs/office-agents.md`. A suite change is a new version and a PR in both
repositories.
