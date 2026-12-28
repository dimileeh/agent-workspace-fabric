# PR Monitor Adoption

Use PR monitor adoption when a GitHub pull request already exists and the
operator wants AWF to take over review, check, freshness, validation, and merge
monitoring without rerunning the original coding agent.

The supported adoption surfaces are:

- REST: `POST /v1/workspaces/adopt-pr`
- CLI: `awf workspace adopt-pr`
- MCP: `awf_adopt_pull_request_monitor`

The console is an inspection and recovery surface for adopted monitor workspaces.
Start adoption through REST, CLI, or MCP, then use the console to inspect and
recover it.

## Preflight

Start the API and worker through the local service bootstrap, then confirm the
control-plane token and GitHub token are visible to the process that will adopt
the PR:

```bash
awf service status --provider github --format pretty
gh auth status
```

REST and protected CLI/MCP-backed calls use `AWF_API_TOKEN` as the AWF control
plane bearer token. GitHub operations use `AWF_GITHUB_TOKEN`; `GH_TOKEN` and
`GITHUB_TOKEN` are accepted fallbacks. Do not paste token values into commands,
logs, PR comments, or screenshots.

The GitHub credential must be able to read PR metadata, read and write review threads
and issue comments, read checks, push updates to the PR branch when the monitor
has to fix comments or CI failures, and merge only when the adopted workspace
has `auto_merge=true`. Fine-grained tokens, classic tokens, GitHub App tokens,
and `gh` keyring auth expose those capabilities differently, so use
`awf service status --provider github` and `gh auth status` as the readiness
check instead of documenting a secret value.

## Adopt Through CLI

Adopt by repo slug plus PR number:

```bash
awf workspace adopt-pr \
  --repo owner/repo \
  --pr 123 \
  --auto-merge \
  --external-id CLOUD-TASK-42 \
  --task-class test_task \
  --reason "attach AWF to existing PR"
```

Or adopt by full PR URL:

```bash
awf workspace adopt-pr \
  --pr-url https://github.com/owner/repo/pull/123 \
  --no-auto-merge \
  --initial-review-grace-period-seconds 900
```

Auto-merge is opt-in. Omit both flags to use the repo/profile default (off
unless configured in `monitor.auto_merge`). Pass `--auto-merge` to let the
monitor merge after comments, checks, freshness, validation provenance, merge queue
policy, and the initial review grace window are clean. `--no-auto-merge` keeps
AWF monitoring and repairing the PR, but a human must merge it.

`initial_review_grace_period_seconds` is optional. Omit it to use the resolved
profile monitor policy; the profile default is 900 seconds. Set it to `0` only
for explicit fast-path tests.

Optional adoption identity inputs (parity with workspace create):

- `--external-id` / `external_id`: optional external task id persisted on the
  adopted workspace and task. Omit it to use the generated repo/PR adoption
  identity.
- `--task-class` / `task_class`: optional task class for scheduling and policy
  parity (`docs_task`, `test_task`, `refactor_task`, `migration_task`,
  `dependency_task`, or `build_config_task`). Omit it to leave the class unset.

Cursor Auto routing is also part of the adoption policy. For local execution,
pass `--agent cursor --cursor-auto-mode cost|balance|intelligence` (REST/MCP:
`cursor_auto_mode`). Do not combine it with generic `effort` or a fixed model.
Hosted adoption rejects this field until the AWF Cloud task contract supports
it explicitly.

A new local adoption with `--agent codex` (the default) is refused up front with
`PROVIDER_READINESS_PRECHECK_FAILED` (HTTP 503, reason `CODEX_FILE_AUTH_EXPIRED`
in `detail.provider_readiness_preflight`) when the access token in the mounted
`~/.codex/auth.json` has expired; no workspace is created. Run `codex` once on
the host, or `codex login` if that fails, then adopt again. There is no override.
Replays that attach to an existing adoption and hosted adoption are not checked,
and a missing Codex credential does not refuse adoption because the repo profile
is resolved only at provisioning.

Retry with the same raw grace override used by the first adoption request. An
omitted/null value means "use the profile policy" and is stored separately from
an explicit `900`, even when the resolved profile default is also 900 seconds.

## Troubleshooting `Not Found` from `adopt-pr`

If `awf workspace adopt-pr` returns `Not Found` before any workspace appears:

- Verify the CLI is targeting the same API root as your REST calls.
- For plain API roots, `AWF_BASE_URL` can be `http://host:8000`, `http://host:8000/`,
  `http://host:8000/v1`, or `http://host:8000/v1/`.
- For reverse-proxy setups, set `AWF_BASE_URL` to the proxy mount
  (for example, `http://host:8000/awf` or `http://host:8000/awf/v1`).
- `AWF_CLI_BASE_URL` is still honored for compatibility, but is deprecated; use
  `AWF_BASE_URL` for new scripts.
- When neither variable is set, the host CLI derives
  `http://localhost:${AWF_API_HOST_PORT:-8000}`.
- If your base URL already ends in `/v1`, the CLI no longer doubles the prefix.
  In other words, `.../v1` + `POST /v1/workspaces/adopt-pr` now resolves to
  `.../v1/workspaces/adopt-pr`, not `.../v1/v1/workspaces/adopt-pr`.
- If a direct REST request succeeds with the same command payload, compare the
  two URLs in logs; the CLI now emits lines like
  `error: POST <normalized_url> -> HTTP 404` before response output to help
  spot route-level mismatches quickly. URL debug context redacts token-like query
  values to avoid secret leakage.

## Adopt Through REST

REST adoption requires `Authorization: Bearer $AWF_API_TOKEN` but does not
require a caller-supplied `Idempotency-Key`. AWF derives deterministic repo/PR
idempotency from the normalized repository identity and PR number.

```bash
curl -X POST "http://localhost:8000/v1/workspaces/adopt-pr" \
  -H "Authorization: Bearer $AWF_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "repo_slug": "owner/repo",
    "pr_number": 123,
    "auto_merge": true,
    "initial_review_grace_period_seconds": 900,
    "external_id": "CLOUD-TASK-42",
    "task_class": "test_task",
    "agent": "cursor",
    "cursor_auto_mode": "intelligence",
    "reason": "attach AWF to existing PR"
  }'
```

The response includes `workspace_id`, PR refs and SHAs, `monitor_policy`,
`validation_provenance`, `status_url`, `events_url`, `logs_url`, and
`attached_existing`.

## Adopt Through MCP

Use the MCP tool when an agent orchestrator should make a typed control-plane
call instead of shelling out:

```json
{
  "tool": "awf_adopt_pull_request_monitor",
  "arguments": {
    "repo_slug": "owner/repo",
    "pr_number": 123,
    "auto_merge": true,
    "initial_review_grace_period_seconds": 900,
    "external_id": "CLOUD-TASK-42",
    "task_class": "test_task",
    "reason": "attach AWF to existing PR"
  }
}
```

The MCP response mirrors `PullRequestMonitorAdoptionResponse`. Structured
terminal PR errors include `PR_ALREADY_CLOSED`, `PR_ALREADY_MERGED`,
`PR_NOT_FOUND`, `INVALID_GITHUB_REPO`, `PR_ADOPTION_INPUT_REQUIRED`,
`PR_METADATA_FETCH_FAILED`, `PR_METADATA_INVALID`,
`PR_ADOPTION_POLICY_CONFLICT`, `TASK_EXTERNAL_ID_CONFLICT`,
`INVALID_PROFILE`, and `PROVIDER_READINESS_PRECHECK_FAILED`.

## Idempotency And Retries

AWF normalizes the GitHub repository identity and PR number, then stores a
deterministic repo/PR adoption key. A repeat adoption for the same repo/PR and
the same monitor policy returns the existing live or otherwise resumable
workspace with `attached_existing=true`; it does not fetch metadata again or
create another monitor workspace.

Policy changes on an existing live adoption return
`PR_ADOPTION_POLICY_CONFLICT`. That includes changes to `repo_url`, `agent`,
`model`, `effort`, `cursor_auto_mode`, `profile_ref`, inline profile, `auto_merge`,
`initial_review_grace_period_seconds`, `external_id`, or `task_class`.

### Automatic profile resolution trust boundary

For adopted `sync_feature_pr` workspaces with `profile_ref=auto` (or unset) and
no operator-supplied inline profile, AWF resolves and freezes `resolved_profile`
from the **immutable adopted target-base revision** (`pr_adoption.base_sha`,
falling back to a full `base_commit` only when adoption `base_sha` is absent).
The durable workspace worktree remains the PR head so
monitor repairs can fast-forward push that branch, but PR-head
`.awf/workspace.yml` content is never used as the bootstrap profile for that
path. Explicit inline profiles and non-`auto` registry `profile_ref` values keep
their existing precedence. If the trusted base snapshot cannot be materialized,
resolved, or reclaimed, provisioning fails closed (no silent fallback to the PR
head). A `repo:` `monitor.auto_merge` default from an adopted profile authorizes
auto-merge only when trusted-base provenance was stamped and verified; legacy
frozen PR-head profiles still require an explicit operator auto-merge intent.

For idempotent retries, omitted/null and explicit `900` are different adoption
policies. If the first request omitted the grace override, later REST or MCP
retries must also omit it or send `null`; if the first request set `900`,
retries must set `900`.

The same raw policy rule applies to agent selection and agent overrides, but
`agent` has a default rather than null/no-override semantics. For retries,
omitting `agent` requests the default `codex` agent policy; it is not a no-op
for conflict detection, and conflicts with an existing live adoption for another
agent. For overrides, request `model` and `effort` inputs persist as
`agent_model` and `agent_effort` in `task_policy`; omitting `model` or `effort`
requests the default/no-override policy, so a replay that omits those fields
conflicts with an existing live adoption pinned to explicit `agent_model` or
`agent_effort` values from prior `model` or `effort` inputs.

Adoption identity retries follow the same live-policy rule: omit `external_id`
to use the generated repo/PR adoption identity, and omit `task_class` to leave
the class unset. Changing either value on a live adoption returns
`PR_ADOPTION_POLICY_CONFLICT`. An explicit `external_id` that already belongs to
a different task scope returns `TASK_EXTERNAL_ID_CONFLICT` instead of attaching
or creating under the wrong identity. `detail.mismatched_fields` lists which of `repo`, `base`, `task_class`, `owned_paths`, and `title` differ (sorted; never the values). It is `["external_id"]` alone when the request's saved key (idempotency key) resolves to a task already stamped with a different explicit `external_id`.

Terminal adoption retries: destroyed, destroying, cancelled, failed, completed,
and superseded adoption rows are not reused as live monitor attachments. AWF
fetches fresh PR metadata, creates a fresh monitor workspace with
`attached_existing=false`, supersedes the previous canonical adoption row when
it still owns the deterministic key, and records previous terminal adoption
lineage on the new workspace. If stale task idempotency data remains from an
older adoption, AWF allocates a generated task key so the fresh monitor is not
linked back to stale task scope or title. Terminal re-adoption with the same
explicit `external_id` supersedes the prior row's external-id slot so the fresh
monitor can reclaim that identity; an omitted `external_id` on terminal retry
mints a generated generation rather than reusing a stale owned slot.

Seeding from the terminal predecessor: when a terminal row is superseded, AWF
copies an allowlisted subset of its `monitor_threads_addressed` onto the fresh
workspace so the successor does not re-disposition comments its predecessor
already triaged. Exactly five marker classes cross that boundary — thread /
review-comment / `issue:<id>` verdicts, `__review_comment_body_hash__:*` and
`__review_thread_body_hash__:*` evidence, `__deferred_issue_filed__:*` markers,
and the `__operator_decision__:*` ruling that un-parked a thread whose verdict
the operator guide cleared, carrying its `__operator_decision_at__:*` issue-time
binding (that thread crosses owed an answer, so the ruling travels with it
instead of the successor re-prompting the agent with the reviewer text it
already escalated on — and the stamp keeps a reviewer reply that postdates the
ruling able to retire it). Everything else (protected block state,
awaiting-check timestamps, operator-hint cycle bookkeeping, merge-block and
workflow-scope markers) is
deliberately left behind and re-derived from the live PR. A copy appends a
`workspace.pr_monitor_adoption_seeded` event with reason code
`PR_ADOPTION_SEEDED_FROM_PREDECESSOR`, the predecessor workspace id, and the
copied keys; no copy means no event. Inline-thread body hashes travel with
seeded `PRRT_...` verdicts so the successor's first-cycle stale-state hygiene
does not drop unchanged dispositions.

Optional adoption `hint`: pass `hint` (REST/MCP) or `--hint` (CLI) to arm an
operator directive on the new workspace as a pending operator hint with reason
code `PR_ADOPTION_OPERATOR_HINT`. `decide()` returns `AddressOperatorHint` at
gate 2 — ahead of `AddressComments` and every gate after it, but *behind* gate
1's `SyncBase`. An adopted PR that is behind its base (or BEHIND / DIRTY)
therefore integrates the base first — including, on DIRTY, a
conflict-resolution agent pass — and consumes the hint on a later cycle. The
hint steers the repair work; it is not a first-cycle path constraint and cannot
restrict what base synchronization touches. It is recorded on the adoption
operation and the `workspace.pr_monitor_adoption_requested` event, and is
ignored when the request attaches to an already-live adoption
(`attached_existing=true`) — use the `guide` control for a live workspace.

Closed or merged GitHub PRs are rejected before workspace creation with
structured errors such as `PR_ALREADY_CLOSED` and `PR_ALREADY_MERGED`.

## Inspect The Adopted Monitor

Open the console after adoption and select the returned workspace. The useful
panels are workspace details, events, operations, logs, validation provenance,
runtime, and the Merge Queue view. The details and timeline show the adoption
event, PR URL, monitor policy, current status, and recovery operations. The log
panel shows durable monitor streams after the worker starts the PR monitor.

CLI inspection:

```bash
awf workspace show ws_123 --format pretty
awf workspace events ws_123 --limit 50 --format pretty
awf workspace operations ws_123 --limit 25 --format pretty
awf workspace logs ws_123 --format pretty
awf workspace log ws_123 agent.stdout --offset 0 --limit-bytes 65536
```

REST inspection:

Route equivalents for automation include `GET /v1/workspaces/{workspace_id}`,
`GET /v1/workspaces/{workspace_id}/events`, `GET /v1/workspaces/{workspace_id}/operations`,
`GET /v1/workspaces/{workspace_id}/logs`, `GET /v1/workspaces/{workspace_id}/validation`,
and `GET /v1/merge-queue`.

```bash
curl -H "Authorization: Bearer $AWF_API_TOKEN" \
  "http://localhost:8000/v1/workspaces/ws_123"
curl -H "Authorization: Bearer $AWF_API_TOKEN" \
  "http://localhost:8000/v1/workspaces/ws_123/events?limit=50"
curl -H "Authorization: Bearer $AWF_API_TOKEN" \
  "http://localhost:8000/v1/workspaces/ws_123/operations?limit=25"
curl -H "Authorization: Bearer $AWF_API_TOKEN" \
  "http://localhost:8000/v1/workspaces/ws_123/logs"
curl -H "Authorization: Bearer $AWF_API_TOKEN" \
  "http://localhost:8000/v1/workspaces/ws_123/validation"
curl -H "Authorization: Bearer $AWF_API_TOKEN" \
  "http://localhost:8000/v1/merge-queue"
```

MCP inspection tools:

- `awf_get_workspace`
- `awf_list_workspace_events`
- `awf_list_workspace_operations`
- `awf_list_workspace_logs`
- `awf_read_workspace_log`
- `awf_list_workspace_validation`
- `awf_list_workspace_stale_reasons`
- `awf_list_merge_queue`

## Recovery Operations

Use recovery controls when the monitor is stale, stranded, blocked on validation
freshness, or needs an operator-initiated refresh. Mutating controls require
auditable reasons and, where the REST API requires it, an `Idempotency-Key`.

CLI supports remonitor and retry:

```bash
awf workspace remonitor ws_123 \
  --idempotency-key remonitor-ws-123-001 \
  --reason "worker restarted"

awf workspace retry ws_123 --provider-readiness-override-reason "provider recovered"
```

Use `remonitor` only when the workspace still has its persisted PR identity and
monitor runtime metadata. If AWF returns
`WORKSPACE_REMONITOR_METADATA_MISSING`, use `retry` so the replacement attempt
reprovisions the runtime and reattaches the existing PR.

REST exposes the broader recovery surface:

```bash
curl -X POST "http://localhost:8000/v1/workspaces/ws_123/remonitor" \
  -H "Authorization: Bearer $AWF_API_TOKEN" \
  -H "Idempotency-Key: remonitor-ws-123-001" \
  -H "Content-Type: application/json" \
  -d '{"reason": "worker restarted"}'

curl -X POST "http://localhost:8000/v1/workspaces/ws_123/refresh" \
  -H "Authorization: Bearer $AWF_API_TOKEN" \
  -H "Idempotency-Key: refresh-ws-123-001" \
  -H "Content-Type: application/json" \
  -d '{"reason": "refresh GitHub state"}'

curl -X POST "http://localhost:8000/v1/workspaces/ws_123/validate" \
  -H "Authorization: Bearer $AWF_API_TOKEN" \
  -H "Idempotency-Key: validate-ws-123-001" \
  -H "Content-Type: application/json" \
  -d '{"reason": "prove current head", "requested_tier": 2}'

curl -X POST "http://localhost:8000/v1/workspaces/ws_123/rebase" \
  -H "Authorization: Bearer $AWF_API_TOKEN" \
  -H "Idempotency-Key: rebase-ws-123-001" \
  -H "Content-Type: application/json" \
  -d '{"reason": "target branch advanced"}'
```

MCP recovery tools are `awf_remonitor_workspace`,
`awf_request_workspace_validation`, `awf_refresh_workspace`,
`awf_rebase_workspace`, and `awf_retry_workspace`.

## Mocked Local Demo

The docs-tested demo path validates adoption examples without mutating a live PR.
Run the mocked unit tests that exercise REST, CLI, and MCP adoption with
in-process metadata fetchers:

```bash
uv run --python 3.12 --extra dev pytest \
  tests/unit/api/test_pr_monitor_adoption.py \
  tests/unit/cli/test_cli.py::TestWorkspaceAdoptPr \
  tests/unit/mcp/test_mcp_server.py::TestToolRegistration::test_adopt_pull_request_monitor_tool_creates_adoption \
  tests/unit/mcp/test_mcp_server.py::TestToolRegistration::test_adopt_pull_request_monitor_tool_returns_terminal_pr_error_result \
  -q
```

Those tests prove the documented REST route, CLI command, MCP tool name, auth
header handling, policy flags, deterministic replay, and terminal PR errors
without needing a live GitHub PR. For broader first-run diagnostics that also
avoid live PR mutation, run `awf smoke run --mocked-local`.
