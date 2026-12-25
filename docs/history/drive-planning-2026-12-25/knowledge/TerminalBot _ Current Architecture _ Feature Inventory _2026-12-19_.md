<!-- Converted from Drive docx text extraction 2026-12-25 (source: TerminalBot _ Current Architecture _ Feature Inventory _2026-12-19_.docx); formatting/media not preserved. Frozen evidence. -->

# TerminalBot — Current Architecture & Feature Inventory (2026-12-19)

## System Baseline & Provenance

As of: 2026-12-19 JST

Authoritative source baseline: TerminalBot repo HEAD 832d579 (local README.md, AGENTS.md, terminalbot_dashboard.py, terminalbot_runner.py, pyproject.toml, package.json).

Supersedes Drive snapshots: knowledge/PROJECT_OVERVIEW.md (2026-12-12), knowledge/FEATURE_INVENTORY.md (2026-12-12), and knowledge/ARCHITECTURE.md (2026-12-13).

Companion planning ledger: TerminalBot — 2026-12-19 Documentation Reconciliation (HEAD 832d579)

# 1. Runtime & Architecture Summary

Loopback-Only Relay: Standalone loopback-only ChatGPT Planner ↔ OpenCode Worker relay bound to 127.0.0.1:5555 by default via npm run dev or python3 terminalbot.py. Remote tailnet access is proxied exclusively through Tailscale Serve (verify via tailscale serve status). The relay service must never bind directly to a Tailscale IP address or expose traffic via tailscale funnel.

Multi-Project & Multi-Slot Concurrency: Every registered project manages three static operational slots: development, misc, and reviewer. Concurrently executing engines are partitioned and keyed by pair_id inside App.engines. Process concurrency is guaranteed via dedicated filesystem locks: each slot maintains its own file lock at ~/.local/state/terminalbot/standalone/automation-<pair_id>.lock.

Browser Coordination: A shared, serial FIFO browser transport (_BrowserTransport) serializes and coordinates all Playwright Planner tab operations, executed via send_chatgpt.js and chatgpt_composer.mjs.

State & Evidence Persistence: Primary configuration is stored in settings.json (schema 6), encompassing project definitions, slots, archived bindings, auto-resume preferences, and learnt project metadata. Transactional and cycle audit traces are persisted in pair-<sha256(planner_url + NUL + worker_session)>.json and planner-cycles-<sha256>.json. Evidence files must never be manually deleted or modified.

Adapter Regeneration: The runtime adapters/ directory is dynamically cleared and regenerated on every dashboard launch from repository JS sources and the pinned release bundle located at controller/releases/47bb3b7.

# 2. API & Lifecycle Contracts

Endpoint / Concept

Contract Specification

GET /api/status

Returns a legacy engines dictionary mapping the active pair, supplemented by a comprehensive per-slot pair_engines payload containing planner_observation, worker_observation, counters, pending, unresolved, recovery_open, and planner_wait_seconds_remaining.

Pair-Scoped POST Endpoints (/api/start, /api/stop, /api/pause, /api/resume, /api/refresh_planner, /api/open_planner, /api/emergency_stop, /api/approve_stop, /api/recovery_dismiss, /api/projects/pair/activate, stored /api/verify)

Explicitly requires a targeted project_id. Slot-level mutations additionally require pair_id. Requests without explicitly pinned identifiers are rejected; no ambient or selected-project fallback is permitted.

POST /api/projects/save

Identifies the project record using id (disallowing project_id). Rejects calls unless the targeted project was explicitly selected immediately preceding the save operation.

POST /api/projects/pair/activate

Acts as a non-exclusive "Make current" UI pointer. Mutates visual focus only; never terminates, interrupts, or rebuilds active execution engines.

POST /api/stop_all

Administrative halt reserved strictly for complete dashboard teardown and restarts. Prohibited as a remediation mechanism for single-pair incidents.

Paused State

Explicitly reported within status payloads as status: stopped, phase: paused, with counters.paused: true.

Start vs. Resume Lifecycle

Start instantiates an entirely new operational session: cycle count resets to 0, aggregate totals are preserved per Planner URL, and ambiguous historical records are moved to superseded_uncertain or superseded_awaiting_worker. Resume continues an active, paused turn in-place and cannot be invoked following a terminal Stop.

# 3. Key Timeouts & Guards

Planner Wait Timeout: planner_wait_timeout = 300.0 seconds (shortened from 600.0s on 2026-12-15).

Planner Ready & Receipt Intervals: planner_ready_timeout = 600.0 seconds; receipt_timeout = 600.0 seconds; receipt_poll_interval = 120.0 seconds.

Worker Execution Limits: deliver_worker subprocess operations are strictly bounded at 600 seconds (8081b76, terminalbot_runner.py:1192); global worker_wait_timeout = 3600.0 seconds.

Attribution & Delivery Guards: Strict operation attribution guard (9b554b9, BE-03) prevents cross-talk between slots, while a busy-session delivery guard (cd5f63c, BE-01) blocks overlapping worker command dispatches.

ChatGPT Error Classifications: Conversations hitting max_length limits are segregated from standard latency and immediately raise an explicit manual rotation error instead of remaining in a busy wait state. Conversations experiencing load_limited back off gracefully without triggering recursive refresh loops.

# 4. Frontend & Verification Chain

Interface Architecture: Single-file vanilla frontend implementation (index.html and dashboard.css) completely devoid of intermediate build steps. Constructed around a two-rail shell, an Overview cockpit with a fleet management board, and an isolated, scoped pair/binding configuration drawer (fccb075, 9170d65, 09caf8d).

Validation & Check Chain: All continuous integration and local pre-commit checks require clean passes across:

ruff check . (enforcing F, I, and S rule suites specified in pyproject.toml)

npm run lint:js

npm run typecheck

python3 -m pytest -q (including full Node-driven suites test_frontend_concurrency.py and test_multi_slot.py)
