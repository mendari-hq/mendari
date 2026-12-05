#!/usr/bin/env bash
# Link decisions of one agent into a workflow run, then read the run whole (ADR-0030). Both
# request bodies are synthetic, from the bundled demo agent's own behaviour tests.
#
# MENDARI is the server (`mendari serve` listens on http://localhost:8000). With sign-in on,
# MENDARI_KEY is an API key (`ohk_…`, the `service` role); open mode ignores it. Needs curl and
# jq. CI runs this file against a local server (scripts/check_doc_snippets.py).

# step: first — Start a workflow run with a first decision
step1=$(curl -sS --fail-with-body -X POST \
  "$MENDARI/api/agents/mendari/portal-message-agent/decide" \
  -H "Authorization: Bearer $MENDARI_KEY" -H 'content-type: application/json' \
  -d '{"message": {"body": "Could you refill my lisinopril? I am running low."}}')
jq '{id, outcome, recommendation}' <<<"$step1"
first=$(jq -r .id <<<"$step1")

# step: after — Make a later decision in the same workflow run
curl -sS --fail-with-body -X POST \
  "$MENDARI/api/agents/mendari/portal-message-agent/decide?after=$first" \
  -H "Authorization: Bearer $MENDARI_KEY" -H 'content-type: application/json' \
  -d '{"message": {"subject": "Visit", "body": "I need to reschedule my appointment next week."}}' \
  | jq '{id, outcome, workflow_run, reasons}'

# step: read — Read the workflow run from any of its decisions
curl -sS --fail-with-body "$MENDARI/api/workflow-runs/$first" \
  -H "Authorization: Bearer $MENDARI_KEY" \
  | jq '{id, agent_id, shadow, decisions: [.decisions[] | {id, outcome, review_status, after}]}'
