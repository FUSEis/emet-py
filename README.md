# Emet SDK for Python

[![PyPI](https://img.shields.io/pypi/v/emet-sdk)](https://pypi.org/project/emet-sdk/)
[![Python](https://img.shields.io/pypi/pyversions/emet-sdk)](https://pypi.org/project/emet-sdk/)
[![CI](https://github.com/FUSEis/emet-py/actions/workflows/ci.yml/badge.svg)](https://github.com/FUSEis/emet-py/actions/workflows/ci.yml)
[![License](https://img.shields.io/pypi/l/emet-sdk)](https://github.com/FUSEis/emet-py/blob/main/LICENSE)

[Emet](https://emet.so) checks the claims an AI agent makes against the evidence behind them: the tool results and data the agent actually received. `emet-sdk` sends your agent's turns to Emet from the OpenTelemetry GenAI spans your framework already emits. There is no second instrumentation to maintain.

> Early release. The API may change before 1.0; every change is in the [changelog](https://github.com/FUSEis/emet-py/blob/main/CHANGELOG.md).

## Quick start

You need an Emet account, a key for a development Application, and the External ID of the Team your users belong to.

```sh
uv add emet-sdk  # or: pip install emet-sdk
```

```python
import emet_sdk
from pydantic_ai import Agent

# Once, at startup, after your own tracing setup (such as logfire.configure())
emet_sdk.configure(
    service_name="support-agent",
    on_delivery=emet_sdk.write_delivery_file(".emet/last-delivery.json"),
)
Agent.instrument_all()


@app.post("/chat")
async def chat(body: ChatIn, user=Depends(current_user)):
    # Take these from your server's own auth and storage, never from the request body
    thread = await threads.get_for_user(user, body.thread_id)
    with emet_sdk.turn(tenant_ref=user.team_external_id, conversation_id=thread.id, user=user.email):
        result = await agent.run(body.message)
    return result.output
```

Set `EMET_APPLICATION_KEY` in the app's environment. In production that is your host's secret settings; locally, load your `.env` the way your app already does, for example with `uvicorn --env-file .env` or `python-dotenv`. Without the key, the app logs "Emet is off" once and runs as before.

`write_delivery_file` saves each turn's result for `emet-cli check --last`, and writes only when its folder exists. `emet-cli login` creates `.emet/` and adds it to `.gitignore`; if you are not using the CLI, run `mkdir .emet` locally and ignore it yourself. A deployed app without the folder writes nothing.

### Streaming

Spans are collected only while `turn()` is open, and a streaming response runs after your route returns. Open `turn()` inside the generator:

```python
@app.post("/chat/stream")
async def chat_stream(body: ChatIn, user=Depends(current_user)):
    thread = await threads.get_for_user(user, body.thread_id)

    async def answer():
        with emet_sdk.turn(tenant_ref=user.team_external_id, conversation_id=thread.id, user=user.email):
            async with agent.run_stream(body.message) as result:
                async for text in result.stream_text(delta=True):
                    yield text

    return StreamingResponse(answer())
```

### Send context from the prompt as evidence

Emet checks an answer against the tool results and retrieved documents in its conversation, never against the prompt. When a conversation has none, Emet still takes the turn but cannot check it: the delivery result has `no_evidence` set and the SDK logs a warning.

What makes a turn checkable:

- **Send the data the answer quotes.** Emet can only verify a figure it can find. Send the rows a query returned, not a summary of them or a profile of their columns: an answer that cites one ad's 1,417 clicks needs that ad's row.
- **Send it as a tool result or a retrieved document.** Context pasted into the prompt is never evidence, and a model's own messages are not either.
- **Keep each result to what the agent read.** Cut very large results to the rows the agent saw, and say how many were left out.
- **Keep one conversation in one Application.** Emet keeps a conversation's evidence within the Application that sent it. If several agents answer in the same conversation, send them with the same key, or give each agent its own evidence.

Tools that a framework instrumented, such as Pydantic AI's, already send their results. So do the tools Anthropic's tool runner (`client.beta.messages.tool_runner`) runs, when the client records content (`content_mode` set to `content`): the SDK reads each result from the runner's tool span, and marks it truncated when the Anthropic SDK cut it to its content limit. A tool your own code runs, such as in a loop you write around `messages.create`, has no tool span and needs `tool_call()` around it, inside `turn()`. Pass the model's tool call id so Emet can pair the call with the model's request for it:

```python
with emet_sdk.turn(tenant_ref=user.team_external_id, conversation_id=thread.id, user=user.email):
    for use in response.content:
        if use.type == "tool_use":
            with emet_sdk.tool_call(use.name, use.input, call_id=use.id) as call:
                rows = run_query(**use.input)
                call.result(rows)
```

`result()` takes a string as written and anything else as JSON. An exception inside the block marks the call failed, so it is not counted as evidence, and is raised as usual. Your masking rules apply to the call; `hide_tools` withholds it, and then the claims that rest on it cannot be checked.

If the context sits in the prompt instead, send that context as a retrieval span inside `turn()`:

```python
import json
from opentelemetry import trace

tracer = trace.get_tracer("my-app")

with emet_sdk.turn(tenant_ref=user.team_external_id, conversation_id=thread.id, user=user.email):
    with tracer.start_as_current_span(
        "retrieval",
        attributes={
            "gen_ai.operation.name": "retrieval",
            "gen_ai.retrieval.documents": json.dumps([{"id": "policy-12", "content": policy_text}]),
        },
    ):
        pass
    result = await agent.run(body.message)
```

The span carries the documents and needs no body. They are sent as text and your masking rules apply to them; `hide=["retrieval_documents"]` withholds them, and then the turn cannot be checked either.

### Read the report back

Emet checks each turn after it arrives. To act on the result in your app, keep what `turn()` gives you and ask for the report once the block has closed:

```python
with emet_sdk.turn(tenant_ref=user.team_external_id, conversation_id=thread.id, user=user.email) as sent:
    result = await agent.run(body.message)

report = await emet_sdk.areport(sent, timeout=30)  # emet_sdk.report(...) in sync code
if report.flagged:
    logger.warning("Emet flagged a turn: trace %s", report.trace)
    return HELD_REPLY  # or show the answer with its disputed claims marked
return result.output
```

The call waits until the turn is sent, then asks Emet, waiting as long as Emet says between asks. It stops at `timeout` seconds and starts no request after that. A request that starts with less than a second left is given one second, so a call can return up to a second late. It never raises: every outcome, a network error included, is a result with a `status`.

`timeout=0` never waits. The turn is sent on the SDK's own thread, so right after the block closes the call answers `not_ready` with the reason `still_sending`, without asking Emet. Give the call a timeout of a few seconds there, and keep `timeout=0` for a trace id, where it asks once.

| `status` | Meaning |
| --- | --- |
| `ready` | The report is in `document`. |
| `not_ready` | Emet had not finished within your timeout. Ask again later with `report.trace`. With the reason `still_sending` the turn had not been sent yet and there is no trace: ask again with what `turn()` gave you. |
| `not_assessed` | Emet does not check this Application's turns automatically. |
| `failed` | The check ended in error. |
| `not_found` | Emet has no such trace, or this key may not read it. |
| `refused` | Emet refused the key. |
| `rate_limited` | The Application is over its limit of report reads. |
| `not_sent` | The turn did not reach Emet, so there is nothing to ask about. `reason` says why, such as `no_spans`, `queue_full` or `emet_off`. |
| `unavailable` | Emet could not be reached or answered with an error. `reason` is `timeout`, `unreachable`, `server_error` or `unexpected_response`. |

`report.flagged` is true only for a finished report in which Emet disputed a claim. `report.document` is the report exactly as Emet returned it:

```python
document = report.document
if document and document["answer"]["text"] is not None:
    answer = document["answer"]["text"]
    for claim in document["claims"]:
        if claim["verdict"] == "disputed":
            passages = [answer[r["start"] : r["end"]] for r in claim["ranges"] if r["kind"] == "passage"]
            print(passages, claim["reason"], claim["correction"])
```

- `document["report"]["status"]` is `flagged`, `clarified`, `clear`, `unchecked`, or `nothing` when the answer stated no claims to check. `status_text` is the label to show.
- Each claim has a `verdict` (`verified`, `imprecise`, `disputed` or `unchecked`), a `reason` under a disputed claim, a `clarification` under an imprecise one, and a `correction` once Emet has verified one.
- `ranges` are offsets into `answer["text"]`, which Python slices directly. A `passage` is where the claim is stated and a `figure` is the number inside it. `answer["text"]` is null, and `ranges` empty, when the stored answer no longer matches the one Emet checked.
- Every text in the document is untrusted plain text: your user's answer, and reasons a model wrote after reading tool results. Escape it, and never render it as HTML or Markdown.
- The document has a `version`, and Emet may add fields to it. Read the fields you need and ignore the rest.

To read a report later, from a job or another request, store the `trace` of the turn's delivery result and pass it instead: `emet_sdk.report(trace, timeout=0)`. `on_delivery` runs on the SDK's own thread, so hand the id on from there; a `report()` called inside it returns `unavailable` at once.

[`emet-cli`](https://github.com/FUSEis/emet-py/blob/main/cli/README.md) can do this setup with your coding agent, and tells you whether a turn reached Emet whole.

### Claude on Vertex AI, with one OpenTelemetry pipeline

The Anthropic SDK writes a span for each request on its own, so there is nothing to add to your Claude calls. Your app keeps one tracing pipeline: its exporters, such as an OTLP backend, and Emet receive the same spans, plus one `execute_tool` span for each `tool_call()` you add. [examples/fastapi-claude-vertex](https://github.com/FUSEis/emet-py/tree/main/examples/fastapi-claude-vertex) runs this offline.

```python
import emet_sdk
from anthropic.lib.vertex import AsyncAnthropicVertex
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_ON, ParentBased

# 1. Your own provider and exporters
provider = TracerProvider(sampler=ParentBased(ALWAYS_ON))
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))  # reads OTEL_EXPORTER_OTLP_ENDPOINT
trace.set_tracer_provider(provider)

# 2. Emet joins that provider
emet_sdk.configure(service_name="orchestrator")

# 3. Claude records the content of each call; it uses the global provider
claude = AsyncAnthropicVertex(
    project_id="my-project", region="global", open_telemetry={"traces": {"content_mode": "content"}}
)

thread = claude.with_options(open_telemetry={**claude.open_telemetry, "conversation_id": thread_id})
```

- **Set up the provider first, then `configure()`.** OpenTelemetry keeps the first provider set and only logs a warning for a later one. `configure()` adds Emet to your provider, and does not claim the global slot, so your exporters keep working. If your app sets its provider after the first `turn()`, Emet has already created one and yours is ignored.
- **Keep every agent trace sampled.** The default sampler, `ParentBased(ALWAYS_ON)`, samples every new trace. A ratio sampler such as `traceidratio` drops whole turns for every exporter, Emet included, and so does a caller's `traceparent` that is marked not sampled. A turn with no spans is skipped as `no_spans`.
- **Set `content_mode` to `"content"` in code.** The default, `metadata_only`, leaves the prompt and the answer out of the spans, so Emet has nothing to check. Passing any `open_telemetry` option makes the client ignore every `ANTHROPIC_OPEN_TELEMETRY*` environment variable, so put the whole setting in the option. The Anthropic client and `tool_call()` use the global provider. If your app keeps its provider out of the global slot, pass it to both: `emet_sdk.configure(tracer_provider=provider)` and `open_telemetry={"tracer_provider": provider, ...}`.
- **Trace each call once.** If a library such as OpenLLMetry or the OpenTelemetry GenAI instrumentation also traces the Anthropic SDK, each call becomes two spans and your backend counts its tokens twice. Turn one off: `open_telemetry=False` on the client, or `OTEL_PYTHON_DISABLED_INSTRUMENTATIONS=anthropic` for the instrumentation. Emet reads the SDK's span, so keep that one.
- **Group calls with `conversation_id`.** It lands in `gen_ai.conversation.id` for your other tools, in both content modes, so never put personal data in it. `with_options()` replaces the whole option, so spread `client.open_telemetry` as above. Emet takes its conversation from `turn()`.
- **Wrap your own tools in `tool_call()`.** The Anthropic SDK records a tool span only for `client.beta.messages.tool_runner`. A tool you run in your own loop sends no result, and without a result Emet has no evidence. See the example's `/chat` route.
- **Your other tools see the content unmasked.** Masking and the hashed system prompt apply to what Emet sends, not to the spans your other exporters receive. Mask there too, or leave `content_mode` off for them.

## How it works

- **Adds, never replaces.** `configure()` adds one span processor to your app's `TracerProvider`. Called before your app has set one, it joins the provider your app has set by the first `turn()`, and creates one only when there is still none then; until that turn there is no provider, so a span started earlier is not recorded. Logfire, Datadog or any other exporter keeps receiving the same spans, with the same sampling.
- **Opt in per turn.** Only spans that start inside `turn()` are sent. Other agents, HTTP calls and database queries are not.
- **Nothing written onto your spans.** The tenant, conversation and user stay inside the SDK. They never reach your other exporters, and never travel to downstream services as baggage.
- **Never in your way.** Turns are built and sent on a background thread, and nothing that goes wrong while tracing or sending raises into your app.

[DESIGN.md](https://github.com/FUSEis/emet-py/blob/main/DESIGN.md) has the details: how a turn is collected, built into Emet's envelope, split and sent.

## What is sent, and what never leaves

Emet needs the content of a turn to check it: the user's question, each model call's messages, and each tool call's arguments and result. Before anything leaves the process:

- **Secrets are redacted** from every string: keys and tokens of common providers (OpenAI, Anthropic, AWS, GitHub, GitLab, Slack, Stripe, Google, npm), bearer tokens, JWTs, passwords in URLs, assignments such as `DB_PASSWORD=...`, a string or number under a key such as `password` or `api_key`, and your Emet key itself. A list or object under such a key is not replaced whole: it is read on, and a credential key inside it is caught. Redaction is best effort; tell us about a pattern it misses.
- **The system prompt** travels as text that goes through the same masking as your other text, next to its SHA-256 hash. If masking fails the turn is skipped, so the prompt is never sent unmasked. `hide=["system_prompt"]` keeps the text back and sends only the hash. No system prompt part is sent, neither text nor hash, when the prompt is empty or the provider's SDK truncated the recorded content. Context you send as a retrieval span is sent as text.
- **Images and files** sent inline are replaced by their type, size and digest.
- **JSON sent as text**, such as a tool result that holds a list of rows, is read, so a value under a key such as `password` is redacted inside it too. The secret patterns run on its decoded strings as well, so an escape such as `\/` or `\"` does not hide a secret from them. JSON text in which an object repeats a key is sent re-encoded with the last value of that key only, the one a JSON reader keeps, so an earlier value is never sent unchecked.
- **JSON nested more than 200 levels deep** is not read, because no key inside it can be checked. Its size and SHA-256 digest take its place in tool arguments, a tool result, a text or tool-call value inside a message, a retrieval or memory query, and retrieval documents or memory records sent as one JSON array. A message list or the tool definitions nested that deeply as a whole are left out of the span, and so are documents or records that are not an array. A system prompt that is such JSON has its text described the same way, next to its hash. JSON wrapped in up to seven JSON strings is read, and JSON wrapped more deeply is described the same way.
- **Errors** carry their message, never the stack trace.
- **Span attributes** are limited to an allowlist of GenAI fields; framework dumps such as Pydantic AI's message history are dropped.

The user you pass to `turn()`, usually their email, is stored on the trace so Emet can show usage per person.

### Masking your own data before it is sent

When your agent handles data that must not leave your infrastructure, such as client names or customer records, pass `redaction` to `configure()`. Every rule runs inside your process, on the SDK's thread, before anything is sent.

```python
emet_sdk.configure(
    redaction=emet_sdk.Redaction(
        hide=["tool_results"],  # withhold whole categories
        hide_tools=["crm_lookup"],  # or every call to one tool
        terms={
            "acme": ["Acme", "Acme Corp"],  # each client, with its aliases
            "globex": ["Globex", "Globex Inc"],
        },
        patterns={"client_id": r"CL-\d{6}"},  # your own regular expressions
        pii=["email"],  # built-in patterns
        fields=["account_number"],  # JSON keys whose values are always masked
        mask=my_mask,  # your own function, run last
    ),
)
```

- **`hide`** withholds `tool_arguments`, `tool_results`, `retrieval_documents`, `user_messages` (what the user typed), `user` (the user passed to `turn()`) or `system_prompt` (the text of the system prompt; its hash is still sent). Each value becomes a placeholder such as `[HIDDEN:tool_result]`, in the tool's own span and in every copy inside the model's messages, so the turn shows the evidence was withheld on purpose. A hidden tool's error message is replaced by `[HIDDEN:tool_error]`, because it often quotes the arguments, and hiding `user_messages` also hides a retrieval or memory query. Documents your app pastes into the prompt itself are part of the model's messages, so `retrieval_documents` reaches only the copy you send as a retrieval span: use `terms`, `patterns` or `pii` for the rest. Claims that rest on hidden evidence cannot be checked.
- **`hide_tools`** does the same for every call to the tools you name, and leaves other tools alone.
- **`terms`** gives each client its own stable placeholder, such as `Client_3f9a02c1d4e5`, so Emet can still tell when an answer gives one client's number to another. Matching ignores case, and an alias without accents also matches the accented spelling (`Nestle` matches `Nestlé`, but an alias `Rosé` leaves the word `rose` alone). A name is a whole word: `Acmeco` is left alone, while `acme_spend`, `Acme2026`, `acme-prod`, `ops@acme.example` and `Acme/Globex` have each name replaced and the rest kept. The words of an alias may be joined by spaces, `-`, `_`, `.` or `%20` within one token, never across a sentence break. Placeholders are keyed with a secret of at least 32 bytes, passed as `key=` or set in `EMET_REDACTION_KEY`, so they stay the same across turns and processes. Keep the key secret: with a short client list, anyone holding it could test guesses. `redaction.reveal(text)` puts the real names back into text that comes from Emet, such as a report's answer.
- **`patterns`** and **`pii`** replace matches with `[REDACTED:<name>]`. A match that runs into a marker another rule wrote takes the marker with it, and a match inside a marker is left alone. `pii` has one built-in pattern, `email`. Phone numbers, card numbers and people's names take too many forms for one pattern to catch them without also masking metrics and ids: match your own formats with `patterns`, or call a detector such as [Presidio](https://github.com/microsoft/presidio) from `mask`. Numbers stored as JSON numbers are masked only when the rules replace every digit.
- **`fields`** masks the value under each named key, whatever it holds, including inside a tool result sent as a JSON string. Rules run on the decoded JSON, and an escape such as `\n` in other text counts as a word break, so escapes do not hide a name from them.
- **`mask`** receives the turn after every other rule and returns what may be sent. If it raises, or returns something other than the turn, the turn is skipped as `mask_failed` and never sent unmasked.

The rules run on what your app supplied: message text, tool arguments and results, documents, memory records, tool definitions, names and the keys of your own JSON. They never run on what the envelope itself is made of: its field names (`output_messages`, `parts`, `content`), roles, part types, the types and keys of the content blocks it knows from Anthropic and OpenAI, finish reasons, the operation, the provider, and the tool call and response ids Emet pairs evidence on. A client called "Content" or a loose pattern therefore masks your text and leaves the turn readable. The known blocks are text, images, documents, thinking, search results, tool use and tool results, web search, audio, files and refusals, with the objects inside them such as `image_url` and `cache_control`. A block of any other type is treated as your data, so the rules can rewrite its type and keys. `fields` still replaces the value under a key such as `content` when you name it, and keeps the key.

Numbers, dates and metric names are left alone, because Emet checks them. The same rules also run on the conversation id, the session id and the resource, such as `service_name`; a masked id gets a keyed hash of the real one, so two conversations never merge into one; the `tenant_ref` is sent as given, because Emet matches it to a Team. The agent's answer goes through `terms`, `patterns`, `pii` and `fields`, but is never hidden: it is what Emet checks. Each turn tells Emet which rules ran and how often, and how many of the `hide_tools` it called (`emet.masking`), never what they matched. Past 4 KiB, your pattern names are counted together as `pattern`, so the turn stays within Emet's limits; for the same reason a pattern cannot be named after a built-in rule (`pattern`, `term`, `secret`, `field`, `secret_field`, `email`) or start with `hidden:`, which the hiding counts use.

### See what leaves before anything is sent

`dry_run=True` builds and masks every turn as usual, then keeps it in the process: nothing is sent, and no key is needed. `on_payload` receives a copy of each turn exactly as it would leave, after every rule and before it is split into batches, so a security reviewer can read the bytes before turning sending on, or keep an audit copy once it is on.

```python
emet_sdk.configure(
    redaction=redaction,
    dry_run=True,
    on_payload=emet_sdk.write_payload_file(".emet/last-payload.json"),
)
```

`uvx emet-cli payload` prints the last one. The file holds the turn's content after masking, so keep it out of git; `emet-cli init` already ignores `.emet/`. Each delivery result also counts what every rule replaced in that turn, under `masking`, such as `{"term": 4, "email": 1}`.

### What masking costs

Emet checks an answer against the evidence the agent saw, so every rule trades some checking for privacy:

- **Hidden tool results and retrieval documents** cannot be checked against. Claims that rest on them are reported as unverifiable with the reason `evidence_withheld`, never as fabricated.
- **Hiding `user_messages`** weakens the check that the answer fits what was asked.
- **A client behind a placeholder** cannot be checked against the web, since Emet never sees the name. Numbers, dates and metric names stay checkable, because they are left alone.
- **Placeholders are keyed, not encrypted.** With a short client list, anyone holding the key could test guesses, so keep it in your secret manager.
- **The `tenant_ref`** is sent as given, because Emet matches it to a Team: use an id, not a name.

A security team can switch on hiding without a code change: `EMET_HIDE_TOOL_ARGUMENTS`, `EMET_HIDE_TOOL_RESULTS`, `EMET_HIDE_RETRIEVAL_DOCUMENTS`, `EMET_HIDE_USER_MESSAGES`, `EMET_HIDE_USER` and `EMET_HIDE_SYSTEM_PROMPT` set to `true` add to what the code hides, and never remove from it. An unknown `EMET_HIDE_*` name, or a value other than `true`, `false`, `1`, `0`, `yes`, `no`, `on` or `off`, logs an error and turns Emet off, so a typo never sends what it meant to hide and never stops your app.

## Reference

| | |
| --- | --- |
| `configure(*, service_name=None, on_delivery=None, endpoint=None, redaction=None, on_payload=None, dry_run=False, tracer_provider=None)` | Adds Emet to the global `TracerProvider`, or to `tracer_provider` when you pass one; `tool_call()` then records on it and the global one is left alone. Call once at startup; later calls do nothing. `service_name` names the app in Emet. `on_delivery` receives each turn's delivery result on the SDK's thread. `on_payload` receives a copy of each turn as it leaves, and an error it raises is logged, never stops the turn. `dry_run` sends nothing and needs no key. `endpoint` takes only production or a localhost address, and any other value raises `ValueError` at startup; without one, the SDK uses `EMET_ENDPOINT`, then production. `redaction` masks your own data before it is sent. A tracer provider that cannot take a span processor turns Emet off, with one log line. |
| `Redaction(*, hide=(), hide_tools=(), terms=None, patterns=None, pii=(), fields=(), mask=None, key=None)` | The masking rules, described under [Masking your own data before it is sent](#masking-your-own-data-before-it-is-sent). A rule that cannot work, such as `terms` without a key or a pattern that does not compile, raises `ValueError` when it is created, and a single string where a list belongs, such as `hide_tools="crm_lookup"`, raises `TypeError`. |
| `turn(tenant_ref, conversation_id, user=None)` | A context manager or decorator, sync or async, around one turn of your agent. `tenant_ref` is the External ID of the Team in Emet; `conversation_id` is your app's own thread id; `user` is who asked. It takes strings, integers and UUIDs, such as `thread.id` from your database; a value of any other type counts as missing. An empty or `None` `tenant_ref` or `conversation_id` never raises: the agent runs as usual and the turn is reported as skipped. |
| `report(turn, *, timeout) -> ReportResult` | Waits up to `timeout` seconds for Emet's report on a turn. `turn` is what `with turn(...) as sent` gave, asked after the block has closed, or the `trace` of a delivery result. It blocks the calling thread and never raises. A turn marked with the decorator has no `sent` value, so read its report by `trace`. |
| `areport(turn, *, timeout) -> ReportResult` | The same for async code. It does not block the event loop. |
| `ReportResult` | `status`, `reason`, `trace` (Emet's id of the trace), `document` (the report as returned, or `None`) and `flagged`. |
| `flush(timeout=10.0) -> bool` | Waits until every finished turn is sent; returns False when the timeout ran out first. Call it before a short-lived process exits. The SDK also flushes for up to 5 seconds at exit. |
| `write_delivery_file(path)` | An `on_delivery` callback that saves the latest result to a file, for `emet-cli check --last`. Its folder must exist; it is never created for you. |
| `write_payload_file(path)` | An `on_payload` callback that saves the latest turn as it left, for `emet-cli payload`. The same folder rule. |
| `EMET_APPLICATION_KEY` | The key, read from the environment when `configure()` runs. |
| `EMET_REDACTION_KEY` | The secret `terms` placeholders are keyed with, when `Redaction` is given no `key`. |
| `EMET_HIDE_*` | Hiding a security team can add without a code change; see above. |
| `EMET_ENDPOINT` | A localhost address to send to instead of production, for testing against Emet on your machine. `emet-cli login --endpoint` sets it. A value outside production and localhost turns Emet off, with one log line. |

**The delivery result** reports each turn as `sent`, `stopped`, `skipped` or `dry_run`, with the reason, the trace and conversation ids, span and batch counts, whether the turn matched a Team (`unattributed`) or arrived after Emet closed it (`late`), whether its conversation has anything to check the answer against (`no_evidence`), any tools Emet found missing arguments or results, and how many values each masking rule replaced (`masking`). A turn is **captured** when it was sent whole, attributed, on time and with no gaps; `no_evidence` does not change that. The result never holds the key, the tenant, the user or any content.

## Compatibility

| | Supported |
| --- | --- |
| Python | 3.10 to 3.14 |
| OpenTelemetry SDK | 1.27 or later |
| Pydantic AI | 2.63 and the newest release, tested in CI, on Python 3.11 or later |
| Logfire | The newest release, tested in CI |

## Contributing and security

See [CONTRIBUTING.md](https://github.com/FUSEis/emet-py/blob/main/CONTRIBUTING.md) for development and releases, and [SECURITY.md](https://github.com/FUSEis/emet-py/blob/main/SECURITY.md) to report a vulnerability privately. Everyone taking part follows the [Code of Conduct](https://github.com/FUSEis/emet-py/blob/main/CODE_OF_CONDUCT.md).

## License

[Apache-2.0](https://github.com/FUSEis/emet-py/blob/main/LICENSE)
