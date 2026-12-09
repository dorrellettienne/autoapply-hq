# Job Match & Application Tracker

**An AI agent for evidence-based job discovery and application tracking.** It ranks vacancies against evidence from your work and projects, flags gaps and duplicates, and tracks each application through review. You decide whether to apply.

## What it does

- Imports and ranks vacancies, assesses suitability, and checks application history to avoid duplicate work.
- Uses a candidate’s CV, verified project details and other approved evidence to draft role-specific materials. Unsupported claims are not a way to fill a keyword gap.
- Keeps CV preparation and employer-form verification independent. When automatic verification cannot finish, an eligible application can still be handed back to the candidate with the prepared PDF and employer link.
- Tracks materials and outcomes separately. Opening an employer link or approving a document does not mark an application as submitted.

## System overview

```mermaid
flowchart LR
    V[Vacancy sources] --> Q[Python workflow + SQLite]
    E[Candidate evidence] --> P[AI agent: assess and prepare]
    Q --> P
    Q --> F[Employer-form verification]
    P --> R[Private review workspace]
    F --> R
    R --> H[Candidate decides how to apply]
    H --> O[Outcome recorded separately]
```

| Folder | What to look at |
|---|---|
| [backend/](backend/) | Python workflow, SQLite state, evidence and document checks, application safeguards and regression tests |
| [site/](site/) | React/Vinext review interface, owner-gated routes and candidate-operated handoff |
| [demo/](demo/) | [Synthetic example](demo/manual-handoff.json) showing prepared materials before employer verification finishes |

## Design decisions

- **Evidence before wording.** Suitability and factual claims are checked separately from ATS scoring.
- **Keep useful work available.** A blocked employer form does not discard the candidate’s CV or grant submission permission.
- **Make ownership explicit.** The backend owns application state; the interface shows it, asks for candidate decisions and records confirmed outcomes.

## Scope of this repository

This is a portfolio source snapshot of a personal project built with AI assistance, not a hosted service or an installer. The [demo](demo/manual-handoff.json) is fictional and makes no external requests. The hosted workspace, deployment identifiers, credentials, candidate material and application records are not included. Use synthetic data and isolated settings when exploring the code.
