# Public API for task submission

Submit tasks in OpenAI or Anthropic format. Open **Public API** at `/admin#apientry` to choose a mode.

| Mode | When to use it | OpenAI | Anthropic | Key |
|---|---|---|---|---|
| [Model requests](openai-entry.en.md) | Use Codex, Claude Code, chat, support apps, or gateways. Send text, images, or tools. Get text or tool calls without creating a task. Your client runs the tools. | `/openai/v1/chat/completions`, `/openai/v1/responses` | `/anthropic/v1/messages` | Model key from Model requests |
| Task submission | Create tasks from an app or automation. Get code changes, files, results, or a branch. | `/v1/openai/chat/completions`, `/v1/openai/responses` | `/v1/anthropic/messages` | Program REST key |

## Get a task key

As an admin, select a project and create a key under Public API → Task submission. You can also choose Program REST under Members and access → Add client. Both views manage the same client record. Disabling it immediately revokes the key permanently. Save the key as `AR_KEY` in your environment. You can only see it once. Existing project permissions, member connectors, and legacy task keys still work. Do not use admin, executor, or inbox session credentials.

Under Try it, select an active key, enter a short prompt, and send it. **This creates a real task.** The console sends only the key ID and uses the client's project permissions. Today's count includes authenticated requests to the standard endpoints and `/v1/tasks`, including queries and tests, by UTC day. Token and USD totals use the task settlement date. The amount may be unavailable if rate data is incomplete.

Each mode requires its own key. The legacy alias `POST /anthropic/v1/messages` selects the mode by key type and still accepts task keys. Use the base URLs below for new clients. Replace the example domain with your own. To submit or track native tasks, use `POST /v1/tasks` or `GET /v1/tasks/{id}` with the same program REST key as a Bearer token. Task records show API as the source and Program as the client.

| Protocol | base_url | Authentication |
| --- | --- | --- |
| OpenAI | `https://demo.example.com/v1/openai` | `Authorization: Bearer <Key>` |
| Anthropic | `https://demo.example.com/v1/anthropic` | `x-api-key: <Key>` or Bearer. The server ignores `anthropic-version`. |

Paths below are relative to each base_url. Send JSON for requests and multipart for files. Streams use SSE. Anthropic clients can append an extra `/v1`. Send `Idempotency-Key` to reuse the task's idempotency key. Reuse a key for retries and generate a new key for each new task. For batches, the client and key identify the batch. Each custom_id identifies one item.

## Access for new projects

Web sessions, the IDE, and personal keys use `POST /v1/projects {"name":"demo"}`. Mobile keys can also use `POST /v1/mobile/projects`. For MCP, call `create_project(name="demo")`. New projects have full access by default without approval. Repository bindings, public API execution limits, safety policies, and terminal sandboxes still apply.

Only the site's admins can send `access_mode="sandbox"` at creation or disable full access later with `PUT /v1/projects/{name}/trusted {"trusted":false}`. Each mirror has its own admins. Creation ignores the legacy boolean `trusted`, including `false` sent by older clients. Existing projects keep their settings. The creator or project lead can request full access again on the project page.

| Project creator | `POST /v1/projects` · `create_project` |
| --- | --- |
| Site admin | Full access by default. Set `access_mode="sandbox"` to start in a sandbox. The server ignores `trusted`. |
| Project lead | Full access by default. Only an admin can set `access_mode="sandbox"`. The server ignores `trusted`. |
| Member | Full access by default. Ask an admin for `access_mode="sandbox"`. The server ignores `trusted`. |

## Enable dispatch tools

`POST /v1/tasks` and the MCP tool `submit_task` accept the optional boolean `allow_dispatch_tools`. It defaults to `false`. Use this body with a member session or personal agent authorization in ROAN IDE.

```json
{"project":"example-team","prompt":"Review the project backlog, assign tasks as requested, and summarize the results.","allow_dispatch_tools":true}
```

Only admins and leads of the current project can enable dispatch tools. Public API keys, shared connectors, worker credentials, and the built-in assistant cannot enable them. The server checks the member, project, and authorization scope. A failed check returns `403 DISPATCH_FORBIDDEN`. Follow-up tasks inherit the session setting. The server checks permissions on submission, append, and execution. Start a new session to change the setting.

- Only Codex and Claude Code support these tools. Workers must advertise `dispatch_tools_v1` at registration and when claiming a task. The executor receives MCP credentials through environment variables for this project and lease only. They grant no REST access and expire on completion, cancellation, reassignment, lease expiry, or disconnection.
- Available tools are `list_workers`, `list_tasks`, `get_task_status`, `get_task_result`, `list_events`, `list_project_sessions`, `list_merge_requests`, `check_inbox`, `ack_ticket`, `done_ticket`, `submit_task`, `append_task`, and `update_inbox_branch`. Receipt acknowledgments use a separate cursor. Tools cannot create staff, set a push branch, start a release, or grant dispatch permissions to subtasks.
- Subtasks retain the original submitter and billing owner and count toward quota. Task details include the parent ID in `dispatch_parent`. Each task can submit up to 20 subtasks and have up to 10 open at once. Exceeding these limits returns `429 DISPATCH_TOTAL_LIMIT` and `429 DISPATCH_ACTIVE_LIMIT`, respectively. Retries with the same idempotency key count once.
- Admins and project leads can check task details or request `GET /v1/tasks/{id}/dispatch-calls?limit=100&before=sequence`. The server returns `calls` in descending sequence order with `seq`, `ts`, `task_id`, `tool`, and `result` (`ok`, `denied`, or `error`). It records neither arguments nor returned content. Omit `before` for the first page.

### Inbox branches

Set branches that allow direct updates in project settings, or send `{"inbox_branches":["inbox"]}` to `PATCH /v1/projects/{name}/prefs`. Only `example-team` and `sampleproject` preset `inbox`. An empty array disables updates. Create the target branch in the project's confirmed default repository. Give the server's Git account read and write access. Executors never receive repository credentials.

MCP `update_inbox_branch` accepts `branch`, `message`, `files`, and optional `base_commit`. Use repository-relative paths and complete UTF-8 text, or `null` to delete a file. Each call accepts up to 64 files totaling 1 MiB. For edits, send the 40-character commit ID you started from. If omitted, the server uses the remote branch at call time.

```json
{"branch":"inbox","message":"Record acceptance results","files":{"reports/acceptance.md":"Tests passed.\n"}}
```

The server only pushes fast-forward updates. If the remote changes concurrently, it rebases on the latest commit and retries up to 3 times. On `INBOX_CONFLICT`, resolve conflicts against the latest content and resubmit. Success returns `branch`, `commit_sha`, and `changed`, plus `retries` if the server pushed.

### Process incoming messages automatically

Enable automatic processing in project settings or send `{"auto_letters":true}` to `PATCH /v1/projects/{name}/prefs`. Only `example-team` enables it by default.

- **Receive**. The server processes incoming tickets (`kind=inbox`) for the project. Projects with a `inbox` branch also check `LETTERS.md` and `REQUESTS.md` every minute. Each new message creates a ticket. Edits with the same ID append to it. Deleting the original leaves the ticket intact. System notices are excluded.
- **Process**. Each message creates one task. Questions get a direct answer. Fixes follow the project's merge and release rules. Spending, stopping machines, deleting data, handling keys, and making customer commitments require the project lead to choose an option. Failed tasks retry once on another machine. A second failure goes to the lead with a reason.
- **Reply**. Replies go to the ticket. Git messages also get a reply in `REPLIES.md` or `REQUESTS.md`.
- **Notify**. The lead gets a reminder if processing has not started after 10 minutes or there is no reply after 60 minutes.

`GET /v1/me/inbox` returns your outgoing messages and messages for projects you lead in `letters`. The `state` is `received`, `working`, `answered`, or `lead` (awaiting a decision). `overdue` flags late replies. `letters_overdue` counts them across projects you lead.

## Safety policy and admin endpoints

Admins can review two independent settings in Security and access → Safety policy (`/admin#security/policy`).

- **Task checks** (`task_level`). The primary site defaults to log only (`observe`), which allows submission. Mirrors default to standard (`standard`), which blocks and logs violations. You can also turn checks off (`off`). The site's task level applies to member submissions through desktop, IDE, MCP, web, and mobile clients. It also covers the built-in assistant, image and video generation, and automations. Member violations never pause keys.
- **Public API checks** (`level`). The default is standard (`standard`). Other levels are strict (`strict`) and off (`off`, log local matches only). Mirrors follow the primary site. For program REST keys, including OpenAI and Anthropic requests, standard and strict block attacks and illegal content and log distillation matches. Model requests also check for distillation. They inspect system messages (review only) and the last 6 user messages.

Task submissions, continuations, and appends check only new user text. They skip history and system messages. The server checks inbox tickets (`inbox`) only when they become executable tasks. Identical content blocked by a provider cannot be resubmitted on the site for 1 hour, even with checks off.

Local blocks return HTTP 400 `safety_policy` before task creation or streaming. A key pauses for 1 hour (HTTP 429 `safety_paused`) after 5 local blocks that account for at least 10% of requests in 1 hour (count tasks for task submission), or 2 provider blocks in that hour. Model requests may also return HTTP 429 `safety_limited`. On 429, wait the number of seconds in `Retry-After`. See [Model requests](openai-entry.en.md) and [Safety policy](openai-entry.en.md#safety-policy) for error bodies and counting rules.

Use site authentication for these paths relative to the site root. Console session writes require `X-AR-Session: 1`.

| Endpoint | Access and response |
|---|---|
| `GET /v1/settings/safety` | Any authenticated site user. Returns the effective `task_level` and `level` and whether the user can edit them in `editable`. |
| `PUT /v1/settings/safety` | Primary site admins only. Set `task_level`, public API `level`, or both. Omitted fields keep their values. You can send just `{"level":"standard"}`. Returns the updated settings. Mirrors are read-only and return 403 on writes. |

| `GET /v1/admin/safety/summary` | Site admins. Returns `task_level`, `level`, `editable`, total blocks in the last 7 days (`blocked`), and `counts` by category (`attack`, `distill`, `illegal`). |
| `GET /v1/admin/safety/events?page=1&limit=20` | Site admins. Returns `events` from the last 30 days, newest first, plus `page`, `limit`, and `has_more`. Pages start at 1. The default is 20 entries per page, up to 100. |

Both summary and events accept the Access sources filter `access_method`, including `ide` (`roan_ide`). Records contain `id`, `at` (UTC), `access_method`, `key_id`, `key_name`, `mode` (`model` or `task`), `category`, `rule_id`, `action` (`block`, `provider`, `limit`, `pause`, or `observe`), `request_id`, `model`, and `until_at` (end of a limit or pause). The server stores no prompt text.

## Model and metadata

Both versions of `GET /models` return a `data` list. Each item includes `online_executors`, the count of online executors including busy ones. The default `auto` lets the server choose. Use `claude-code` or `claude-*` for Claude Code and `codex`, `codex-*`, or `gpt-*` for Codex. Aliases select only the executor. Supply any fields required by your SDK, including model and max_tokens.



Pass task options in `metadata` or each batch item's `params.metadata`. All fields are optional.

| Field | Usage |
|---|---|
| project | Project name. The server selects the only available project or returns 400 with the choices if several are available. |
| session | Project session name or `project/session`. A session stays on one machine and executor. |
| create_session | Boolean. Set to true to create a missing session. Closed sessions cannot reopen. |
| machine | Pin to a machine by number (for example, `12#`), slot (`12# W2`), or worker ID. Mutually exclusive with a named session. |
| prefer | Optional preference for `subscription`, `claude_code`, or `codex`. Omit to use site rules. |
| priority | Integer. Lower values run first. Defaults to 5. |
| title | Task title. Defaults to a title generated from the prompt. |
| repo / base_ref | Repository (such as owner/name) and starting branch, tag, or commit. |
| push | Requires repo. Use true to push the task branch or a string for a target branch. Off by default. When enabled, interruptions due to quota, model limits, or provider failures also push a checkpoint to that branch so work can resume. |
| timeout_s | Runtime alert threshold in seconds. Defaults to 0 (off). Alerts appear in task details and stall reminders. They never stop or rerun a task. HTTP timeouts are independent. |
| idle_timeout_s | Seconds without progress before an alert. Defaults to 0 (off). Alerts never stop or rerun a task. |
| previous_message_id | Previous Anthropic `msg_…`. Send only new content when continuing. |

If you omit the session, the project assigns one using its existing rules. When no project sessions are open, Responses and Messages generate a session key. Automatic assignment can leave a task without a session until a worker claims it. Continuing before then returns 409. Named sessions work across protocols. Synchronous requests wait up to 600 seconds. Set the client timeout to at least 660 seconds. Submit long tasks asynchronously.

## OpenAI

- `POST /responses` accepts `input` as a string or message array. `instructions` precedes the prompt. Messages can contain text, `input_text`, `output_text`, and `input_file`. Continue with `previous_response_id` or `conversation` (the previous conversation.id, a resp_ ID, or an object with id).
- `background:true` returns queued immediately. The default is synchronous and returns in_progress if the wait times out. Check progress with `GET /responses/{id}`, cancel under the original permissions with `POST /responses/{id}/cancel`, or list input with `GET /responses/{id}/input_items`. Task states queued, leased/running, succeeded, failed, and cancelled map to queued, in_progress, completed, failed, and cancelled.
- The response ID is `resp_<task ID>`. Read text from `output[0].content[0].text`. usage includes input_tokens, output_tokens, and total_tokens. metadata includes task_id, project, session, machine (the actual machine), executor, branch, and commit_sha. Unknown fields can be empty.
- `stream:true` takes precedence over background. SSE starts with response.created and response.in_progress. It sends response.output_text.delta between output item and content block events, then response.completed, response.failed, or response.cancelled. Stream failures emit error. Executor events determine delta size. If intermediate events are missing, the server returns the final text.
- `POST /chat/completions` accepts messages and returns chat.completion synchronously or chat.completion.chunk and [DONE] when streaming.
- Upload a file with `POST /files`. The server accepts purpose as supplied. Use `GET /files/{id}` for metadata. Use the returned id in `{"role":"user","content":[{"type":"input_file","file_id":"a_…"},{"type":"input_text","text":"Summarize the attachment"}]}`. Attachment size, expiry, and draft limits apply. For multiple files, include `draft_id=<first file id>` in the form after the first upload and submit the draft once.

## Anthropic

- `POST /messages` accepts system and messages (strings or text blocks). max_tokens does not limit execution. The response includes `msg_<task ID>`, assistant content text blocks, input_tokens, and output_tokens. stop_reason is end_turn on success and null on wait timeout. Query the extension `GET /messages/{id}` with metadata.task_id, the message ID, or the raw task ID. Check metadata.status for task state.
- `stream:true` sends message_start, content_block_start, content_block_delta (text_delta), content_block_stop, message_delta, then message_stop.
- `POST /messages/batches` accepts requests with a unique custom_id and params per item. Each item creates one task. Use `GET /messages/batches/{id}` for processing_status and request_counts. Once ended, read JSONL from `GET /messages/batches/{id}/results`. Match each custom_id to the request. result.type is succeeded, errored, or canceled. `POST /messages/batches/{id}/cancel` cancels unfinished items.

OpenAI errors include error.message, type, code, and param. Anthropic sets the top-level type to error and returns error.type and error.message. Status codes include 401 authentication_error, 403 permission_error (OpenAI code PROJECT_FORBIDDEN), 404 not_found_error, and invalid_request_error for 400 invalid parameters or 409 session conflicts. If no executor is available, 503 returns server_error for OpenAI and overloaded_error for Anthropic. Internal errors return 500 api_error.

## Runnable examples

Set AR_KEY and AR_PROJECT first. The Python examples use the openai and anthropic packages. The curl example requires jq. These examples submit real tasks.

### Python · OpenAI

```python
import os, time
from openai import OpenAI

c = OpenAI(base_url="https://demo.example.com/v1/openai", api_key=os.environ["AR_KEY"], timeout=660)
args = dict(model="auto", metadata={"project": os.environ["AR_PROJECT"]})
r = c.responses.create(input="Give me two test cases", **args)  # Synchronous
print(r.output_text)
if r.status == "completed":
    print(c.responses.create(input="Expand on the first one", previous_response_id=r.id, **args).output_text)
job = c.responses.create(input="List the acceptance steps", background=True, **args)  # Asynchronous
while job.status in ("queued", "in_progress"):
    time.sleep(3)
    job = c.responses.retrieve(job.id)
print(job.status, job.output_text)
for e in c.responses.create(input="Summarize the risks", stream=True, **args):
    if e.type == "response.output_text.delta":
        print(e.delta, end="", flush=True)
```

### Python · Anthropic

```python
import os, time
from anthropic import Anthropic

c = Anthropic(base_url="https://demo.example.com/v1/anthropic", api_key=os.environ["AR_KEY"], timeout=660)
def params(text, **meta):
    return dict(model="auto", max_tokens=1024, messages=[{"role":"user", "content":text}],
                metadata={"project":os.environ["AR_PROJECT"], **meta})

r = c.messages.create(**params("List the key areas to test"))  # Synchronous
print(r.content[0].text)
if r.stop_reason == "end_turn":
    print(c.messages.create(**params("Expand on the first item", previous_message_id=r.id)).content[0].text)
b = c.messages.batches.create(requests=[
    {"custom_id":"a", "params":params("List the acceptance steps")},
    {"custom_id":"b", "params":params("List the regression risks")}])
while b.processing_status != "ended":
    time.sleep(3)
    b = c.messages.batches.retrieve(b.id)
for line in c.messages.batches.results(b.id):
    print(line.custom_id, line.result)
with c.messages.stream(**params("Write a test summary")) as stream:
    for text in stream.text_stream:
        print(text, end="", flush=True)
```

### curl · Bash

```bash
set -eu
o=https://demo.example.com/v1/openai
a=https://demo.example.com/v1/anthropic
auth=(-H "Authorization: Bearer $AR_KEY" -H 'Content-Type: application/json')
body=$(jq -nc --arg p "$AR_PROJECT" '{model:"auto",input:"Give me two suggestions",metadata:{project:$p}}')
# Synchronous request and follow-up
r=$(curl -fsS "${auth[@]}" -d "$body" "$o/responses")
echo "$r" | jq .output
next=$(jq -nc --arg id "$(echo "$r" | jq -r .id)" '{input:"Expand on the first suggestion",previous_response_id:$id}')
curl -fsS "${auth[@]}" -d "$next" "$o/responses" | jq .output
# Asynchronous request and polling
id=$(curl -fsS "${auth[@]}" -d "$(echo "$body" | jq '.background=true')" "$o/responses" | jq -r .id)
curl -fsS "${auth[@]}" "$o/responses/$id" | jq .
# Streaming
msg=$(jq -nc --arg p "$AR_PROJECT" '{model:"auto",max_tokens:256,stream:true,metadata:{project:$p},messages:[{role:"user",content:"Summarize the risks"}]}')
curl -fsSN -H "x-api-key: $AR_KEY" -H 'Content-Type: application/json' -d "$msg" "$a/messages"
```

## ROAN IDE web authorization

1. The IDE opens `GET /connect/ide?state=<8-256 characters [A-Za-z0-9._~-]>&redirect=<callback>`. `redirect` accepts only `roan://auth`
   and `http://127.0.0.1:<port>/<path>` without user information or a fragment. Other values return 400. Signed-out users go to `/admin?next=…` first.
2. When a member selects Authorize, `POST /v1/connect/ide/authorize {state, redirect}` (web session and `X-AR-Session: 1`)
   returns `{code, redirect_url, expires_in: 300, state}`. The browser opens `redirect?code=eci_…&state=<original>`.
   Cancel redirects to `redirect?error=access_denied&state=…`.
3. Exchange the code with `POST /v1/connect/ide/exchange {code}` to receive `{key, email, base_url}`. The code authenticates the request without a login.
   Each code works once within 5 minutes. The `connect_codes` table stores only its SHA-256 digest with client_type=`roan_ide`.
   Codes are separate from connect.sh codes. Failures return 401 `IDE_CODE_INVALID`, `IDE_CODE_USED`, or `IDE_CODE_EXPIRED`.
4. If the member has no personal key, the server creates one. Otherwise, it keeps the existing key and issues another with `client_type=agent`,
   `client_label="ROAN IDE · <UTC time>"`, and the same permissions. The full key appears only in this response.
   `GET /v1/me/agent-key` lists these keys under `labelled`. Revoke one with `DELETE /v1/me/agent-keys/{id}`.
   Resetting the personal key with `POST /v1/me/agent-key {reset:true}` leaves these keys active.
5. `ide_auth_audit` records grants, exchanges, rejections for used or expired codes, and revocations with email, time, action, IP, User-Agent, and row ID.
   Logs exclude raw codes and keys.

## Specify a task model

- `submit_task` and `POST /v1/tasks` accept optional `model` (string) and `reasoning_effort` (Codex only). Omitted values use the admin's defaults, independent of machine settings. Only enabled models are available. See Model policy.
  Pass the model the user requests. Otherwise, leave it unset.
- With only `model`, the server infers the executor from the prefix (`claude-` for claude_code, `gpt-` for codex, `gemini-` for gemini).
  The following errors return 400 without creating a task. `MODEL_ADAPTER_UNKNOWN` means inference failed. `error_msg` lists the choices and `models` contains the list.
  `MODEL_ADAPTER_CONFLICT` indicates a conflict with the explicit `adapter` or the executor for a continuation. Session conflicts on continuation still use `ADAPTER_CONFLICT`.
  `BAD_MODEL` indicates an invalid name or an inbox task. Invalid effort returns `BAD_REASONING_EFFORT`.
- A disabled model or effort returns 400 `MODEL_NOT_ALLOWED`. The server neither creates a task nor substitutes a model. `error_msg` lists available models. Effort on other executors returns `reasoning_effort_note`.
- If `continue_from` omits `model`, the original explicit choice carries over when the executor is unchanged and that model is still enabled. Otherwise the default applies. An explicit new value takes precedence.
- Task details include `model_choice` with `source` (default or explicit), `named_by`, and `allowed_models`. A model outside the allowed set adds `model_violation`.
- Lists and details include `task_model` and `task_effort`. Leases carry `requested_model` and `requested_effort`. Only workers reporting `task_model_v1`
  can claim tasks with a model. If none qualify, the queue reason identifies the missing executor type and requested model.
- If the CLI rejects a missing, unauthorized, or unsupported model, the server first tries another machine with the same executor type once. Failure returns `MODEL_UNAVAILABLE`. `error_msg` gives the model, machine, executor, and account type
  (subscription, gateway, or official API). The server never substitutes the default model.
- `list_models()` and `GET /v1/models` return each executor type's `models` (enabled models), `default_model`, `default_effort`, `allowed_efforts`,
  `machine_defaults` (reported defaults), and `available` (whether a compatible executor is online and available).
- `POST /v1/workers/{worker_id}/gemini` lets the machine owner enable or disable Gemini on the web. See Gemini subscriptions.
- `GET /v1/settings/model-policy` returns default, allowed, and fallback models and reasoning effort settings by type. For admins, `groups[].models[]` includes `sources`, `channel_ids: string[]` (IDs of channels offering the model, including platform channels), and `subscription: boolean` (whether a subscription offers it). Member responses omit sources.
- `GET /v1/model-channels` returns the provider display name in `channels[].provider`. On mirrors, channels with `managed_by="platform"` also return `talk_only: string[]` with IDs of chat models that cannot run commands. For unknown gateways without a display name, `provider` is `""` and the domain stays private. Older primary sites that omit the field produce `null`. Both cases hide the provider label. Admins can see gateway domains for their own channels.






## Compute pool summary · GET /v1/pool/summary

Use a signed-in session or key. In addition to terminal counts, `api_channels` lists the site's API channels and `terminals` shows how each terminal accesses each model family. The endpoint reads existing check results without running new checks.

```json
{
  "api_channels": [{
    "id": "ch-demo-1", "name": "Example channel", "kind": "openai", "kind_label": "OpenAI", "kind_label_en": "OpenAI",
    "status": "ok", "status_label": "Available", "status_label_en": "Available",
    "serves": ["gpt"], "models": [{"id": "gpt-5.4-mini", "name": "GPT 5.4 Mini"}]
  }],
  "terminals": [{
    "host": "cloud-00000000000000000000000000000001", "name": "Example cloud host", "number": 2, "type": "cloud",
    "access": {
      "claude": {"state": "signed_out", "label": "Signed out", "label_en": "Signed out"},
      "gpt": {"state": "api", "label": "Using site API", "label_en": "Using site API"},
      "gemini": {"state": "off", "label": "Not connected", "label_en": "Not connected"}
    }
  }]
}
```

Fields in `api_channels[]`

| Field | Description |
| --- | --- |
| `kind` | `bedrock`, `azure`, `anthropic`, `openai`, `teamrelay`, `image`, `video`, or `other`. `vertex` is reserved. Gateways, Gemini API, and platform channels use `other`. |
| `status` | `ok` means available. `off` means disabled, paused, disconnected, or expired. `quota` means the quota or daily limit was reached. `error` means unavailable, authentication failed, or unknown. `waiting` means connecting. For details, see `status_label`. |
| `serves` | Supported model types are `claude`, `gpt`, `gemini`, `image`, and `video`. |

`terminals[].host` matches `host` from `GET /v1/workers`. Revoked and removed terminals are excluded. Unnumbered terminals return `null` for `number`. Each `access` entry has a `state`.

| Value | Description |
| --- | --- |
| `subscription` | Uses the subscription signed in on the terminal. |
| `api` | Uses the site API or the terminal's own API. |
| `signed_out` | `Signed out` means the terminal has never signed in and the site has no available channel. `Session expired` means the user must sign in again. |
| `quota` | Quota exhausted. |
| `off` | Software missing or service disconnected. |
| `offline` | Terminal offline. |
| `unknown` | Unknown state or another issue described in `label`. |

Access rules

- Admins see all entries. A ROAN IDE key authorized through an admin's web session has admin visibility here unless restricted to specific projects. This applies only to this endpoint and grants no other permissions.
- Other members and keys see only `name` (always “API channel”), `kind` (always `null`), `status`, `status_label`, `status_label_en`, and `serves` in `api_channels[]`. The `terminals` list respects existing visibility and excludes admin notes from names.
- Both lists omit routing shares, rates, amounts, addresses, keys, and platform sources for all roles.

## Member quotas on mirror sites

Quotas are off by default. Amounts use USD strings with two decimal places at official rates. Quota endpoints return 404 on the primary site. See Member quota rules and examples.

| Endpoint | Access and usage |
| --- | --- |
| `GET /v1/me/quota?days=7` | Signed-in members or their own keys can read quota, usage, balance, provider totals, 7 or 30 days of details, and waiting task counts. Returns `{"enabled":false}` when disabled. |
| `GET /v1/member-quotas` | Site admins can read defaults and all member quotas. |
| `PUT /v1/member-quotas/default` | Site admins set `enabled`, `default_usd`, and `apply_to_existing`. Bulk updates affect only members and project leads. |
| `PATCH /v1/member-quotas/{member_id}` | Site admins can increase a quota, set its total, or remove the limit. Send `action`, `expected_limit_usd`, `amount_usd` when required, and an optional `note`. A mismatched previous total returns 409. |
| `GET /v1/member-quotas/{member_id}/log` | Site admins can review grants and adjustments, newest first. |

`POST /v1/invitations` and `POST /v1/members` accept `quota_usd` as an amount string or `"unlimited"`. Omit it to use the default. After exhaustion, new requests return HTTP 402 `MEMBER_QUOTA_EXHAUSTED`. Lists and details show `waiting_reason: "member_quota"` for tasks waiting for quota.

## Usage reconciliation

`GET /v1/stats/usage` groups usage by project permissions and UTC completion date. USD amounts use published text API rates before any site discount. Actual charges may differ. Use `days=1|7|30|0` (default 7, 0 for all dates) and optional `project`. `by=member` adds member statistics subject to the same permissions.

With `by=member`, the workbench can set `display_for` to the current member's email. Admins can specify the member they are viewing. The response adds `token_display` for visible projects, including running tasks. Task details and results expose the same breakdown in `token_usage.display`. Existing fields keep their meanings. For admin requests with `overview=true`, `token_display.today` includes today's running usage. `token_display.running` supplies increments for charts and rankings. Existing reports still count only finalized records.

When an admin requests all projects and regular public API keys have usage in the selected period, the response includes two additional fields.

- `api_daily` gives regular key token totals by UTC date. It covers the same dates as `daily` and uses 0 on empty days.
- `api_keys` groups today's usage by key name, for example `[{"name":"Customer support","tokens":3500}]`. Keys with the same name share a total. Disabled keys retain historical usage. If a name is unavailable, `name` is null.

`daily` includes only tasks and the built-in assistant. The overview adds `api_daily` by day, defaulting to 0. Requests for a specific project, restricted projects, or non-admin users omit both additional fields.

The overview uses `GET /v1/stats/usage?days=7&overview=true` with optional `project`. This compact response preserves daily series and key usage and adds `assist_today` (assistant tokens), `today_projects` (project, display name, and tokens), and `today_members` (member ID, name, and tokens). Only admins can see other members. Project and member totals cover tasks and the assistant only. The response omits amounts by default. Admins can send `X-AR-Usage-Detail: official` for today's USD breakdown at published rates. Mirror admins can still receive model permission alerts.

Each `projects[]` entry includes `reconciliation` for that project. The same field at the top level summarizes all visible projects.

| Field | Type | Description |
| --- | --- | --- |
| `accurate_usd` | number or null | Verified usage at official rates, including verified portions of partially rated tasks. |
| `estimated_usd` | number or null | Estimates based on related models, standard context tiers, or tokens without a breakdown. Excludes verified amounts. |
| `total_usd` | number or null | Sum of verified and estimated amounts. Returns a total if either exists, otherwise null. |
| `estimated_count` | integer | Distinct tasks with an estimated portion. |
| `unpriced_count` | integer | Distinct tasks with any unpriced portion. Excludes fully estimated or verified tasks. |
| `unpriced_reasons` | object | Maps reason codes to distinct task counts. Omits zero counts. |

Each amount is `null` without applicable records. Verified zero usage yields 0. Retries on other machines count each attempt separately. Each task counts once per reason, so reason counts can sum to more than `unpriced_count`. A task can include both estimates and unpriced portions. Tasks that never ran are excluded. Historical tasks missing usage or model data remain in the new statistics. Legacy fields `usd`, `budget_usd`, `budget`, and `missing` count gaps by execution segment and keep estimates separate from verified totals. The reconciliation page shows `reconciliation.total_usd` and lists estimates separately.

### Rates and estimates

The server prefers the official snapshot for the usage date. For missing historical rates, it can use the nearest official rate for the same model. Missing daily snapshots trigger background updates by provider. Requests to the same source are combined and rate limited, with backoff after failures. The server returns available estimates during updates. It recalculates historical gaps in batches at startup and after each update. Finalized verified amounts stay fixed.

- If the model has no rate, select the highest lower numeric version in the same family, then the lowest higher version. For example, `gpt-6.3-astra` can use the rates and tiers of `gpt-6.2-astra`. It cannot switch to `sol`.
- Each request selects a tier using input including cached tokens. Upper bounds are inclusive. Whole-turn usage cannot establish a long context tier. Unclear requests use the standard tier until verifiable details arrive.
- For a verified single-model total, tokens without a category or a dedicated write rate use the ordinary input rate as an estimate. Known output and cache reads use their respective rates. Raw usage stays intact. Unverified models and missing or conflicting usage remain listed by reason.

`price_info.as_of` and `price_info.sources` give the date and sources for verified amounts. `price_info.catalog` reports retrieval status. For same-family estimates, `price_info.estimated` is true, `price_info.priced_as` names the reference model (an array for multiple models), and `price_info.reason` is `missing_official_price`. `price_info.estimates[]` groups unique rate references. Each entry includes the requested `model`, reference `priced_as`, `reason="missing_official_price"`, actual rate date `as_of`, official link `source`, and `standard_tier` indicating an unknown context tier. New rates replace only the matching model estimate. Missing request details still require standard tier estimates.

If the entire family lacks rates, the admin response includes `price_alerts[]`. Each entry has `model`, `reason="no_series_price"`, and a distinct task `count` for the current project and date range. The field is absent without alerts. Use `unpriced_reason=no_rate` to list affected tasks.

### Usage alerts in the overview

For admins, `GET /v1/stats/usage?days=1` returns top-level `price_warnings[]` when alerts exist. Other users never see this field. Project permissions and `project` filter task counts and active models. The whole site shares the retrieval status of official pages.

| `reason` | Conditions and fields |
| --- | --- |
| `fallback_over_24h` | A `model` with usage has relied on a related `priced_as` model for over 24 hours. The timer starts at the first recorded estimate per model and survives UTC day changes, restarts, and refreshes. An official rate clears it. Standard tier estimates due only to missing request details never trigger it. |
| `consecutive_price_failures` | An official page failed to update at least twice in a row. `provider` names the vendor. `models` lists affected models. `failures` counts consecutive failures. `failure` reports the last cause, either `fetch` for retrieval or `parse` for parsing. Only actual attempts count. Success resets the count. |
| `missing_amount_over_5pct` | More than 5% of tasks completed successfully today in UTC have positive tokens but no positive verified or estimated amount. `missing` counts these tasks. `completed` counts today's successful tasks. Attempts are grouped by task. Exactly 5% does not trigger an alert. |

### List task IDs by reason

For example, request `GET /v1/stats/usage?days=7&project=demo&unpriced_reason=no_usage&unpriced_limit=100`. Supplying `unpriced_reason` adds a top-level `unpriced` object. It contains the selected `reason`, sorted unique `task_ids` in ascending order, and a `next_after` cursor. Pass a nonempty cursor unchanged as `unpriced_after`. Keep the project, date range, and reason fixed. A `null` cursor marks the last page. `unpriced_limit` defaults to 100 and accepts 1 to 500. An unknown reason, invalid page size, or cursor without a reason returns 400. Filtering task IDs leaves totals and counts unchanged.

| Reason | Meaning |
| --- | --- |
| `no_usage` | Missing usage details, such as cache write duration |
| `no_model` | Missing or conflicting model identity |
| `no_rate` | No applicable official rate |
| `no_context` | Insufficient evidence for the request tier |
| `usage_mismatch` | Counts differ across requests, turns, or historical records |
| `pending` | Waiting for rate data or calculation |
| `bad_time` | Unverified usage date |
| `evidence_conflict` | Evidence conflicts with a stored record |
| `unknown_adapter` | Unknown executor |
| `other` | Other error, such as an invalid amount format |

## Compute pool automations · /v1/automations

The server creates regular tasks on a **UTC** schedule, even when the IDE is offline. Each site stores its own schedules, settings, and runs. Standard submission, dispatch, quota, permission, and accounting rules apply. Lists and task details show `source="scheduled"`, `source_label="Scheduled"`, and the creator as submitter. The IDE uses `Authorization: Bearer <personal or IDE key>`. Console session writes require `X-AR-Session: 1`.

- Members can view and manage their own schedules. Project leads can view schedules in their projects. Admins can view all schedules. Only the creator can edit, pause, resume, run, or delete a schedule. Personal keys retain their project restrictions. Inbox sessions, executor credentials, and shared keys without an owner cannot manage schedules. The existing site setting controls task creation with site admin keys.
- Each schedule belongs to a specific site membership. Rejoining with the same email does not restore schedules. Schedules created with a key stay bound to it. Web sessions can sign out after creation. Each run rechecks membership, key validity, project permissions, and archive status. A failed check pauses the schedule without creating a task. Resuming binds the creator's current valid credentials and starts at the next future time. Missed runs during a pause are skipped.
- Each scheduled time runs at most once. After an outage, the server processes only the latest missed time and skips it if more than 24 hours old. It also skips runs while the previous task is queued or running. One-time schedules turn off after processing. Set a future time to enable them again. Run now works on paused schedules, checks permissions and overlap, and leaves the next scheduled run intact.
- Run history lasts 90 days from the actual trigger time. Visibility follows project permissions at that time. Deleting a schedule preserves tasks and unexpired history. A mirror reset changes only the visible history start date. It preserves schedules, limits, and overlap checks against the last task.

### Endpoints and MCP tools

Paths are relative to the site root. MCP uses the same request fields and maps path parameter `{id}` to `automation_id`. Creation returns 201. Other successful requests return 200. All times use UTC. Timestamps end in `Z`.

| HTTP endpoint | MCP tool | Request and response |
|---|---|---|
| `GET /v1/automations` | `list_automations` | Optional `project` filter. Returns an `automations` array and `max_enabled_per_user`. |
| `POST /v1/automations` | `create_automation` | Send the schedule fields. Returns the automation. |
| `GET /v1/automations/{id}` | `get_automation` | Returns the automation. |
| `PATCH /v1/automations/{id}` | `update_automation` | Send changed fields only. For MCP, wrap them in `changes`. Time rules are replaced in full. Returns the automation. |
| `POST /v1/automations/{id}/pause` | `pause_automation` | No body. Returns the paused automation. Submitted tasks continue. |
| `POST /v1/automations/{id}/resume` | `resume_automation` | No body. Checks permissions and limits. Returns the automation. |
| `POST /v1/automations/{id}/run` | `run_automation` | No body. Each call is a separate request. Returns a run record. Check `status` for submission. |
| `DELETE /v1/automations/{id}` | `delete_automation` | Returns `{"deleted":"a_…"}`. |
| `GET /v1/automations/{id}/runs` | `list_automation_runs` | Optional `limit` (1 to 200, default 50) and `offset` (starts at 0). Returns `runs`, newest trigger first, and a boolean `has_more`. |
| `GET /v1/settings/automations`, `PUT /v1/settings/automations` | None | Site admins only. Read or update `{"max_enabled_per_user":20}`. Accepts integers from 0 to 10000, default 20. Counts each member across projects and keys. Lowering the limit leaves active schedules enabled. |

### Create an automation

```http
POST /v1/automations
Content-Type: application/json
Authorization: Bearer <personal key>

{
  "name": "Check weekday builds",
  "project": "studio",
  "prompt": "Check the build logs. List failures and steps to reproduce them.",
  "task_type": "coding",
  "repo": null,
  "base_ref": null,
  "schedule": {"type": "weekdays", "time": "09:30"},
  "enabled": true
}
```

| Field | Type | Description |
|---|---|---|
| `name` | string | Required. 1 to 120 characters. Also used as the task title. |
| `project` | string | Required. A project ID or unique display name. Returns the stable project ID. |
| `prompt` | string | Required. Nonempty task instructions. |
| `task_type` | string or null | `coding`, `other`, `design`, or `video`. If null or omitted, the task endpoint classifies the task. |
| `repo`, `base_ref` | string or null | Repository and base branch. An empty string or null clears a value. At runtime, regular task rules apply current project defaults, such as a default repository for coding tasks. |
| `schedule` | object | Required. One of the six rules below. |
| `enabled` | boolean | Defaults to true. PATCH with false to pause or true to resume. |
| `id` | string | Read-only. Automation ID. |
| `owner_id`, `owner_name` | string | Read-only. Creator's site membership ID and name at creation. |
| `can_edit` | boolean | Read-only. Whether you created the automation. Running and enabling still require current permissions. |
| `next_run_at` | string or null | Read-only. Next scheduled time. Null when paused or after a one-time run. |
| `pause_reason`, `pause_reason_text` | string or null | Read-only. Automatic pause code and message. Null after a manual pause or normal completion. |
| `created_at`, `updated_at` | string | Read-only. Creation and last update times, including state changes from runs. |

### UTC schedule rules

| Type | Example schedule | Behavior |
|---|---|---|
| Once | `{"type":"once","at":"2030-02-28T12:30:00Z"}` | A future UTC time ending in Z. Seconds are optional and can include 1 to 6 fractional digits. |
| Hourly | `{"type":"hourly","minute":15}` | Runs at minute 15 each hour. minute accepts integers from 0 to 59 and defaults to 0. |
| Daily | `{"type":"daily","time":"09:30"}` | Use 24-hour HH:MM. |
| Weekdays | `{"type":"weekdays","time":"09:30"}` | Monday through Friday, including local holidays. |
| Weekly | `{"type":"weekly","weekday":7,"time":"09:30"}` | weekday runs from 1 (Monday) to 7 (Sunday). |
| Five-field cron | `{"type":"cron","expr":"0 9 * * MON-FRI"}` | Minute, hour, day of month, month, day of week. Sunday is 0 or 7. |

Time zone fields and offsets are invalid. Cron supports `*`, lists, ranges, and steps. Use three-letter English abbreviations for months and weekdays. When both day fields are restricted, either can match. When either starts with `*`, both must match. The server rejects impossible dates and schedules that run more than once per hour, such as `0 9 31 2 *` and `*/30 * * * *`.

### Run records and workbench alerts

| Field | Type | Description |
|---|---|---|
| `automation_id`, `project` | string | Automation ID and project at execution. |
| `trigger` | string | `scheduled` for regular or catch-up runs and `manual` for Run now. |
| `scheduled_at`, `triggered_at` | string | Scheduled time and actual server processing time. Equal for manual runs. |
| `task_id` | string or null | Task ID. Null if the server did not submit a task. |
| `status` | string | `submitted`, `skipped`, or `failed` (submission failed). |
| `reason`, `reason_text` | string or null | Code and message for a skip or failure. Skips use `PREVIOUS_ACTIVE` or `TOO_OLD`. Failures use the pause reason or task submission error code. |
| `task_status`, `task_error_code` | string or null | Current task state and error code. Use these fields to check execution after submission. |

`GET /v1/me/workbench` returns an `automation_alerts` array. Each entry includes `id`, `name`, `project`, `owner_id`, `owner_name`, `pause_reason`, `pause_reason_text`, and `updated_at`. Automatic pauses include `MEMBER_REMOVED` (member removed), `PROJECT_FORBIDDEN` (project access lost), `PROJECT_ARCHIVED` (archived project), and `KEY_INVALID` (invalid key). Admins see alerts for removed members and site keys. Use `X-AR-Lang` to read localized messages in `*_i18n` for languages other than Chinese.

Common errors include 403 `AUTOMATION_IDENTITY_REQUIRED` (personal identity required), 404 `AUTOMATION_NOT_FOUND` (missing or inaccessible), 409 `AUTOMATION_LIMIT` (includes the limit), 409 `AUTOMATION_CHANGED` (changed during safety checks, fetch again), and 422 `BAD_AUTOMATION` or `BAD_AUTOMATION_SCHEDULE` (invalid fields or time). Project and repository validation use the regular task error codes.
