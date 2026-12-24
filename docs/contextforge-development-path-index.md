# ContextForge Development Path Index

Date: 2026-06-18

This index is the current roadmap-facing path map for `cf-controlplane`.
It complements the historical migration roadmap by naming the active
development lanes that should guide SuperLoop subgoals after the source and
runtime migration queue has largely closed.

The project direction remains: use stock IBM ContextForge as the assistant
control plane, keep ContextForge-owned service identity canonical, treat client
configs as discovery or consumption surfaces, keep project initialization state
in `.project/context_forge_state.json`, and prove behavior through current
evidence rather than inherited claims.

## Agent Coordination Index

GitHub Project #6, `cf-controlplane-project`, is the lightweight agent
coordination index for current work selection and near-roadmap anticipation.
Its single required view is `Agent Issue View`; the board is not a duplicate
issue body, PR body, formal goal, or evidence ledger.

Agents should read `Agent Issue View` during SuperLoop re-entry before choosing
or confirming the next subgoal, including roadmap draft items alongside live
issue/PR items. They should reconcile `Agent state` values against current
GitHub issue/PR evidence where applicable. Agents should update `Agent state`
only when a durable coordination transition occurs, such as a PR becoming ready
for review, merging, blocking on approval, an issue becoming deferred, or a
roadmap lane becoming ready to promote into a bounded issue.

Roadmap draft items are allowed when a durable future path is visible but not
yet ready to become an implementation issue. Keep them at lane or
bounded-initiative resolution, with `Roadmap: ...` titles and bodies that name
the outcome, current evidence source, promotion trigger, and non-goals. Promote
them to issues or PRs when the work becomes selected, scoped, and evidence
planned. When configured GitHub Project workflows auto-add issue or PR items,
agents should let that automation create native project items and mark merged
PRs done rather than duplicating those transitions manually.

The repo-local skill
`.codex/skills/github-project-agent-coordination/SKILL.md` owns the detailed
practice for this board. Preserve the board-use directive in successor formal
goals so the practice survives goal refreshes and compaction.

## Surface Boundaries

### Project-selected stdio tool router

[`scripts/contextforge_project_router.py`](../scripts/contextforge_project_router.py)
is a tools-only MCP SDK stdio client adapter for existing ContextForge virtual
servers. It does not register services, create tokens, or replace the gateway.
Install the tested SDK into the checkout's environment with
`uv pip install --python .venv/bin/python 'mcp==1.28.0'`.

Launch from a native MCP command/args entry:

```sh
/path/to/checkout/.venv/bin/python /path/to/checkout/scripts/contextforge_project_router.py --cwd /actual/project
```

Omit `--cwd` only when the harness launches stdio processes in the actual session
directory. `--describe` prints the effective CWD, manifest root, selected servers
and read-only utility restrictions without opening a network connection.

Selection precedence (high to low):

1. Trusted launch environment `CONTEXTFORGE_ROLE_SERVER=<canonical-server>` is
   exclusive. It never reads baseline/project files or applies session service
   overrides. Optional trusted `CONTEXTFORGE_ALLOW_WITH_ROLE=utility_server,...`
   adds only tools explicitly annotated `readOnlyHint: true` from those utilities;
   absent/false annotations exclude tools from both listing and calling. Project
   `allow_with_role` fields have no authority. Canonical Noetic role names are
   `noetic_phronesis_peer`, `noetic_plan_worker`, `noetic_impl_coder`,
   `noetic_impl_qa`, `noetic_ep_auditor`, and `noetic_ep_audit_reviewer`, as named
   by Noetic's deployment manifest; `noetic_state_worker_server` is its legacy
   worker surface.
2. `CONTEXTFORGE_PROJECT_SERVICES=a_server,b_server` replaces the selection;
   `+a_server,-b_server` applies ordered deltas to the manifest-derived result.
   An empty value selects no services; mixing replacement and delta entries
   fails. Replacement overrides do not read lower-priority files.
3. The primary checkout's `.contextforge.local.json` applies over its tracked
   `.contextforge.json`. Each file accepts `{"services":["a_server"]}` for
   replacement and/or top-level `{"add":["b_server"],"remove":["c_server"]}`
   deltas. Deltas add first, then remove; nested `services: {add, remove}` is also
   accepted. Linked worktrees, including detached ones and nested session
   directories, use the primary checkout's manifests. Outside Git, the nearest
   ancestor containing a manifest supplies project selection.
   For linked worktrees whose primary checkout uses `git init --separate-git-dir`
   rather than the standard `.git` directory, Git does not retain a reliable
   primary-checkout backpointer; selection falls back to the current worktree.
   Supply the primary checkout with `--cwd` when its manifests are required.
4. `~/.config/contextforge/baseline.json` uses the same manifest shape. If absent,
   defaults are `context7_local_server`, `mentality_server`,
   `noetic_state_server`, and `web_search_server`. `--baseline <path>` supports
   isolated testing and an explicitly managed alternative baseline.

Transport uses `CONTEXTFORGE_BASE_URL` (default `http://127.0.0.1:4444`),
`CONTEXTFORGE_BEARER_TOKEN`, optional `CONTEXTFORGE_CA_FILE`, and optionally
`--token-file <existing-file>` (raw bearer or JSON `access_token`; environment
bearer takes precedence). No admin credentials, login, token cache writes or
token mint/revoke calls are used. Token-free gateway access also works where
the gateway permits it. `CONTEXTFORGE_SERVER_IDS` accepts a trusted JSON
name-to-ID object, bypassing `/servers` lookup for supplied names when a scoped
token cannot list the registry. Otherwise lookup follows the registry's cursor
pagination and matches canonical names exactly. URLs are
`<base>/servers/<id>/mcp/` using SDK streamable HTTP sessions.

Initialization opens no upstream connection. The first list or call snapshots
selected tool catalogs concurrently, following upstream pagination. Ordinary
ad-hoc baseline/manifest sessions isolate degradable single-service discovery
failures (HTTP errors, MCP protocol errors, connection/timeout errors, and
missing/ambiguous virtual servers, including `BaseExceptionGroup`-wrapped
transport errors) with a short per-service discovery timeout
(`CONTEXTFORGE_DISCOVERY_TIMEOUT`, default `10.0` s) so healthy services still
load; total outages, `CONTEXTFORGE_ROLE_SERVER`, explicit non-delta
`CONTEXTFORGE_PROJECT_SERVICES` replacements, `CONTEXTFORGE_STRICT_DISCOVERY=1`,
cancellation, duplicate tool names, and repeated pagination cursors remain
strictly fail-closed and clear discovered server IDs on failed cold loads.
Degraded services are retried automatically outside healthy-call locking after
`CONTEXTFORGE_RETRY_INTERVAL` (default `5.0` s) on subsequent `tools/list` or
route-miss `tools/call` requests, evicting non-pinned discovered server IDs
while preserving `CONTEXTFORGE_SERVER_IDS` pins. Because this router does not
advertise `notifications/tools/list_changed`, clients discover recovered tools
on their next `tools/list` or route-miss `tools/call`; recovered tool-name
collisions deterministically recompute `<server>__<tool>` aliases and update
the catalog revision (invalidating stale pagination cursors with `-32602`).

Linked worktrees (detected by comparing `--git-dir` and `--git-common-dir`,
covering both standard and `--separate-git-dir` linked worktrees) inherit shared
services from the primary checkout's manifests but block inherited
`project_scoped` servers (`serena_*`, `serena-`, `codegraph_*`, `codegraph-`)
unless explicitly opted in via the worktree's own `.contextforge.local.json` or
`CONTEXTFORGE_PROJECT_SERVICES`. `--describe` reports filtered names under
`blocked_project_scoped`. Each upstream operation owns and closes its HTTP/MCP
session; calls are not replayed automatically. Unique tool names are retained.
Collisions receive `<server>__<tool>` aliases, with deterministic hash suffixes
when needed to avoid existing names or exceed 64 characters. Arguments, request
metadata, tool schemas/extensions, result content/structured content, and MCP
errors are forwarded; the upstream SDK assigns its own JSON-RPC IDs. Only
cataloged selected names can be called, including before a client has listed
tools. Downstream pagination defaults to 100 tools (`--page-size`).
Prompts/resources and upstream server-initiated sampling/elicitation are outside
this first-pass contract. Native checkout-bound Serena/CodeGraph remain
independent and opt-in.

Validation: `.venv/bin/python -m unittest discover -s tests -p
test_contextforge_project_router.py -v` covers selection, linked/detached Git
worktrees, role restrictions, collision aliases, pagination, forwarding and a
real SDK stdio-to-HTTP exchange with exact error/metadata preservation and
transport closure. These checks establish protocol behavior; native client
wiring, deployment and independent acceptance belong to the integrating owner.

Read-only live verification on 2026-11-26 used an injected bearer through the
router subprocess against `http://127.0.0.1:4444`: the baseline exposed 55 tools
over eight seven-tool pages; Context7 `resolve-library-id` returned a successful
result. The `noetic_impl_qa` role exposed exactly its three manifest-listed tools
despite a project/session request for the full Noetic server, and rejected a
guessed `noetic-state-noetic-impl-wu-claim` with `-32602`. No native configs,
registry records, persistent tokens or deployments were changed by these probes.

All path work must name the exercised surface:

- `legacy/live ContextForge read-only`: the active operator substrate. Use for
  non-mutating health, readiness, config, process, socket, log, diagnostic, and
  comparison evidence only.
- `ContextForge dev Docker`: the isolated mutable gateway/app surface for
  development registration, endpoint, bridge, resettable integration, and
  generated evidence work.
- `Pi client Docker`: the Pi client foil against the development Docker
  surface. Pi is a TypeScript extension/shim client, not a native MCP config
  client.
- `OpenCode client Docker`: the OpenCode client foil against the development
  Docker surface.

Do not use legacy/live readback as proof that dev Docker or client Docker
flows currently work. Do not use Docker evidence as approval to mutate
legacy/live runtime, host Pi, global client config, hook trust/state, secrets,
or project-init apply/recovery state.

## Current GitHub Topology

Open issues after this refresh:

- #52: guided MCP service-onboarding helper.
- #3: host Pi global ContextForge shim prompt/resource parity and live
  Pi-visible readback.
- #2: deferred Serena runtime blockers for the later migration/cutoff phase.
- #130-#161: review-agent ideal-form intake issues created on 2026-06-18.
  They are roadmap and acceptance-shaping material, not an automatic
  implementation queue.
  - Project #6 `Agent state: Ready`: #140, #144, #152, #153, #158, #160,
    #161.
  - Project #6 `Agent state: Deferred`: #146, #147, #148.
  - Project #6 `Agent state: Candidate`: #130-#139, #141-#143, #145,
    #149-#157, #159.
  - #160 comment `4740100419` records the read-only intake, scout
    classification, controller judgment, non-actions, and Project #6 readback.

Recent PR topology:

- #87 merged the #52 source/docs/tests fixture increment for bridged stdio,
  credential-scoped, and client/session-local onboarding examples.
- #88 merged the source/docs/tests path-index refresh, including Project #6
  coordination practice and workflow knowledge persistence.
- #90 merged the client-visible activation matrix source/docs/tests slice and
  closed #89.
- #92 merged the #91 path-index topology refresh after #88/#90 landed and
  closed #91.
- #93 merged the #52 source-only resume envelope for deterministic
  `dialogue_session` metadata without file persistence.
- #94 merged the #52 opt-in local ignored session store under
  `run/service-onboarding-sessions/`.
- #98 merged the #97 safe client-visible validation probe catalog.
- #100 merged the #99 Context7 safe-probe policy contract.
- #102 merged the #101 Context7 safe-probe validation result builder.
- #104 merged the #103 helper guidance and expected-shape diagnostics for
  safe-probe result fields.
- #106 merged the #105 Mentality safe-probe policy contract.
- #110 merged the #109 ssh-tmux safe-probe policy contract.
- #114 merged the #113 OpenZeppelin Solidity Contracts safe-probe policy
  contract.
- #116 merged the #115 path-index refresh after the OpenZeppelin safe-probe
  contract landed.
- #117 merged the #52 service-onboarding session-status readback surface for
  compact no-mutation local session summaries.
- #119 merged the #118 path-index refresh after the service-onboarding
  session-status readback landed.
- #121 merged the #120 first real OpenZeppelin service-onboarding fixture,
  `openzeppelin_remote_native_hosted_source_only`.
- #123 merged the #122 path-index refresh after the OpenZeppelin
  service-onboarding fixture landed.
- #125 merged the #124 service-onboarding session-list readback surface for
  compact no-mutation local session inventory.
- #129 merged the #128 service-onboarding session-template readback surface for
  deterministic no-mutation resume patch scaffolding.
- #163 merged the #162 path-index refresh after #129 landed.

Recently closed path-setting issues include #128, #124, #122, #120, #118,
#115, #113, #111, #109, #107, #105, #103, #101, #99, #97, #95, #91, #89,
#79, #83, #85, #62, #58, #50, #41, #37, #31, #25, #66, and #162. They are
evidence and history, not substitutes for current path ownership.

## Named Development Paths

### Runtime/Service Ops

Outcome: keep the stock ContextForge gateway, canonical service registry,
systemd units, prompt/resource guidance, bridge/transceiver behavior, and
`/mcp` plus `/sse` endpoint proof coherent and repeatable.

Current state:

- #79 closed the canonical live user-systemd migration and API registry
  reconstruction path.
- #83 closed all-services tool-guidance coverage after canonical registry
  reconstruction.
- README and AGENTS.md remain the primary source for stock gateway, native
  registration, service homes, bridge-only-when-needed, and endpoint
  verification rules.

Near-term gap:

- No open issue currently owns continuing operator-grade runtime readiness
  checks after future service additions. Create a focused issue when a new
  service or registry change needs runtime evidence beyond source planning.
- #140 is now the ready validation issue for ContextForge registry mutation
  discipline. #141 remains a candidate feature issue for native transport
  preservation when a concrete service slice needs it.

### Project-State And Helper Control Plane

Outcome: make project activation explicit, reversible where practical,
idempotent, and mediated through helper/state contracts rather than silent
global config or runtime mutation.

Current state:

- #37 and #31 are closed for project-local operating-context activation and
  runtime/helper readback.
- #85 closed residual comparison-state cleanup for the retired archive state.
- `.project/context_forge_state.json` remains the project-init state authority
  by design decision, but this path does not authorize rewriting it during
  ordinary source-only work.

Near-term gap:

- The helper surface is still script-oriented. Operator productization should
  eventually make helper flows easier to inspect, resume, and retry without
  hiding consent or approval boundaries.
- #131 and #135-#139 are candidate ideal-form issues for project state,
  plan-first initialization, consent receipts, approved apply journals,
  recovery workflows, and service-management handoffs. They should shape
  future source/docs/tests slices before any mutating project-init apply work.

### Client Adapter And Visible UX

Outcome: define what activation/readiness looks like to real clients instead
of treating all clients as Codex hook clones.

Current state:

- #3 remains open for host Pi global shim install/reload/readback.
- #62 closed the container baseline helper/shim visibility path for Pi and
  OpenCode client Docker.
- #89/#90 now package the client-visible activation matrix as a focused
  source/docs/tests slice, including the distinction between #62 client Docker
  proof and still-separate host Pi, host OpenCode, and Codex hook claims.
- Pi-visible behavior is shim/tool/guidance availability, not a Codex-style
  project hook banner.
- OpenCode-visible behavior is user-home plugin/helper bootstrap plus
  project-local selected service bindings.
- Codex-visible behavior is project-local hook/helper/readback behavior.

Near-term gap:

- After #90, keep client-visible validation claims tied to the matrix:
  do not generalize #62 Pi/OpenCode client Docker proof to host Pi global
  install/reload, host OpenCode global config, or Codex hook activation.
- #143, #144, #145, #158, and #161 now provide issue-level acceptance
  language for client conformance, target-client-visible verification,
  verification traces, surface-labeled evidence, and readiness claim
  guardrails. #144, #158, and #161 are ready source/docs/tests guardrail
  candidates; #3 remains the separate host Pi operational front.
- `docs/readiness-claim-guardrails.md` defines the readiness vocabulary that
  prevents source, backend, ContextForge, and target-client claims from being
  collapsed into one generic validation state.

### Dev Docker Integration Lab

Outcome: keep mutable integration experiments inside the isolated
ContextForge dev Docker surface and Pi/OpenCode client Docker foils.

Current state:

- #41 closed the initial dev Docker MCP backend/transceiver layer.
- #58 closed the evidence freshness protocol for ContextForge dev Docker and
  Pi/OpenCode client Docker.
- #62 closed baseline helper/shim visibility for client containers.

Near-term gap:

- The lab should add services through explicit onboarding records and bounded
  runtime approvals, not by broad container expansion. #52, including the
  merged #87/#93/#94/#117/#125/#129 helper increments, is the current
  source-side feeder for that work.
- #153 is ready as the inventory-as-discovery validation issue. It reinforces
  that Docker, client config, and package inventory may propose candidates or
  handoffs but must not become canonical service authority.

### MCP Service Onboarding Lifecycle

Outcome: guide new service ideas through source discovery, feasibility,
classification, strategy, footprint, approval boundaries, and issue/PR
topology before runtime work starts.

Current state:

- #52 is open and owns the guided MCP service-onboarding helper.
- #69 merged the first deterministic no-mutation onboarding-record helper.
- #87 merged a source/docs/tests increment adding bridged stdio,
  credential-scoped, and client/session-local examples.
- #93 merged a source-only resume envelope with deterministic
  `dialogue_session` metadata, previous-record resumption, and no file
  persistence.
- #94 merged opt-in project-local ignored session persistence under
  `run/service-onboarding-sessions/`, including `--save-session`,
  `--resume-session`, path-safety checks, and no runtime/service mutation.
- #117 merged compact read-only status summaries for saved local ignored
  sessions through `--session-status <session-id>`, including current state,
  turn index, known/open classifications, paradigms, approval requirements,
  answered/next questions, residual risks, and next issue/PR steps.
- #121 merged the first real tracked service-onboarding fixture,
  `openzeppelin_remote_native_hosted_source_only`, for OpenZeppelin Solidity
  Contracts. It is source/docs/tests-only and preserves that live client
  validation, generated Solidity audit/deployability, Docker behavior,
  ContextForge registry state, and long-running helper behavior are unproven.
- #125 merged compact read-only inventory for saved local ignored sessions
  through `--list-sessions`, including deterministic
  `service_onboarding_session_list` output, absent-store empty-list behavior,
  saved-record-name ordering, and rejection of descriptor, resume, status, or
  write options.
- #129 merged read-only resume templates for saved local ignored sessions
  through `--session-template <session-id>`, including deterministic
  `service_onboarding_resume_template` output with compact session context,
  next questions, descriptor patch scaffolding for missing evidence and
  classification fields, footprint scaffolding, and rerun guidance for
  `--resume-session`.

Near-term gap:

- The current helper is still deterministic CLI tooling rather than a
  long-running helper process. A later #52 slice should either add richer local
  dialogue/session management on top of the ignored store and readback
  surfaces, or add another selected service record with similarly explicit
  no-overclaim boundaries.
- #152 is now the ready ideal-form issue for the service onboarding workflow.
  Treat it as an acceptance boundary and roadmap reference for #52, not as a
  replacement owner. #130, #132, #133, #134, #139, #141, and #153 are
  supporting service identity, classification, contract, shared capability,
  handoff, transport, and discovery-only issues.

### Serena/Project-Scoped Service Lifecycle

Outcome: treat Serena as the reference project-scoped service lifecycle,
including backend locality, project root, tool policy, LSP evidence, client
visibility, and eventual retired-surface migration.

Current state:

- #50 closed canonical `cf-controlplane` Serena registration/readback.
- #33 closed static-port guardrails.
- #2 remains open for deferred Serena runtime blockers in a later
  migration/cutoff phase.

Near-term gap:

- Do not treat #2 as ordinary cleanup pressure. The remaining blockers belong
  to a later phase after the new stack is stable and the operator no longer
  depends on the legacy/live substrate for continuity.
- #149 and #150 are candidate issues for reusable project-scoped service
  patterns and a read-only project-inspector proof service. They can inform a
  later non-Serena proof path but do not pull #2 forward.

### Safe Client-Visible Validation Probes

Outcome: replace skipped or presumed validation with safe target-client-visible
probes where services can support them.

Current state:

- `OPEN_QUESTIONS.md` keeps this as an open question for services that still
  lack safe default probe payloads.
- Project-init validation rules require target-client-visible ContextForge
  routes, not backend-only checks or local shell substitutes.
- #97/#98 added the first source/docs/tests safe-probe catalog, promoted from
  the Project #6 roadmap draft item.
- #99/#100 added the Context7 safe-probe policy contract.
- #101/#102 added the Context7 safe-probe validation result builder.
- #103/#104 updated helper guidance and expected-shape diagnostics so
  safe-probe result fields are visible to project-init callers.
- #105/#106 added the Mentality safe-probe policy contract for governance
  list/read proof.
- #109/#110 added the ssh-tmux safe-probe policy contract for target-client
  list-sessions and existing-session metadata proof.
- #113/#114 added the OpenZeppelin Solidity Contracts safe-probe policy
  contract for constrained deterministic ERC-20 preview proof.
- These are source-level contracts and tests. They do not prove live
  runtime/client validation, Docker behavior, host Pi install/reload, or
  ContextForge registry state. The OpenZeppelin contract also does not prove
  generated Solidity is audited or deployable.

Near-term gap:

- Continue implementing harmless read-only probe contracts one service or
  service class at a time. The next source-only candidates are tighter
  conditional-probe scoping for remaining credential, browser, and
  project-scoped services such as GitHub, web-search, Exa Search, Playwright,
  and Serena/project-scoped services. Each future runtime validation claim
  must still be tied to the exact target client and exercised surface.
- #144 now owns the ready validation request for target-client-visible
  verification. It should be used to prevent backend health, registration, or
  source contracts from being overclaimed as target-client readiness.

### Operator Productization

Outcome: move from many correct scripts and fixtures toward a coherent
operator workflow that remains auditable, idempotent, and approval-aware.

Current state:

- The release-readiness report explicitly treats the RFC MVS as an evidence
  index and readiness statement, not as a polished production operator CLI.
- Current workflows are powerful but distributed across helpers, runbooks,
  issue comments, fixtures, and tests.

Near-term gap:

- Create a productization issue when the next operator-facing pain point is
  concrete enough to slice: command grouping, status dashboard, guided
  retries, evidence summaries, or approval packet generation.
- #159 is now the candidate operator productization issue. Promote it only
  when a concrete command grouping, dashboard, retry, evidence-summary, or
  approval-packet slice is selected.

### Governance/Evidence/SuperLoop

Outcome: preserve continuity through decisions, abeyant intentions, open
questions, evidence comments, draft PRs, and formal goal maintenance.

Current state:

- #25 closed standardized continuity and goal-loop artifacts.
- The SuperLoop remains the operating protocol: refresh evidence, execute one
  bounded transition, document evidence and non-actions, complete the current
  formal goal, and activate the refined successor goal.
- Project #6 `Agent Issue View` now supplies the lightweight cross-object
  coordination index for agents. It should be read at goal re-entry and updated
  during goal maintenance only when durable coordination state changes.

Near-term gap:

- Keep this index current when a path changes phase. Do not let closed
  migration issues remain the only roadmap map for future agents.
- #160 is now the ready validation issue for idempotent GitHub coordination.
  Its 2026-06-18 intake comment `4740100419` records the #130-#161
  classification and Project #6 Agent state readback. #155 and #156 remain
  candidate issues for governance ledger authority and service memory boundary.
- #161 owns the readiness claim guardrails. The durable source contract is
  `docs/readiness-claim-guardrails.md`.

### Legacy Retirement

Outcome: retire predecessor naming, paths, and runtime surfaces only through
focused, evidence-backed phases that do not destabilize the active operator.

Current state:

- #66 closed retired-name cleanup in tracked source.
- #79 and #85 closed major migration/runtime/archive-state cleanup fronts.
- #2 is the remaining open late-phase Serena runtime blocker.

Policy:

- Legacy retirement is a named path, but it is late and deliberately not the
  current primary feature-development driver.
- Do not shut down or cut off legacy/live ContextForge merely because a
  retired surface still exists. Cutoff belongs only after the new stack is
  rigorously proven and changes can be made one bounded refinement at a time.
- #146, #147, and #148 are deferred trust, auth/token-safety, and remote
  exposure issues. They are important, but they imply global trust, credential,
  token, or remote-exposure boundaries and should not be selected casually.

## Project #6 Roadmap Draft Items

The following roadmap paths should be represented in Project #6 as draft
items until they are promoted into concrete issues or PRs:

- `Roadmap: Client-visible activation UX matrix` was promoted to #89/#90 and
  should be marked done or cross-referenced rather than kept as a second active
  owner for the same work.
- `Roadmap: Safe client-visible validation probes` was promoted through
  #97/#99/#101/#103/#105/#109/#113 and should be marked done or
  cross-referenced rather than kept as a second active owner for the same
  completed source-contract series.
- `Roadmap: Operator productization` for helper, registration, readback,
  retry, and approval packet workflows. Issue #159 now owns the first
  issue-level expression of this lane.
- `Roadmap: Dev Docker service expansion` driven by #52 onboarding records and
  bounded runtime approvals.
- `Roadmap: Project inspector and language-profile proof path` for expanding
  project-specific service evidence beyond Serena. Issues #150 and #151 now
  capture the proof-service and language-profile issue-level candidates.
- `Roadmap: Requirement/scenario QA and evidence ledger` for durable
  acceptance evidence across services and clients. Issues #145, #158, and
  #161 now capture verification-trace, surface-label, and readiness-language
  standards.
- `Roadmap: Upstream ContextForge dependency and packaging watch` for tracking
  ContextForge capabilities, bridge behavior, and packaging assumptions.
- `Roadmap: Security/auth/remote exposure gate` for later remote or
  credential-sensitive exposure decisions. Issues #146, #147, and #148 now
  own the deferred trust, token, and remote-exposure issue-level work.

Keep #2 as the explicit deferred late-phase legacy/Serena blocker instead of
creating a duplicate roadmap draft item for legacy cutoff.

When one of these draft items is promoted to a concrete issue or PR, let the
configured Project workflows create the native issue/PR item. Then retire,
defer, or cross-reference the roadmap draft item so the board does not show two
active items for the same work.

## Gap Issue Candidates

These are candidates for future GitHub issues when the operator chooses to
promote them:

- next safe client-visible validation probe contract or policy slice for
  conditional-probe scoping across GitHub, web-search, Exa Search,
  Playwright, and Serena/project-scoped services, now shaped by #144, #158,
  and #161;
- operator productization of helper/registration/readback workflows, now
  represented by candidate issue #159;
- next dev Docker service expansion driven by #52 onboarding records, now
  constrained by #152 and #153;
- project inspector and language-profile proof path, now represented by
  candidate issues #150 and #151;
- requirement/scenario QA and evidence ledger, now partially represented by
  #145, #158, and #161;
- upstream ContextForge dependency and packaging watch;
- security/auth/remote exposure gate, now represented by deferred issues #146,
  #147, and #148;
- late legacy-retirement phase for the remaining #2 Serena blockers.

Do not implement these gaps from this index alone. Each needs its own bounded
issue, approval boundary, evidence plan, and PR topology.
