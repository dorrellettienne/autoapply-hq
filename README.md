# AutoApply HQ 2.5 | Private source snapshot

Personal AI-assisted application workflow, published here as a new code-only snapshot.

- **backend/**: Python, SQLite, application workflow, CV orchestration and private publisher. Use the included isolated tests with the dependencies in pyproject.toml.
- **site/**: React / Vinext interface, owner-gated Site routes, manual handoff, schema and test fixtures. The live Site binding is intentionally omitted.
- **demo/**: synthetic example. It does not contact an employer, run a live worker or store real candidate data.

Two independent tracks keep CV preparation available even when an employer form cannot be inspected. The candidate can review the PDF and use a manual handoff; opening an employer page never records submission. Automated submission remains subject to verification, duplicate protection and separate candidate authorisation.

This is not a live backup, a commercial release, or a deployable copy of the owner environment. No Git history, application databases, CVs, deployment bindings, credentials, scheduler state or account files are included. Non-production placeholders replace private deployment identifiers. Do not connect this snapshot to production; explicitly configure any development integrations and use synthetic data.
