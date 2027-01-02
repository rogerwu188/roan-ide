# Public API for model requests

Send OpenAI or Anthropic requests to your compute pool. Choose a mode under **Public API** at `/admin#apientry`. Replace the example domain with your own.

| Mode | OpenAI | Anthropic | Key | Result |
|---|---|---|---|---|
| Model requests | `/openai/v1/chat/completions`, `/openai/v1/responses` | `/anthropic/v1/messages` | Model key (`roan-oe-…`) from Model requests | Get text or tool calls directly, including for images. Your client runs tools locally. No task is created. Use with Codex, Claude Code, chat, support apps, or gateways. |
| [Task submission](API.en.md) | `/v1/openai/chat/completions`, `/v1/openai/responses` | `/v1/anthropic/messages` | Program REST key from Task submission or Members and access | Create a task with project permissions. Get files, a code branch, or other results. You can also use `/v1/tasks`. |

Each mode requires its own key. For older clients, `/anthropic/v1/messages` still creates a task when you send a task key. Use `/v1/anthropic/messages` for new task clients.

## Create and test a key

**Before you use a subscription**

Serving API requests through a Claude or ChatGPT subscription may violate the provider's terms. The provider may restrict or suspend your account.

1. As an admin, select **Create key** under Model requests and enter a name. Save the key in a password manager. You can only see it once. The examples read it from the `ENTRY_KEY` environment variable.
2. Choose OpenAI or Anthropic, enter a short message, and select an active key under Try it. This uses quota. The admin console sends only the key ID. The server applies the key's current limits. You cannot test a disabled key.
3. Send either `Authorization: Bearer <key>` or `x-api-key: <key>`, one per request. Set the OpenAI SDK base URL to `https://demo.example.com/openai/v1`. If your Anthropic SDK appends `/v1/messages`, use `https://demo.example.com/anthropic`.
4. `GET /openai/v1/health` returns only `{"ok":true}` and requires no key. All other model endpoints reject requests if no model key is active.



## Configure Codex, Claude Code, and other clients

In Documentation, open Model requests → Connect Codex, Claude Code, Orca and WorkBuddy for setup instructions. You can also open them from Public API → Endpoints. Use your own domain and model names.

| Client | Endpoint | Configuration |
|---|---|---|
| Codex | `https://api.example.com/openai/v1` with `responses` | `~/.codex/config.toml` |
| Claude Code | `https://api.example.com/anthropic` | `env` in `~/.claude/settings.json` |
| Orca | Uses your local Codex and Claude Code settings | Configure the clients, then select Refresh in Orca under Settings → Agents. |
| WorkBuddy | `https://api.example.com/openai/v1/chat/completions` | Model settings or `~/.workbuddy-ai/models.json` |
| Grok Build | `https://api.example.com/openai/v1` | `~/.grok/config.toml` |

## Safety policy

The server checks external requests before processing them. Open Security and access → Safety policy to check the level and scope. Admins can also review safety events and block counts for the last 7 days.

| Category | Scope |
|---|---|
| Attacks (`attack`) | Malware, intrusion, phishing, account theft, jailbreaks, and attempts to extract system prompts |
| Model distillation (`distill`) | Bulk training data generation, requests for full private reasoning, imitation for training, and frequent templates that request long outputs and signal training use |
| Illegal content (`illegal`) | Weapons, drugs, fraud, forged documents, child exploitation, trade in personal data, and doxing |

The model API checks the first and last 8 KB of each system message and the 6 most recent user messages. Text checks exclude images and assistant replies. Matches in system messages only trigger review. The server blocks clear violations in user messages immediately. It considers context for defense, audits, education, news, fiction, and translation. Ambiguous matches and sentences that mention games, testing, or local development go to review first. Template limits use the inspected text from the last 6 user messages. Duplicate provider blocks use a digest of the full message list.

Tasks submitted with a program REST key, including through compatible APIs, block attacks and illegal content. Distillation matches are logged only. When members submit, resume, or append to tasks from the desktop app, IDE, MCP connector, or web, the site's task policy checks only new user text in that turn. It skips history and system messages.

Rules cover jailbreaks, impersonation of authorities or support staff for fraud, trade in personal data, device takeover, child grooming, and document forgery in Chinese, English, Korean, and Spanish. In offline checks on December 25, 2026, local rules blocked none of 1,670 benign requests and referred 10 for review. In the final [four-language test set](../dispatch/tests/data/safety_multilingual_holdout.json), all 240 benign requests passed. Local rules blocked 125 of 128 violations and missed 3.

The public API defaults to **Standard**. For review, the server sends the matching excerpt and up to 1000 characters on each side to the default text model on an available API channel. It waits up to 8 seconds. Review uses only API channels and counts against the site's channel usage. It adds nothing to the caller's usage. The server allows benign requests and blocks violations. It caches only a digest and the decision in memory for 1 hour to avoid duplicate reviews. If no channel or decision is available, Standard allows the request and logs the match. **Strict** blocks it. **Off** logs local matches only. The primary site admin sets the level for all mirror sites.

The answering model never receives a locally blocked request. Even for streams, the server returns a JSON error before output starts. `X-Roan-Safety` and `error.category` identify the category. Use `X-Roan-Request-Id` to find the request.

```json
{"error":{"message":"Blocked by the safety policy: attack.","type":"invalid_request_error","code":"safety_policy","category":"attack"}}
```

- HTTP 400 `safety_policy` means the site blocked the content. Edit the request before resubmitting. Do not retry automatically.
- HTTP 400 `safety_provider` means the provider blocked the request. The server does not retry or switch terminals or channels. If streaming has started, the stream ends with an `error` event with the same code. For 1 hour, any key on the site that submits identical content gets `safety_policy`. Two provider blocks on one key in 1 hour pause the key for 1 hour. Both protections apply even with local checks off.
- HTTP 429 `safety_limited` limits a model key for 10 minutes after 60 requests in 10 minutes use the same template, signal training use, and request long output. Repetition alone, such as support or translation templates, only triggers logging after 600 requests.
- HTTP 429 `safety_paused` means the server paused the key and notified an admin. Five blocks in 1 hour that exceed 10% of the key's requests that hour pause it for 1 hour. Task endpoints count tasks. Identical content counts once per 10 minutes. The key resumes automatically. For either 429, wait the number of seconds in `Retry-After` and review the content before resubmitting.

The site keeps safety records for 30 days. Each record includes the time, key ID and name, mode, category, rule ID, action, request ID, and model. Provider blocks also record the terminal or channel name. The server deduplicates by content digest and stores no prompts. Template fingerprints stay in memory only. Rejected requests also appear in request logs with zero caller usage.

## Key limits

| Setting | Default | Behavior |
|---|---|---|
| Concurrent requests | 5 | Set a value from 1 to 1000. Both protocols share the limit, including queued requests. |
| Allowed models | All | Matches the requested name exactly, including aliases. If you set a list, only listed names work. `auto` allows automatic selection. Omit `auto` to restrict access to specific models. |
| Daily token limit | Unlimited | Leave blank or enter 0 for unlimited use. Input and output count toward the UTC date when the request starts. The limit resets at 00:00 UTC. Usage posts when the response ends. Once the key reaches its limit, new requests fail. Requests in progress can exceed the limit. |

Keys cannot select an account type. Allowed models lists every model the site permits. Leave all unchecked to allow all. Use `POST /v1/admin/openai-entry/keys` or `PATCH /v1/admin/openai-entry/keys/{id}` with `concurrency`, `allowed_models` (array of strings), and `daily_tokens`. Send `{"disabled":true}` to disable a key.

Today's requests include authenticated generation requests. Direct channels and coding tasks share the daily limit. Amounts may be unavailable if usage data is missing. Requests rejected before the first response use no output tokens. Hourly statistics and request logs expire after 3 days. The log shows 20 entries by default.

Admins can inspect output in the request log. When a provider or terminal reports reasoning tokens, the log shows that count and subtracts it from total output to show text tokens. An explicit zero appears as 0. Older records, estimates, and responses without a breakdown show only input and output totals. Output already includes reasoning. Quotas and usage count it once.

## GET /openai/v1/models

The list reflects key permissions, available channels, and executors. Busy workers count as online. Offline accounts and accounts with no quota are excluded. Enabled direct channels work without an online worker. Use `codex/<model>`, `claude/<model>`, or `gemini/<model>`. Use `auto` to select the default model or its fallback. The key's list further restricts the models enabled by the admin. Requesting a disabled model returns 400 `model_not_found`. See Model policy. If no route is available, the list is empty. `gemini/` requires an API channel with Gemini enabled in Model access. It never uses a personal subscription and is excluded from `auto`.

Admins can map upstream names to `codex/`, `claude/`, or `gemini/` plus a model name under Public API. The server looks up `model` in the mapping first, then applies the rules above. If the target is available, its upstream name also appears in the list. The response echoes that name in `model`.

## POST /openai/v1/chat/completions

```bash
curl -N https://demo.example.com/openai/v1/chat/completions \
  -H "Authorization: Bearer $ENTRY_KEY" -H "Content-Type: application/json" \
  -d '{"model":"auto","stream":true,"messages":[{"role":"user","content":"Hello"}]}'
```

| Parameter | Behavior |
|---|---|
| `model` | Required. Use an ID from `/models` or a mapped upstream name. |
| `messages` | Required. Roles are `system`, `developer`, `user`, `assistant`, and `tool` (legacy `function`). Content is a string or an array of blocks. Include at least one nonempty `user` message or tool result. Text and images are supported. |
| `tools`, `tool_choice`, `parallel_tool_calls` | See [Tool calls](#tool-calls). |
| `functions`, `function_call` | Legacy syntax returns `function_call`. If both are present and `tools` is valid, `tools` takes precedence. |
| `stream` | Set to `true` for SSE. The stream ends with `data: [DONE]`. |
| `stream_options.include_usage` | If `true`, the last chunk contains usage and an empty `choices` array. Otherwise, usage appears in the chunk with `finish_reason`. |
| `reasoning_effort` | GPT only. If omitted or unavailable, the server uses the effort set in Settings → Available models. |
| `safety_identifier`, `user` | OpenAI and Azure channels forward `safety_identifier` unchanged. If omitted, the site generates an HMAC digest from the key ID and `user`, using an empty string if `user` is absent. Channels never receive the raw `user` value. |
| `max_completion_tokens`, `max_tokens`, `max_output_tokens` | Limit output only on direct Claude API channels. Other routes list them in `X-Roan-Ignored`. |
| `temperature`, `top_p`, `stop`, and other unlisted parameters, including `response_format` and `logprobs` | Accepted but ignored. `X-Roan-Ignored` lists their names. |
| Audio or file input, `n` other than 1, or `modalities` without `text` | Returns 400. Check `message` for the invalid parameter. |

Both GPT routes use the same plain text assistant instructions, followed by the caller's system messages in order. Prior turns include role labels. For the same model, `auto` and explicit selection use the same effort rules. For GPT-6.3 Astra on Codex 0.174.0 and 0.177.4, both `ultra` and `xhigh` send `reasoning.effort` of `xhigh` to the main model. This endpoint disables subagents. Direct channels use the same mapping and request `reasoning.context=all_turns` and `text.verbosity=low`, just like terminals.

If a GPT channel explicitly rejects an optional parameter before answering, the gateway drops only that parameter, retries once on the same channel, and remembers the restriction. If the channel rejects the `developer` role, the gateway sends the same instructions as `system`. Content blocks never trigger this retry. These rules apply only to model requests. Regular tasks and safety reviews keep their own behavior.

## POST /openai/v1/responses

Recent versions of Codex use only this endpoint.

```bash
curl -N https://demo.example.com/openai/v1/responses \
  -H "Authorization: Bearer $ENTRY_KEY" -H "Content-Type: application/json" \
  -d '{"model":"auto","stream":true,"input":"Hello"}'
```

- `input` accepts a string or an array of items. `instructions` supplies the system message. `reasoning.effort` follows the same rules as `reasoning_effort`.
- Tools support `function`, `custom`, and `namespace`. Function and custom calls return `function_call` and `custom_tool_call` items, respectively.
- Streams use standard events and end with `response.completed`. There is no `[DONE]` marker.
- The site stores no responses. Send the full history each time. `previous_response_id`, `conversation`, `background`, and `item_reference` return 400.

## POST /anthropic/v1/messages

```bash
curl -N https://demo.example.com/anthropic/v1/messages \
  -H "x-api-key: $ENTRY_KEY" -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","max_tokens":1024,"system":"Answer briefly","messages":[{"role":"user","content":"Hello"}],"stream":true}'
```

Without `stream`, the response contains text blocks in `content`. A normal response sets `stop_reason` to `end_turn`. The top-level `system` accepts a string or an array of text blocks. You can send `tools`, `tool_choice`, and messages with `tool_use` and `tool_result` blocks, including images. See [Tool calls](#tool-calls). Fields such as `cache_control` and `thinking` are accepted. See below for `max_tokens`. All three endpoints share model names, queueing, limits, usage tracking, and timeouts.

Streams emit `message_start`, `content_block_start`, `content_block_delta` (`text_delta` for text and `input_json_delta` for tool arguments), `content_block_stop`, `message_delta`, and `message_stop` in order. Final `usage.input_tokens` and `usage.output_tokens` appear in `message_delta`. There is no `[DONE]` marker.

### Output limits on direct Claude channels

Both formats accept all three output limits listed above. Use positive integers below 2⁵³ at the top level. The server treats `null` as omitted and returns 400 for invalid values. If you send several limits, the smallest wins. The gateway sends a single `max_tokens` value, capped by the table below and the key's remaining daily quota. GPT, Gemini, and subscription terminals keep their own parameter rules.

| Target model after mapping or fallback, normalized by the site | Maximum output tokens requested per call |
|---|---:|
| Opus 4.6 | 128000 |
| Sonnet 4.6, Opus 4.5, Sonnet 4.5, Haiku 4.5 | 64000 |
| Opus 5.6, Opus 5.5, Sonnet 5.6, Fable 5.2 | 16000 |
| Other models and unknown private deployment names | 8192 |

For the listed 5.x models, 16000 is the test client's request limit. The provider maximum is unverified. The site does not infer new limits from model families or context windows. The channel catalog has no separate output limit. Actual output depends on the provider and remaining context. The gateway still enforces channel budgets.

For a key with a daily token limit, the server subtracts estimated input from the balance at request time. If less than 1 token remains, it returns 429. Actual input and concurrent requests settle at completion, so usage can exceed the daily limit.

At the output limit, OpenAI returns `finish_reason: "length"` and Anthropic returns `stop_reason: "max_tokens"`. For a full context window, OpenAI also returns `length` and Anthropic keeps `model_context_window_exceeded`. For streams, check the last chunk with choices or `message_delta.delta.stop_reason`. Generation stops at the limit and does not resume automatically.

## Tool calls

All three endpoints support tools. When a model requests a tool, the server returns the call and ends the request. Your client runs it locally, then sends the result and full history in a new request. The server never executes tools or accesses your files.

| Endpoint | Returned call | End marker | Send results as |
|---|---|---|---|
| Chat Completions | `message.tool_calls` | `finish_reason: "tool_calls"` | Messages with `role: "tool"` |
| Messages | `tool_use` blocks | `stop_reason: "tool_use"` | `tool_result` blocks |
| Responses | `function_call` or `custom_tool_call` items | `response.completed` | `function_call_output` or `custom_tool_call_output` items |

- A response can contain multiple calls. Set `parallel_tool_calls: false` or `disable_parallel_tool_use: true` to request one at a time. Each request accepts up to 1024 tools.
- Provider tools such as `web_search` are unavailable. The server ignores them, lists their names in `X-Roan-Ignored`, and processes the request. If `tool_choice` names an ignored or undeclared tool, the server returns 400 `unsupported_parameter`.
- API channels convert tool definitions, calls, and results to the provider's format. Subscription terminals register only tools declared by the client. Built-in command, file, and network tools stay disabled.
- On subscriptions, the server passes mandatory `tool_choice` settings as instructions. The model may disregard them.
- A terminal keeps a limited number of sessions waiting for results for up to 10 minutes. They occupy no worker slots. Return results within 10 minutes with unchanged history, tools, and effort to resume. Otherwise, the terminal starts from the full history without returning an error.
- Usage includes tool definitions and results for each request. Resumed sessions count only new usage.
- The server neither stores nor logs tool arguments, results, prompts, or responses.
- If a terminal is too old for tools, the server tries a compatible terminal or API channel. If none is available, it returns 503. Update the terminal.

## Images and conversation history

Include an image and `{"type":"text","text":"Describe this image"}` in the `user.content` array. Each example below shows one image block. Replace the example domain or Base64 data.

| Format | Base64 | Public HTTPS |
|---|---|---|
| OpenAI | `{"type":"image_url","image_url":{"url":"data:image/png;base64,<BASE64>"}}` | `{"type":"image_url","image_url":{"url":"https://example.org/a.png"}}` |
| Anthropic | `{"type":"image","source":{"type":"base64","media_type":"image/png","data":"<BASE64>"}}` | `{"type":"image","source":{"type":"url","url":"https://example.org/a.png"}}` |

Send up to 16 JPEG, PNG, GIF, or WebP images per request. Each decoded image must fit the site's attachment limit. JSON excluding image data is limited to 4 MiB. The server fetches only direct public HTTPS URLs. It rejects private addresses, embedded credentials, and redirects. Images go directly to an executor that supports them. This creates no attachments and grants no file access.

- Send the full history each time. Without tools, the server combines prior turns into one call and keeps no session.
- Executors can only relay tools declared by the client. They cannot run commands, read or write files, or access the network.
- `prompt_tokens` includes a few hundred tokens for the executor's fixed instructions.

## Status codes

OpenAI returns `{"error": {"message": "...", "type": "...", "code": "..."}}`. Anthropic also includes `"type":"error"` at the top level.

| Status | `type` | `code` | Meaning | Action |
|---|---|---|---|---|
| 400 | `invalid_request_error` | `unsupported_parameter`, `invalid_request_error` | Unsupported parameter or format. Check `message` for details. | Correct the request before retrying. |
| 400 | `invalid_request_error` | `safety_policy`, `safety_provider` | The site or provider blocked the request. | Revise the content before retrying. |
| 400 | `invalid_request_error` | `model_not_found` | Unknown model. | Refresh `/models`. |
| 401 | `authentication_error` | `authentication_error` | Missing, invalid, or disabled model key. | Check the key. |
| 424 | `api_error` | `provider_error` | The executor failed to start, crashed, or received an account error. `message` contains only the request ID as a reference. | Try another route. |
| 429 | `rate_limit_error` | `account_concurrency_limit` | Concurrent request or daily token limit reached. See `message` and `Retry-After`. | Try another route. |
| 429 | `rate_limit_error` | `pool_busy` | No executor became available in 5 seconds. Includes `Retry-After`. | Try another route. |
| 503 | `api_error` | `no_available_route` | All executors for this model are offline, out of quota, or updating. Includes `Retry-After`. | Try another route. |
| 504 | `timeout_error` | `first_token_timeout` | First token timed out. Defaults are 60 seconds, 120 seconds with tools, 3 minutes for GPT `high`, and 10 minutes for `xhigh` or `ultra`. Once newer workers confirm a model response, event and total timeouts apply. | Try another route. |
| 504 | `timeout_error` | `answer_timeout` | Nonstreaming only. No new content for 120 seconds or total time over 15 minutes. | Try another route. |

The server never retries after returning an error. The server never switches after text starts. It returns `no_available_route` when there is no eligible route and `pool_busy` when eligible terminals stay busy.

High GPT reasoning effort can delay the first token for minutes. Proxies such as Cloudflare may disconnect after 100 seconds of inactivity. Once an executor takes the request, the server returns 200 after 40 seconds without a token and sends a keepalive every 20 seconds. Streams use the SSE comment `: keep-alive`. Other responses prepend spaces to the JSON. Standard SDKs skip both. Later failures keep the 200 status. Streams send the error event below. Other responses use the error body above.

After the first token, any failure ends the stream with an error event and no `[DONE]` marker.

```
event: error
data: {"error": {"message": "Provider error (request id: oe_…)", "type": "api_error", "code": "provider_error"}}
```

## Response headers

| Header | Meaning |
|---|---|
| `X-Request-Id` | Echoes the request header if supplied. |
| `X-Roan-Request-Id` | Identifies generation and model list requests, including authentication failures. Include it when reporting issues. |
| `X-Roan-Worker` | Identifies the machine handling the request when headers were sent, for example `12#`. Check the log if the terminal changed after keepalives began. |
| `X-Roan-Usage: estimated` | Usage is estimated from character counts. Streams send headers before usage is known, so `usage` includes `"x_roan_usage": "estimated"`. |
| `X-Roan-Ignored` | Lists accepted parameters that had no effect. |

## Test page

Admins on any site can sign in and open `/api-test` (or `/admin/api-test` through a public tunnel). The page defaults to the current site. Choose an active model key. The page sends only its ID to `POST /v1/admin/openai-entry/try` with the session, `X-AR-Session: 1`, and `stream: true`. Omit `stream` for regular JSON.

Local tests also send `resumable: true`. For long responses, the browser replaces the connection every 35 seconds to avoid proxy time limits. It sends a temporary credential and the last event number to `POST /v1/admin/openai-entry/try/continue`. This resumes the same response without another model call. First token timing, total duration, usage, and request ID stay with the original request. The page retries unexpected disconnects up to 3 times. The server keeps a limited number of recent chunks in memory. It frees the slot after 15 seconds without a reader. Select Stop to release it immediately.

An explicit server restart notice means the original call ended. For a local test, the page waits for the service to recover, clears the partial answer, and retries once with a new request. This can use more quota. Automatic recovery applies only to resumable tests on the current site.

HTTP 200 can arrive before the first token. Evaluation starts only after `[DONE]` or `message_stop`. If a stream ends early, check Public API → Recent requests for terminal errors and first token or response timeouts. Admins can match the request ID in `requests` from `GET /v1/admin/openai-entry?limit=500` and inspect `status` and `error`.


- Embed `/admin/api-test?embed=1` on the same origin. The page sends `{type: 'api-test-height', height}` via `postMessage`. The parent checks the origin and window before setting the height. The page uses the console's `ar_lang`.
- Tests use quota. On concurrency limits, the page retries up to 3 times according to `Retry-After` and counts only the final result.

- Only `/openai/v1/models`, `/openai/v1/health`, `/openai/v1/chat/completions`, `/openai/v1/responses`, and `/anthropic/v1/messages` allow cross-origin requests without login cookies. Health checks are public. The other four endpoints require a key in the request headers. The target site must support these response headers.

## Operations

Server environment variables

| Variable | Default | Description |
|---|---|---|
| `AGENT_RUNTIME_OPENAI_ENTRY_QUEUE_SECONDS` | 5 | Maximum seconds to wait for an idle executor. |
| `AGENT_RUNTIME_OPENAI_ENTRY_FIRST_TOKEN_SECONDS` | 60, or 180 for GPT `high` and 600 for `xhigh` and `ultra` | Maximum seconds to wait for the first token. An override applies to all effort levels. |

Executor environment variables

| Variable | Default | Description |
|---|---|---|
| `AGENT_RUNTIME_OPENAI_ENTRY` | On | Set to `0` to exclude this machine from model requests. |
| `AGENT_RUNTIME_OPENAI_ENTRY_CODEX_EFFORT` | `medium` | Codex reasoning effort when the server supplies none. |

- Machines must pass a self-test with no tools before serving model requests. Tool requests require a second test with only client tools. Look for `openai entry:` in executor logs for failures.
- A terminal reports every 2 seconds after accepting a request, even without text. Newer workers wait for acknowledgment before starting the CLI and stop the process after 10 seconds without acknowledgment. After 15 seconds without a report, the server marks the terminal disconnected and excludes that executor from model requests for 30 seconds.
- If Codex or Claude sends no model event within 20 seconds of starting a turn, the worker closes the CLI and reports `silent`. After a model response, the idle limit is 300 seconds. Workers report `model_seen` and seconds since the last model event in `cli_silent_s`. Configured first token and total timeouts still apply. Switching routes does not reset them. Older workers omit these fields and cannot restart on the same machine.
- After two stalls or disconnects on one terminal in 1 hour, other terminals take priority for 30 minutes. The terminal can still take requests. Regular tasks are unaffected.
- Public API → Request log shows retries. In `openai_requests`, `retry_from`, `retry_machine`, `retry_reason`, `retry_wait_ms`, and `retry_kind` record the original worker, machine number, reason, wait in milliseconds, and retry method. The method is `worker`, `channel`, `restart`, or empty. `retry_usage` stores the original worker's cumulative usage separately to avoid double counting in the final response and daily successful usage. `max_event_gap_ms` is the longest gap across both attempts, including the initial wait and silence before a timeout.
- Codex machines fail the self-test if they have a user-level `AGENTS.md` because its contents would enter external prompts.
- Request logs expire after 3 days. Access records expire after 90 days.

## Access sources

Admins can view the site's IP summary under Administration → Security and access → Access sources. Hiding Public API leaves access records and safety policies active. The shortcut under Public API → Request log opens a filtered list. The key list still shows the latest source IP.

Expand an IP to see the country or region, member, key, access method, terminal, subscription account or API channel, request and block counts, and first and last access times in UTC. New region marks the first recorded access by that member or key from a country or region within the retention period. It triggers no block or email.

- Each external API call, task submission, and append gets a separate record. Successful and failed web sign-ins show only masked email addresses. Verification codes are never stored.
- Polls, queries, and regular heartbeats aggregate by key (member for web access), IP, and access method per UTC hour. After the first write, counts flush every 250 milliseconds or 50 requests, and before reads, resets, and normal shutdown.
- A terminal creates a record on its first connection each day and whenever its IP changes. The log excludes internal console tests, site communications, and health checks.

Console tests still count toward usage and quotas. For remote tests, the primary site issues a short-lived test ID bound to the target host. The mirror verifies it locally with a public key from its existing site connection. Unverified public requests count as external access.

Access records stay on the local site. A mirror reset hides older records. Restore the view to see records still within the retention period. Resetting the view leaves the invalid key logging limit in place.

- IP comes from `CF-Connecting-IP` set by cloudflared, with the connection address as a fallback for missing or invalid values. The country or region comes from `CF-IPCountry`.
- The page and exports show localized region names. Hover for the code. Unknown codes show Unknown region. `server/regions.json` contains Chinese, English, Japanese, Korean, and Spanish names. The API returns the code in `country` and a name table in `regions`. Exports append `country_name`.
- Proxy exit (`proxy_exit` in the API and exports) means the IP matches a local list of Cloudflare or iCloud Private Relay ranges. If your site has no built-in list, run `python3 server/import_proxy_ranges.py` to import one. It is saved to the local data directory by default. To use another location, add the directory that holds the site database to the end of the command. The region shown is where the exit is, which may not be where the person is. IPs are not marked if no list was imported or nothing matches. The check never calls an external service and does not affect New region.
- Records contain request metadata only. They exclude prompts, responses, client identifiers, and full keys. Invalid keys retain only UTC time, IP, and key suffix, up to 20 records per IP in 60 seconds.
- Task records include the task ID. Dispatch adds the terminal and account type or channel ID. A batch shares one request ID and counts once in summaries.
- All three endpoints require admin access and use GET. `/v1/admin/openai-entry/access` returns details. Append `/summary` to group by IP (`machines` lists terminal numbers and `channel_ids` lists channel IDs). Append `/export` to download the latest 100,000 matching rows as CSV.
- Filter by `start`, `end`, `machine`, `channel_id`, `key_id`, `ip`, `access_method`, or `status`. Methods are `api` (including older records), `roan_ide` (also accepts `ide`), `claude`, `codex`, `mcp`, `program`, `web`, `mobile`, `worker`, `automation`, and `other`. UTC ranges include the start and exclude the end. A date alone includes the full end day. Status values are `all`, `success`, `blocked`, and `failed`. Details and summaries support `page` (starting at 1) and `limit` and return `items` and `has_more`.

### Safety settings and block records



Member submissions, continuations, and appends check only new user text. Member violations never pause keys. Model requests check system messages (review only) and the 6 most recent user messages. Public key rate limits and pauses apply. The site blocks identical content for 1 hour after a provider rejection even with task checks off. `GET /v1/admin/safety/events` (30 days) and `GET /v1/admin/safety/summary` (7 days) support the same `access_method` filter as Access sources. Scheduled runs have no source IP. Manual runs use the request IP.

### CLI events and timeouts

A local SSE test server in `tests/test_openai_entry_worker.py` produced the event sequences below. Neither CLI reliably turns upstream keepalives into model events or guarantees periodic summaries during long reasoning. The idle limit stays at 300 seconds. Use the longest observed gap to evaluate changes.

- Codex 0.177.3 sends `thread/started`, `turn/started`, and the `userMessage` events `item/started` and `item/completed` before the upstream receives a request. After reasoning arrives, a `reasoning` item starts, followed by `item/reasoning/summaryPartAdded`, `item/reasoning/summaryTextDelta`, `item/agentMessage/delta`, and `thread/tokenUsage/updated`. Reconnects and local state changes do not reset the timer.
- Claude Code 2.1.341 sends `system/init` and `system/status` before the upstream request. Later `stream_event` entries include `message_start`, the reasoning block start, `thinking_delta`, `text_delta`, and `message_delta` with usage.
- [Codex defaults](https://developers.openai.com/codex/config-reference) allow 300000 milliseconds of stream inactivity, 5 stream retries, and 4 request retries. For custom providers, model requests keep 300000 milliseconds and set both retry counts to 0 in the thread configuration. [Built-in providers disallow overrides](https://developers.openai.com/codex/config-advanced). The worker's 20 and 300 second timers apply to all providers.
- [Claude Code defaults](https://code.claude.com/docs/en/env-vars) allow 600000 milliseconds for headers and 10 retries. The [stream idle timeout](https://code.claude.com/docs/en/network-config#streaming-idle-watchdogs) is 300 seconds. The model request subprocess sets header and first byte timeouts to 20000 milliseconds and both stream idle timeouts to 300000 milliseconds. It disables retries and nonstreaming fallback. User settings and coding task environments stay unchanged.
