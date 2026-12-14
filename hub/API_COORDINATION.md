# API coordination

**No API change is required for this branch.** These screens use the existing read-only requests in [the flow map](docs/redesign/architecture.md). No proposed fields are consumed, no permission model is inferred and no stub is part of a product build. The test registry is launched separately. Search remains a GET with public terms in the address. Display preferences stay in the browser.

## Questions for future work

These are possible contracts for discussion only. They are unimplemented and have no effect on the public directory. The service owner would have to determine tenancy, authentication, authorization, retention and the intended clinical use first.

| User goal | Possible request and response | What the Hub does today |
| --- | --- | --- |
| Understand which tools an organization permits | An authenticated `GET /workspace` might return `{ "organization": "example", "capabilities": ["runs.read"] }`. Only a trusted service can authorize actions. | All visitors have the same public view. The guide changes instructions only. |
| Inspect the progress of an existing synthetic sandbox job | An authorized `GET /runs/{id}` might return `{ "state": "needs_review", "version": "1.0.0", "sources": [], "confidence": null }`. Agree on provenance, uncertainty and failure handling before designing controls for starting or overriding jobs. | The evaluation page shows published aggregate results. Developers can copy local CLI instructions. |
| Review deployment and audit history | A scoped `GET /audit?cursor=…` might return `{ "events": [{ "at": "2026-01-01T00:00:00Z", "action": "version_changed", "outcome": "completed" }], "next": null }`. Agree on redaction and paging first. | IT can inspect signatures, key status, recalls, site evidence and version links. There is no operational feed. |

There is no request to implement these examples in this change. A future service should provide actual health, cost, policy, integration and clinical review data before the UI represents them.
