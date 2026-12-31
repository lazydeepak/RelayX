# Relay Beacon overview watchlist

TerminalBot's dashboard UI shell is **inspired by** the Relay Beacon console in
the Bot project (`/Users/lazydeepak/dev/Bot/apps/web`). Relay Beacon's overview
is actively evolving; before changing TerminalBot UI, compare against the
latest Bot revision and record the outcome here. Never copy Relay Beacon
backend/React code wholesale — TerminalBot is a vanilla no-build dashboard
(HTML markup in `index.html`, ordered shared-state/navigation/transport/
configuration/cockpit/app scripts loaded by `dashboard.js`, styles in
`dashboard.css`) and does not use Relay Beacon's authority service. Adopt
design patterns only.

## Last reviewed

- Bot HEAD: `435baa1e` (2026-12-31) — checkpoint-relevant alignment review
  for job `RELAYX-WATCH-CHECKPOINT-CHIPS` over `a8abbaab..435baa1e`
  (257 watch-path commits). Findings: Bot removed the
  LinkGuard/Worker/Supervisor hero chips on 2026-12-14 (before the previous
  baseline) and keeps those states in the endpoint strip, ribbon queue
  badge, pair-card pills, LinkGuard settings and Pair Detail evidence;
  Electron/native Overview was later restructured 1:1 to the RelayX cockpit
  (`31e47c33`). Adopt Bot honesty patterns (configured vs observed,
  stale/unverified distinct from current, observation failure != execution
  failure, exception composition on current snapshots only); adapt the
  concepts to RelayX fields/names (Worker observation, loop detector,
  Master/Recovery); skip literal LINKGUARD/SUPERVISOR labels, Bot
  supervisor-delivery states and LinkGuard connectivity vocabulary — RelayX
  loop detection is message-loop warn/pause (default OFF), not Bot
  connectivity auto-pause, and RelayX Master recovery escalation is not Bot
  Supervisor queued guidance. Previous reviewed baseline: `a8abbaab`
  (2026-12-15, small-screen bottom-bar navigation re-check; baseline before
  that `0d53a917`, 2026-12-14).
- Bot working tree `apps/web/src` was clean at this review (Bot ahead of
  origin; unrelated dirty files outside `apps/web/src`).
- TerminalBot baseline: sidebar shell `2889d6e`, live-turn strip `79f28f2`.
  Since then, TerminalBot moved to a two-rail shell (`fccb075`), scoped pair
  drawer (`9170d65`), compact running/active cards (`d748765`), and the
  UI-04A/UI-04B binding drawer and Projects/Endpoints polish (`09caf8d`);
  RelayX HEAD `948521d` at the start of the 2026-12-31 checkpoint pass.
  The alignment bullet above supersedes the stale review state recorded
  here; re-run the Bot review command above on the next alignment pass.

## Review command

```sh
cd /Users/lazydeepak/dev/Bot
git log --oneline <last-reviewed-hash>..HEAD -- \
  apps/web/src/components/dashboard apps/web/src/App.tsx \
  apps/web/src/index.css docs/client-ui-ux-schema.md \
  tests/overview-ui.test.ts tests/coordination-pairs-strip.test.ts
git diff --stat -- apps/web/src
```

## Watch paths in Bot

- `apps/web/src/App.tsx` — titlebar, navigation pane, overview/coordination layout
- `apps/web/src/components/dashboard/CoordinationPairsStrip.tsx` — grouped pair navigation
- `apps/web/src/components/dashboard/OverviewActivity.tsx` — recent activity card
- `apps/web/src/components/dashboard/OverviewInterventionRibbon.tsx` — quick interventions
- `apps/web/src/components/dashboard/overview-presentation.ts` — verified-running predicate, participant summaries, observation freshness
- `apps/web/src/components/dashboard/RelayFlow.tsx` — orbital/flow stage
- `apps/web/src/index.css` — `console-*`, `ovx-*` styles, breakpoints
- `docs/client-ui-ux-schema.md` — canonical UI/UX schema (read first on each review)

## Feature mapping

| Relay Beacon feature | TerminalBot status | Next action on review |
|---|---|---|
| Fixed pair slots (development/misc/reviewer) | Adopted (`0b7471b`) | Keep in sync; slot semantics changes land in Bot first |
| Slim titlebar: status, attention bell, activity, stop-all | Adopted (`2889d6e`); attention is a view switch, not a drawer | Consider attention drawer if attention items grow |
| Collapsible navigation pane | Adopted adapted: 224px sidebar, 68px rail with hover/focus overlay expansion; Bot's separate 280px in-page pairs column is adapted as the grouped pane inside the sidebar | Re-check Bot pane width/hover behaviour each review |
| Project-grouped nav pane with search + group collapse | Partial: flat sidebar project list, search lives in main controls | Candidate adapt when project count grows |
| Configuration page grouping (Runtime / Agents and bindings / Browser and display / Projects and data) — RelayX Owner request 2026-12-27 (job `RELAYX-CONFIG-REDESIGN`) | Adopted as RelayX addition: four tabs (one panel shown at a time), per-section status lines, Engine timing persisted as `runtime_tuning` and applied when an engine is next built, Go to shortcuts, phone short tab labels and wrapped action row, Prompt templates tab (job RELAYX-PROMPT-TEMPLATES); ChatGPT browser submission controls live inside the dynamic ChatGPT integration card; Recovery Agent session uses a dropdown sourced from the read-only Worker session list filtered to the RelayX repository directory and defaults to its configured session, retaining it as an option if absent from recent results; configuration panel reduces to 10px/8px/16px padding at <=740px, with the nested AI Models panel using 6px/4px at <=600px; configuration inputs and selects match the button language with 36px sizing, 15px horizontal inset, panel-strong fill, hairline-strong border, and control-radius corners; the optional per-slot binding section exposes Slot, Worker session, and Worker model selectors with pinned pair saves; the disallowed project-rename section was removed from Configuration; `/api/settings` fails closed on unknown fields and validates history retention and timing ranges | Owner decision on retention (enforce or recorded-only); restart to load backend |
| OpenCode model sync with nested model IDs — RelayX Owner request 2026-12-27 (job `RELAYX-NESTED-MODEL-IDS`) | Accepts provider/model paths with nested slashes across sync, per-slot selection, model tests and direct model changes; malformed empty path segments and whitespace remain rejected | Keep validation aligned with OpenCode Model.Ref parsing |
| Unified model catalog and explicit enablement — RelayX Owner requests 2026-12-27 (jobs `RELAYX-MODEL-RANKING-SEARCH`, `RELAYX-MODEL-RANKING-SYNC-PERSIST`, `RELAYX-MODEL-EXPLICIT-ENABLEMENT`, `RELAYX-MODEL-FREE-ONLY`, `RELAYX-MODEL-RANK-RANGE-DISABLE`, `RELAYX-AI-MODEL-RESPONSIVE`) and model-test lifecycle request 2026-12-28 | Sync merges the full raw OpenCode catalog into the same naturally flowing list as ranked models; enabled entries stay first in rank order, disabled catalog entries follow, and filtering applies in place; Enable free models adds only free IDs; inclusive rank ranges can be bulk disabled; model rows stay single-line where possible with a compact ⋯ trigger, and clicking it reveals the variant/actions menu for that row while other rows close; at <=600px, expanded ranked rows keep the ⋯ trigger beside the variant field in a constrained second row and place action buttons in a full-width row below; the AI Models panel uses 6px/4px padding at <=600px, the disable-rank-range textbox aligns with its button, and row boxes flatten to separators; prompt-template rows use a compact ⋯ trigger at <=600px to reveal Copy/Edit/Delete actions on click; the selected model-test session persists until changed, probes are serialized and interrupt that session before use, a 120-second deadline triggers an interrupt, and automatic fallback candidates must pass the same probe before the Worker model is changed | Keep the unified list usable with long catalogs and keyboard focus |
| Global search in title bar (projects, slots, views) — not on the Beacon watchlist; RelayX Owner request 2026-12-27 (job `RELAYX-WATCH-TOPBAR-SEARCH`) | Adopted as RelayX addition: title-bar field, `/` focuses it, arrows/Enter/Escape; pure helper `topbarSearchItems` covered by node tests; phone keeps the one-row titlebar | Verify on a real phone; decide if the grouped-pane search still needs its own field |
| Coordination cockpit promoted to Overview; fleet board in Projects | Adopted adapted: selected-pair cockpit panel (identity, flow, endpoint strip, quick actions, recent activity) above the fleet cards; fleet cards show slot chip + "n/3 pairs" capacity; mobile flow reclaims the card's 16px side inset and scales its artwork 1.15x within a horizontal clip to enlarge it without page overflow, while the wide-screen cap is 900px | Watch cockpit header density |
| Per-slot timers/exchange counters on fleet rows (Bot `64817d03`) | Adopted adapted: current-pair uptime in sidebar status, per-slot exchanges from the planner cycle ledger in sidebar/pair subtitles | Keep Bot fleet-row summary composition aligned |
| Checkpoint chips (LINKGUARD / WORKER / SUPERVISOR) | Adopted adapted (job `RELAYX-WATCH-CHECKPOINT-CHIPS`, 2026-12-31): Bot removed the hero chips 2026-12-14 and keeps the states in endpoint strip/ribbon/pair pills/evidence sections, and Bot Overview now follows the RelayX cockpit 1:1 — so RelayX keeps no header chips and instead maps the concepts onto its own fields as three read-only rows in the active-only live-state detail panel: Worker (busy/idle/unknown, question pending, read degraded, latest completed ID), Loop detector (Off/Not reported, streak, last action/reason, paused-at — message-loop semantics, default OFF, not Bot connectivity LinkGuard) and Master (Recovery) (current open recovery count separate from latest historical issue/resolution — not Bot Supervisor queued-guidance delivery) | Re-check on the next alignment pass; keep header density unchanged |
| Intervention ribbon (gated quick actions, queued guidance) | Not adopted (deferred) | Revisit after relay stability; needs backend intervention APIs |
| Recent activity card (last 4, direction/outcome labels) | Adopted adapted: cockpit recent-activity rows (last 4) + Activity subtab full list | Keep outcome wording aligned with Bot labels |
| Mobile selector (grouped dropdown + active-pair tabs, <=760px) | Adopted adapted: grouped select + active tabs with tone dots | Verify on a real phone-width viewport |
| Mobile navigation (<=760px bottom bar + popover menu) | Adopted adapted: fixed 52px+safe-area bottom Menu/Close bar (chevron rotates; slimmed from 60px after real-phone feedback); the workspace sidebar becomes the bottom sheet anchored above the bar, page nav in 3-column 52px targets (2-column <=400px); nav content sizes to its items instead of stretching into unused blank space. The separate project drawer is hidden at <=1020px and pair search/groups do **not** appear in the phone sheet (dead panel-pair CSS removed by corrective job `RELAYX-WATCH-MOBILE-NAV-CORRECTIVE-01`, implemented 2027-01-01 pending Planner technical review); below 1021px project/slot switching uses the main Project/Slot selector only on Overview and Projects (hidden on Attention, Configuration and Relay Monitoring; from those pages users must navigate to Overview or Projects first). Responsive-navigation audit 2026-12-31 confirmed clipped phone labels, touch-tablet icon-only rail, and a resize scrim-lock; corrective fixes implemented 2027-01-01 pending Planner technical review (no Owner acceptance yet) | Verify tap targets/open-close/labels on a real phone (separate pending Owner check); Planner technical review of `RELAYX-WATCH-MOBILE-NAV-CORRECTIVE-01` pending |
| Verified-running predicate + snapshot freshness states | Partial: engine status + snapshot-age footer | Distinguish unverified/stale pair states in cards |
| Slot-chip tooltips for truncated labels | Adopted (heading tooltip, pair subtitles) | Keep when adding truncated labels |

## Process

1. Before TerminalBot UI work, run the review command above.
2. For each new Bot change, record: adopt / adapt / skip + why.
3. Update the mapping table and the "Last reviewed" hash in this file.
4. Verify in the browser without contacting Planner/Worker or mutating live settings unless the operator explicitly asks.
