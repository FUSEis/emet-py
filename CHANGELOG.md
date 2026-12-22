# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.3.0] - 2026-12-22

### Added

- `configure(tracer_provider=...)` adds Emet to the `TracerProvider` you pass, for an app that keeps its provider out of the global slot and hands it to each library, such as `open_telemetry={"tracer_provider": provider}` on the Anthropic client. `tool_call()` records on that provider too, and the global one is left alone. Without the argument nothing changes.
- `hide=["system_prompt"]` withholds the system prompt text and sends only its hash.
- A model call whose content the Anthropic SDK truncated (`anthropic.content.truncated`), or that has an empty system prompt, sends no system prompt part, so the hash is never one of a cut or empty prompt.

### Changed

- An app with no `TracerProvider` of its own now gets one from Emet when the first `turn()` opens, not inside `configure()`. Until then the global provider is OpenTelemetry's proxy: it has no `add_span_processor`, and a span started before the first `turn()` is not recorded. That first turn is still sent whole. If your code relied on the provider `configure()` used to create, such as `trace.get_tracer_provider().add_span_processor(...)` after it, set your own `TracerProvider` before `configure()`.
- **Behaviour change on upgrade:** the system prompt is now sent as text in `system_instructions`, masked by the same rules as your other text, next to its SHA-256 hash. Before, only the hash was sent. With no `Redaction` configured, the prompt text leaves your process with only secret redaction applied. To keep sending only the hash, set `Redaction(hide=["system_prompt"])` or `EMET_HIDE_SYSTEM_PROMPT=true`.

### Fixed

- Cache writes reach Emet. The SDK reads `gen_ai.usage.cache_write.input_tokens`, the name the Anthropic SDK and the current conventions use, then the older `gen_ai.usage.cache_creation.input_tokens` and the names OpenLLMetry and Pydantic AI used before, and reads cache reads the same way. A count recorded under several names is sent once. Before, a Claude call's cache writes were left out and priced as plain input.
- Input tokens are sent as Emet prices them, so cached tokens are never counted twice. Instrumentations count cached tokens inside `gen_ai.usage.input_tokens`, while Emet adds them back for Anthropic and Bedrock, so for those providers the SDK now sends input without the cached tokens. Other providers, Claude on Vertex AI included, keep the total. A Pydantic AI or Anthropic SDK call that read from the cache was priced with those tokens twice. A span you write by hand must count cached tokens inside `gen_ai.usage.input_tokens` too, as the conventions say: for Anthropic and Bedrock, an input count copied from the provider's own usage, which leaves cached tokens out, is sent too low whenever it is at least as large as the cached tokens beside it.
- The 1-hour part of an Anthropic cache write is sent as `cache_write_1h_tokens`, so Emet prices it at its own rate.
- A value under a key such as `password` or `api_key` is redacted inside JSON sent as text, without a masking policy too. A tool result holding a list of rows, tool arguments, message text and a JSON string inside another JSON string used to be read for these keys only when `redaction` was set, and only a result that was one JSON object was caught without it. Text with no such key is sent as written, byte for byte.
- A number under a key such as `password` or `token` is redacted like a string, in objects and inside JSON sent as text. Only a non-empty string was replaced, so `{"pin_token": 481516}` was sent. A list or object under such a key is still read on rather than replaced, and a credential key inside it is caught.
- JSON text in which an object repeats a key no longer sends the earlier value unchecked. A JSON reader keeps the last value, so in `{"password": "hunter2", "password": ""}` only the empty string was checked and the text went out as written, with or without a masking policy. Such text is now always sent re-encoded from the value that was checked, which holds the last value of each key.
- A secret that a JSON escape hid from the patterns is redacted without a masking policy too. In JSON sent as text, `postgres:\/\/app:pw@host` kept its password and `API_KEY=\"...\"` kept its value, because the patterns ran on the text as written. They now also run on the decoded strings, and text that still holds a secret there is sent re-encoded with it redacted. Text whose secrets are all caught as written keeps its bytes around each redaction.
- JSON nested very deeply no longer stops the turn. Text such as a hundred thousand opening brackets raised `RecursionError` while the turn was built, so nothing was sent and the delivery result said `sdk_error`. JSON text nested more than 200 levels deep is now never decoded. Its size and SHA-256 digest take its place, with or without a masking policy, because no key rule can be applied inside it: in tool arguments, a tool result, a text or tool-call value inside a message, a retrieval or memory query, and retrieval documents or memory records sent as one JSON array. A message list or the tool definitions nested that deeply as a whole are left out of the span, as are documents or records that are not an array, and a system prompt that is such JSON has its text described the same way, next to its hash. The depth is counted across JSON strings held inside JSON strings. A structured value nested that deeply is cut off the same way, and `tool_call()` takes one without raising.
- JSON strings held inside JSON strings no longer stop the turn or exhaust memory. Each layer was read without counting toward the depth, so about 500 layers (1.2 MB) raised `RecursionError` on Python 3.10, and 30 layers around a redacted value (6 KB) were re-encoded with escapes doubling per layer, into gigabytes. JSON wrapped in up to seven JSON strings is now read, and JSON wrapped more deeply is replaced by its size and digest.
- Masking rules run only on what the app supplied, never on the envelope's own field names and fixed values. A `terms` entry such as "Content" or "Text", or a loose pattern such as `[a-z]+_[a-z]+`, used to rename `output_messages`, `content` or a part's `type`, and the turn silently lost its final answer. Roles, part types, finish reasons, the operation, the provider, the prompt hash, and the tool call and response ids, including a tool message's own `tool_call_id`, are now sent as recorded, so two calls never merge into one id. The ids of tool calls in OpenAI's older `tool_calls` message shape are kept the same way. The keys of your own JSON, such as a client name used as a key in a tool result, are still masked, and `fields` still replaces the value under a key it names. The counts in `emet.masking` cover the app's values only.
- A message whose `content` is a provider's list of typed blocks keeps the block types, their keys and the tool ids the same way, for the block types the README lists and the objects inside them. A block of another type is still masked as your data. A tool result that stays a list of text blocks, because it was recorded as a JSON string or a block carries a key of your own, keeps the blocks' `type` and `text` keys too, and `fields` naming `text` masks that text.
- A tool result the Anthropic SDK records inside the next model call, as a list of content blocks, is sent as the tool's own result: the text of its text blocks, or the object when that text is JSON. It used to be sent as JSON inside a JSON string, so its text arrived escaped. An image or document block is sent as a descriptor, never its bytes, a search result as its title, source and text, and a block's `cache_control` and `citations` are left out. Masking rules see the text itself. `fields` masks the whole result under `response`, and a rule naming `text` still masks the text of each text block, as one naming `title`, `source` or `content` still masks that part of a search result. A list your own tool returned is sent as before, including rows that carry a `type` of your own, and so is every result Pydantic AI records, which is what the tool returned and never a provider's blocks.
- A tool result that stays a list or an object no longer carries a file's bytes: inside an image or document block with inline data, the data is replaced by the same descriptor of type, size and digest, and the rest of the block and every other row are sent as they were. Those bytes used to be sent.
- The results of tools that Anthropic's tool runner (`client.beta.messages.tool_runner`) runs are read. The runner records a result on its tool span under `anthropic.tool_result.content`, which the SDK did not read, so those tool spans reached Emet with arguments and no result, and the turn had no evidence. The result is now sent as the tool's own result, unwrapped from its content blocks like the one inside the next model call, and masked and hidden like any tool result: `hide=["tool_results"]`, `EMET_HIDE_TOOL_RESULTS`, `hide_tools`, `terms`, `patterns` and `fields` all apply, and `fields` naming `result` masks it whole. `gen_ai.tool.call.result` wins when a span carries both. The Anthropic SDK records content only when the client's `content_mode` is `content`, and drops whole blocks from the end of a result that exceeds its content limit. The SDK sends what was recorded and marks that tool span `is_truncated`, so Emet treats the result as incomplete; a result cut to nothing is not sent.
- Values nested in tuples, as OpenTelemetry 1.45 and later hand them over, are masked like lists. They were sent unmasked.
- Message content recorded as nested structured values (google-genai and other OpenTelemetry GenAI instrumentations) is read like its JSON string form, so the answer text and the final output are no longer lost.
- `configure()` called before the app sets its `TracerProvider` no longer takes the provider's place. It used to create one at once, so OpenTelemetry ignored the app's own and the app's other exporters received nothing. Emet now joins the provider the app has set by the first `turn()`, and creates one only when there is still none then. A process forked during that first turn still runs its own turns.

## [0.2.0] - 2026-12-18

### Added

- `configure(dry_run=True)` builds and masks every turn, then keeps it in the process. Nothing is sent and no key is needed, and the delivery result says `dry_run`.
- `configure(on_payload=...)` receives a copy of each turn exactly as it leaves the process, after every masking rule, for review or an audit copy. `write_payload_file(path)` saves the latest one, and `emet-cli payload` prints it.
- The delivery result counts what each masking rule replaced in the turn, under `masking`.
- The README says what each masking rule costs in checking.
- `emet_sdk.tool_call(name, arguments, call_id=...)` records a tool your own code runs, so Emet can check answers against its result. Call `result()` on what the block gives you; an exception marks the call failed and is raised as usual. The README lists what makes a turn checkable: the rows the answer quotes, sent as tool results or retrieved documents, one conversation per Application.

### Fixed

- A turn's final answer is picked by whether the model ended normally in its own provider's words. The SDK reads the finish reason from `gen_ai.response.finish_reasons`, then from `anthropic.message.stop_reason`, where the Anthropic SDK records it, then from the output message, and counts `stop`, `end_turn` and `stop_sequence` as normal, in any case. A Claude answer cut off at `max_tokens`, refused or paused is no longer sent as the final answer, so Emet reports the turn incomplete instead of checking part of an answer as if it were whole. Claude answers keep their final answer once the Anthropic SDK fills `gen_ai.response.finish_reasons`.
- A streamed OpenAI answer cut off at the token limit is no longer sent as the final answer either: the reason is read from its output message, since OpenAI's instrumentation leaves the span attribute out of a stream.
- A call is final only when every finish reason it recorded is a normal end, so a response with one output cut off at the token limit is never sent as the final answer.
- Anthropic spans carry their finish reason, such as `end_turn` or `max_tokens`. A finish reason sent as one string rather than a list is read whole, and an empty one counts as none.
- A masking rule that rewrites a finish reason, such as a client alias "Stop", no longer keeps every answer from being final. The reason is still sent masked.

## [0.1.4] - 2026-12-16

### Added

- `configure(redaction=emet_sdk.Redaction(...))` masks your own data inside your process before a turn is sent: `hide` withholds tool arguments, tool results, retrieval documents, the user's messages or the user; `hide_tools` withholds every call to named tools; `terms` gives each client a stable placeholder keyed with your secret; `patterns`, `pii` and `fields` mask by regular expression, the built-in email pattern or JSON key; and `mask` runs your own function last. A turn whose `mask` function fails is skipped as `mask_failed`, never sent unmasked. The rules also run on the conversation id, the session id and the resource, a hidden tool's error message is hidden on the spans it passes through, a masked id keeps a keyed hash so conversations never merge, a single string where a list belongs raises at startup, and an unknown hiding variable or one that is not true or false turns Emet off. A hidden message keeps only each part's type, so `input_text`, file, image and URL parts and `function` role text are withheld too, a hidden tool's `tool_call_response` part is hidden by the message's call id too, and no rule rewrites a `[HIDDEN:...]`, `[REDACTED:...]` or `[MASKED:...]` marker or a placeholder another rule wrote, so a term such as "tool" leaves `[HIDDEN:tool_result]` whole; a pattern that runs into a marker takes the marker with it. A pattern named after a built-in rule raises at startup.
- The `EMET_HIDE_*` variables add hiding without a code change, and `EMET_REDACTION_KEY` holds the key for `terms`.
- A turn sent with `redaction` carries `emet.masking`: which rules ran and how often, never what they matched, and whether a `mask` function ran. It never pushes the turn past Emet's 16 KiB attribute limit: past 4 KiB, your pattern names are counted together as `pattern`. With no `redaction`, what is sent is unchanged.
- `report()` and `areport()` read Emet's report on a turn back into your app. Keep what the block gives you, `with emet_sdk.turn(...) as sent`, and call `emet_sdk.report(sent, timeout=30)` once the block has closed, or pass the `trace` of a delivery result. The call waits as long as Emet asks between reads and stops at your timeout. A timeout of 0 never waits, so use it with a trace id and give a turn you just sent a few seconds.
- The result is a `ReportResult`. `flagged` says whether Emet disputed a claim, and `document` is the report as Emet returned it: the answer, its status, and every claim with its verdict and where it sits in the answer. Without a report, `status` says why: `not_ready`, `not_assessed`, `failed`, `not_found`, `refused`, `rate_limited`, `not_sent` or `unavailable`.
- Reading a report never raises into your app. A network or server error is a result like any other.
- Delivery results carry `no_evidence`, as Emet reports it: true when the turn's conversation has no tool result or retrieved document, so Emet cannot check its answers. The SDK logs it with the turn's other problems, and `emet-cli check --last` names both fixes. `captured()` is unchanged. An Emet that does not report it leaves it false.
- The README shows how to send context that lives in the prompt as a retrieval span.

### Fixed

- A span opened inside `turn()` before the agent, such as a retrieval span, no longer takes the agent's place as the turn: the agent span stays the root, with its `session.id`.
- `turn()` accepts an integer or UUID `tenant_ref`, `conversation_id` or `user`, in its type hints and at runtime. 0.1.3 treated any value that was not a string as empty and skipped the turn, so an app passing `thread.id` from its database sent nothing.
- Any other type, such as a whole model object, `True`, bytes or an integer past Python's digit limit, still counts as missing: the turn is skipped as `missing_turn_value` and never sent under a made-up id. A `user` of another type is left out, and the turn is still sent.
- An `IntEnum` id is sent as its number, on every Python version.

## [0.1.3] - 2026-11-10

### Fixed

- `configure()` works after `logfire.configure()`. It raised `TypeError` because Logfire's tracer provider wraps the OpenTelemetry SDK's without subclassing it. Any provider with `add_span_processor` is now accepted.
- A provider that cannot take a span processor turns Emet off with one log line, instead of raising at startup.
- `turn()` no longer raises on an empty or non-string value. The agent runs as usual and an empty `tenant_ref` or `conversation_id` is reported as skipped, with the reason `missing_turn_value`.
- `emet-cli check --last` names streaming as a cause when a turn had no spans.

### Changed

- The README shows how to stream inside `turn()` and when the delivery file is written, and its links work on PyPI.

## [0.1.2] - 2026-11-04

### Added

- `EMET_ENDPOINT`: when `configure()` gets no endpoint, the SDK sends to the localhost address in this variable, or to production when it is unset. A value outside production and localhost turns Emet off with one log line that does not repeat the value.
- The SDK logs one warning at startup when it sends anywhere but production, naming what set the endpoint.
- `emet-cli login --endpoint http://localhost:8000` saves `EMET_ENDPOINT` next to the key, so an app tested against Emet on your machine sends there with no code change. Logging in to production removes it.
- `emet-cli check` says where the app sends its turns, using the SDK's own rules; flags a key that came from a different Emet, including an endpoint passed to `emet_sdk.configure()`, with the exact command to fix it; flags an endpoint the SDK would refuse; and flags an app whose `emet-sdk` is too old to read `EMET_ENDPOINT`.

### Changed

- When the key came from Emet on your machine, a refused key's fix gives the `login --endpoint` command and says that a key works only on the Emet that issued it.
- `emet-cli login` to production says when it removes `EMET_ENDPOINT`.

## [0.1.1] - 2026-10-30

The first release of `emet-cli`, versioned together with `emet-sdk` from now on.

### Added

- `emet-cli login` saves the Emet key to the app's `.env` from a hidden prompt, after checking it with Emet without sending a trace. It runs only in a terminal, so a coding agent cannot run it for you, and it records only the key's public prefix elsewhere.
- `emet-cli init` installs the matching `emet-sdk` with the app's package manager and reports, as JSON for a coding agent, where the agent runs, whether the app loads `.env`, and what to wire. It edits no code.
- `emet-cli check` reports what is set up without sending anything; `--last` says whether the last turn was captured, and the fix if not.
- `cli/AGENT_SETUP.md`, the prompt that walks a coding agent through the setup.
- An example FastAPI agent on Pydantic AI to try the setup on, in `examples/fastapi-pydantic-ai`.

### Changed

- The delivery result names tools in its gap lists (`get_spend`), not their spans (`execute_tool get_spend`).
- The README is rewritten for a public reader, with a design document in `DESIGN.md`.

## [0.1.0] - 2026-10-30

The first release.

### Added

- `emet_sdk.turn()` marks one turn of an agent, as a context manager or a decorator, with the Team's External ID, the app's conversation id and the user. The values travel in OpenTelemetry context, never in baggage.
- `emet_sdk.configure()` adds the Emet span processor to the app's `TracerProvider`, creating one when the app has none. It never replaces the provider or changes sampling.
- The processor collects the spans started inside each `turn()` block without writing anything onto them, and finishes the turn once the block has closed and every one of its spans has ended. Turns are capped in number, size and age.
- Each finished turn is built into Emet's v1 envelope from its GenAI spans, following Emet's OpenTelemetry mapping: the agent span becomes the turn, model and tool calls keep their payloads, and the last model call that answered in text is the final output. Spans without a GenAI operation are left out, and framework attributes such as Pydantic AI's message dump are dropped.
- The conversation id comes from `turn()`, never from the spans, and an id Emet would refuse is sent as a readable prefix and a hash.
- Each turn is sent to `https://app.emet.so` on a background thread, in batches of at most 200 spans or 4 MiB that never clip a span, with the turn span and `end` in the last batch. Batches go in order and the first one Emet does not accept stops the turn. A batch is retried once on a timeout, a server error or a short rate limit, inside a 15-second budget.
- `configure()` reads the key from `EMET_APPLICATION_KEY`, logs "Emet is off" once when it is missing, and takes `service_name`, `on_delivery` and a localhost `endpoint` for testing.
- The delivery result reports each turn as `sent`, `stopped` or `skipped` with its reason; `write_delivery_file()` saves it atomically for `emet-cli check --last`. A log line names the outcome on the first turn and whenever it changes.
- `flush()` waits for finished turns to be sent, and runs for up to 5 seconds at exit.
- Secrets are redacted from every string, the Emet key included, the system prompt is sent as a SHA-256 hash, inline files and images are replaced by their type, size and digest, and a failed call sends its error message without the stack trace.

[Unreleased]: https://github.com/FUSEis/emet-py/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/FUSEis/emet-py/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/FUSEis/emet-py/compare/v0.1.4...v0.2.0
[0.1.4]: https://github.com/FUSEis/emet-py/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/FUSEis/emet-py/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/FUSEis/emet-py/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/FUSEis/emet-py/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/FUSEis/emet-py/releases/tag/v0.1.0
