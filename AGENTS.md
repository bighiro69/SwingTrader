# SwingTrader — repository instructions for coding agents

This file is the durable handoff for Codex and other coding agents. It applies to the SwingTrader repository unless a more specific repository instruction or the user's current request takes precedence.

## Start here

Read the following before implementing work that touches strategy, data, risk, or execution:

- [Strategy](docs/STRATEGY.md): trading rules and behavior.
- [Architecture](docs/ARCHITECTURE.md): components, data contracts, and safety boundaries.
- [Project status](docs/PROJECT_STATUS.md): last reported baseline, known gaps, and next work.
- [Decision register](docs/DECISIONS.md): approved rules versus research assumptions and unresolved choices.

These documents were consolidated from the project conversation on December 22, 2026 and updated alongside the local implementation. Project status records the latest validation and remaining provider constraints. Continue to verify present source and test results rather than assuming that a reported component is complete.

## Working style

The owner wants implementation-forward development. Act as the implementation agent, not an approval bottleneck.

1. Read the relevant documentation and inspect the actual repository and worktree. Reuse existing models, services, repositories, and tests.
2. Build the entire coherent requested capability, including interconnected components, migrations, wiring, and tests. Avoid architecture-only reports, repeated inspection rounds, isolated scaffolds, and unnecessary refactors.
3. Run focused checks as useful during implementation; concentrate the comprehensive test run at completion. Investigate specific failures rather than repeatedly re-reviewing working areas.
4. At completion, run the full pytest suite, source compilation checks, and `git diff --check`. Report real outcomes, even when tests fail. Do not rewrite or weaken prior tests solely to obtain a passing count.
5. Update the project status and relevant documentation to describe the actual implementation, remaining limitations, commands, and test results. Update the decision register only when the owner approves a decision or when recording an explicitly labeled proposal/assumption.

A feature is not complete because its interfaces or classes exist. It must contain actual decision logic, be wired into the intended workflow, handle missing/invalid inputs safely, and be tested. Where relevant, demonstrate an end-to-end fixture plus meaningful independent rejection/failure cases. If unable to finish, state exactly what is missing and why; do not disguise partial implementation as completion.

Do not pause to ask for routine implementation decisions that can be made safely within the existing specification. For genuinely unresolved trading policy, use an explicit configurable research setting or fail closed, label it prominently, and continue developing the deterministic engine. Obtain owner approval before treating new strategy parameters as operational rules.

## Non-negotiable safety and correctness

- Paper/research only. No live trading, real-money order placement, or credential provisioning without separate explicit authorization. Preserve the existing paper-mode guard. A hypothetical proposal is not a broker order.
- Do not submit paper orders or make live provider requests unless the current task specifically authorizes them. Use supplied data, mocks and temporary databases for automated tests.
- Do not expose, copy into documentation, print, transmit unnecessarily, or commit API keys, SEC contact email, Telegram secrets, or contents of real `.env` files. Use `.env.example` placeholders; validate configuration without revealing values.
- Never use future information. Use timestamps, completed bars, source provenance, explicit historical universes, and as-of queries. Preserve amendments and corrections, and distinguish verified point-in-time data from revised or unverified data.
- Required PASS/FAIL/INDETERMINATE gates fail closed. An incomplete mandatory gate, stale data, missing market regime, unknown earnings schedule, or unapproved required risk policy cannot authorize new entries. Do not fabricate classifications, earnings estimates, support levels, or fills.
- Protect existing positions even when new entries are blocked. Separate signals, proposals, order intentions, orders, and confirmed fills. No automatic stop loosening, duplicate exits, overselling, overspending, or restart bypass of risk latches.
- Do not promise profitability or safety of a planned stop. Research results and synthetic fixtures are not investment advice or evidence of an edge.
- Respect existing uncommitted work. Before making changes, inspect `git status` and any relevant diff. Never revert, delete, stage, commit, or push unrelated changes. Do not commit/push unless asked; leave user review of the diff possible.

## Completion report format

- What changed, including integration paths and concrete user-facing capability.
- Files created/modified by this task.
- Test coverage by component, full suite count and failures, compilation and diff checks.
- One deterministic worked example when relevant; rejected cases and data quality behavior.
- What is complete, partial, or missing; live-provider verification (if any); provisional thresholds; known limitations.
- Exact local commands needed to run the new feature and the recommended next coherent task.

## Current task direction

Maintain the integrated historical backtester, observation-only trader intelligence and manual session-aware daily research described in the architecture and status documents. New trader observations have zero scoring contribution and add no qualification gate. Trader-overlap rank/filter variants remain experiments and must not become defaults without owner approval and supporting research. The daily command is manual, post-XNYS-close research only. Keep provider work read-only and preserve historical availability provenance; no broker execution, unattended scheduling or large data downloads.

Trader intelligence is an approved observation-only capability. Do not interpret watchlists as executed trades, infer missing trade details, or treat selectively disclosed trades as representative performance.
