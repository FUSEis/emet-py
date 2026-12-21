# Design

How `emet-sdk` turns an agent's OpenTelemetry spans into what Emet receives, and why it is built this way. The modules named below are in `src/emet_sdk/`.

## From spans to a turn

```
your app ── turn() ──┐
                     ▼
  TracerProvider ── EmetSpanProcessor ── finished turn ── Worker thread ── envelope ── batches ── Emet
       │             (_processor.py)                       (_worker.py)    (_envelope.py) (_transport.py)
       └── your other exporters, unchanged
```

1. **`turn()`** (`_turn.py`) puts the turn's values, the tenant, the conversation and the user, in a plain OpenTelemetry context key. A context key stays in the process; baggage would be forwarded to every downstream service.
2. **The processor** (`_processor.py`) is one more `SpanProcessor` on the app's provider. On each span's start it reads the context. Spans started outside a `turn()` are ignored, and the processor never writes anything onto a span, so other exporters see exactly what they saw before. `tests/test_single_pipeline.py` holds it to that: a FastAPI app calling Claude on Vertex AI, with an OTLP exporter of its own, exports the same spans with Emet as without. When `configure()` runs before the app has set its provider, the processor joins at the first `turn()`, since OpenTelemetry keeps the first global provider and would ignore the app's. An app that never sets the global provider passes its own as `configure(tracer_provider=...)`; the processor joins it at once and `tool_call()` gets its tracer from it.
3. **A turn is finished** once its `turn()` block has closed and every span started inside it has ended; a background span that outlives the block keeps the turn open. Live turns are capped in number (1000), size (2000 spans) and age (10 minutes), and a turn given up on is reported, not silently dropped.
4. **The worker** (`_worker.py`) builds and sends turns on one daemon thread, in order, so the app's request thread only hands the turn over. It restarts after a fork, which matters under servers that fork workers after import.

## From a turn to an envelope

`_envelope.py` maps the GenAI spans onto Emet's v1 envelope, following the OpenTelemetry GenAI semantic conventions.

- **Only GenAI spans are kept**: those with a `gen_ai.operation.name`. A kept span whose parent was dropped reattaches to its nearest kept ancestor.
- **The agent span becomes the turn.** When the top of the tree is a bare model or tool call, a synthetic turn span is added above it, so its content is kept. The turn runs from the first span's start to the last span's end.
- **A tool's result** is read from `gen_ai.tool.call.result`, or else from `anthropic.tool_result.content`, where Anthropic's tool runner records it as content blocks. The blocks are unwrapped to the tool's own value, as they are inside a message. A tool span with `anthropic.content.truncated` is sent with `is_truncated`, since its result may have lost blocks to the Anthropic SDK's content limit.
- **The final output** is the last model call that finished normally with text and no tool call. Normal is the provider's own word for it, such as `stop`, Gemini's `STOP` or Anthropic's `end_turn`, read from `gen_ai.response.finish_reasons`, then `anthropic.message.stop_reason`, then the output message. A call that records no reason counts as normal, and the decision reads the reason before masking.
- **Token counts are sent as Emet prices them.** The conventions count cached tokens inside `gen_ai.usage.input_tokens`, and the Anthropic SDK, Pydantic AI, Logfire and the OpenTelemetry instrumentations all record it that way. Emet adds cache reads and writes back to the input of a provider whose own API reports input without them: a provider name holding `anthropic`, `bedrock` or `amazon`, or exactly `aws` or `cursor`. For those the SDK sends input minus the cached tokens, and for every other provider, Claude on Vertex AI included, the total. An input count smaller than its own cached part was recorded without it and is read that way. One at least as large is read as holding it, since the numbers alone cannot tell the two apart, so a hand-written Anthropic or Bedrock span that copies the provider's own input count beside its cache counts is sent too low; add the cached tokens to the input count when you write such a span. Cache reads come from `gen_ai.usage.cache_read.input_tokens`, cache writes from `gen_ai.usage.cache_write.input_tokens`, each then from its older names (`gen_ai.usage.cache_creation.input_tokens`, the `cache_read_input_tokens` and `cache_creation_input_tokens` spellings, `gen_ai.usage.details.*`), and a count under several names is read once. The 1-hour part of an Anthropic cache write comes from `anthropic.usage.cache_creation.ephemeral_1h_input_tokens`.
- **The conversation id comes from `turn()`**, never from the spans: Pydantic AI generates a fresh one per run when the app passes none.
- **Identifiers** outside Emet's charset are sent as a readable prefix and a hash, so two distinct ids never collide.
- **Redaction** (`_redact.py`) removes secrets from every string the envelope carries and counts what it replaced. The customer's masking rules run only on the values the app supplied; `_envelope.py` walks each payload by its declared shape and hands the rules no field name, role, part type, finish reason or paired id.

The mapping is pinned by fixtures: spans recorded from real Pydantic AI runs and Anthropic SDK calls, one of them a tool runner turn, and the envelope each must build (`tests/fixtures/`). Emet keeps byte-identical copies of the Pydantic AI ones and posts them through its real endpoint, so a change to either side's reading of the format fails a test before it reaches a customer.

## Sending

`_transport.py` sends one turn at a time.

- **Batches** hold at most 200 spans or 4 MiB and never clip a span; a larger span travels alone. The turn span and `end: true` go only in the last batch, because Emet closes a trace as soon as its turn span arrives.
- **Order and the stop rule.** Batches go in order. The first one Emet does not accept stops the turn: sending the rest would only add to a trace Emet will close incomplete. A batch Emet calls `late` is recorded and the rest still go.
- **Retries.** One per batch, on a timeout, a server error, or a rate limit asking to wait 5 seconds or less, inside a 15-second budget per batch, so each batch reaches Emet before its 30-second idle close. Retrying is safe: Emet ignores spans it already stored.
- **Where it goes.** The `endpoint` argument, else `EMET_ENDPOINT`, else production, each checked by one function that `emet-cli check` also uses. Only `https://app.emet.so` or localhost, with the key as a bearer token and redirects refused, so the key cannot be carried anywhere else. Standard library HTTP only.

## The delivery result

`_delivery.py` gives every turn one result with a fixed set of keys: `sent`, `stopped` or `skipped`, the reason, the trace and conversation, counts, `no_evidence`, and the gaps Emet reported, named by tool. Every judgement in it comes from Emet's answers, so the SDK keeps no copy of Emet's rules; `no_evidence` is read from the last batch's answer, which counts the whole turn. It defines **captured**: sent whole, attributed to a Team, on time, with no gaps. Adding a key is not a `schema_version` bump, since readers use `.get`; removing, renaming or changing the meaning of one is. `emet-cli check --last` reads it from the file `write_delivery_file()` saves. The result never holds the key, the tenant, the user or any content.

## Reading a report back

`_report.py` asks Emet what it found in a turn the app sent: `GET /api/v1/traces/{trace}/report/`, with the same key.

- **The trace id comes from the send.** Emet names the trace in its answer to each batch. The SDK remembers it for the latest 1000 turns, keyed by the turn's id in the process, so `report(sent)` needs no lookup. A turn that was skipped or stopped before Emet named a trace answers `not_sent` with the delivery's reason. So does a turn the worker dropped, at a full queue or while the app exits, so the read does not wait out its budget for a send that will never happen.
- **An open block is tracked, not inferred.** Asking inside the `turn()` block answers `not_sent` at once. The SDK keeps the ids of the open blocks for this. The current context cannot tell: a task or thread started inside a block keeps its copy after the block has closed.
- **Emet sets the pace, the caller sets the budget.** A `202` carries `Retry-After`, and the SDK waits that long, at least one second, before it asks again. The clock starts when the app calls, before `areport()` hands work to a thread. Waiting for the turn to be sent counts against the same budget. It never starts a wait that would leave the next request less than one second, so no request runs past the timeout. The one exception is a call's first request with under a second left, a timeout of 0 included: it gets one second, since a request cannot run in none.
- **Retries.** One per read, on a timeout or a server error, as for a batch. A refused key and a rate limit end the call at once: asking again would not help the first and would deepen the second.
- **One loop, two ways to sleep.** The read is a generator that yields each wait. `report()` sleeps on the calling thread. `areport()` runs each request on a thread and awaits the wait, so the event loop is never blocked.
- **The document is not re-modelled.** `ReportResult.document` is the JSON object Emet returned, so a field Emet adds reaches the app without an SDK release. The one check is that a `200` holds a `report` with a `status`, of any value; anything else is `unavailable`, so a page from a proxy never reads as a clear turn. `flagged` is the one reading the SDK does for the app.
- **Never on the SDK's thread.** `report()` called from `on_delivery` returns at once, because waiting there would hold up every turn still to be sent.
- **Only a UUID reaches the URL.** The trace id is parsed before it is put in the path, whether the app passed it or Emet returned it.

## Choices we did not make

- **Stamping turn values onto spans or baggage.** Every other exporter in the app would receive the tenant and the user's email.
- **Framework callbacks.** One adapter per framework and version, where GenAI spans give one mapping for all of them.
- **Reading `.env` inside the SDK.** A library reaching into the filesystem for configuration surprises the app that owns it; the key comes from the environment, which the app controls.
- **A new transport such as OTLP.** Emet's JSON envelope needs no collector and no extra dependency.
