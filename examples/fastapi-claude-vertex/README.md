# Example: a FastAPI agent on Claude via Vertex AI

A small spend assistant behind `POST /chat`, with one OpenTelemetry pipeline: your app's own exporter and Emet receive the same spans. The recipe is in the [README](../../README.md#claude-on-vertex-ai-with-one-opentelemetry-pipeline).

```sh
cd examples/fastapi-claude-vertex
uv run uvicorn main:app --port 8002
curl -s localhost:8002/chat -H 'content-type: application/json' \
  -d '{"message": "What did we spend on paid search?", "thread_id": "thread-1"}'
```

- **No Google credentials needed.** `fake_vertex.py` stands in for Vertex AI: it asks for the spend tool, then answers from the result. For the real service, drop `http_client` and `access_token` in `main.py` and pass your own `project_id` and `region`.
- **Emet is optional.** Set `EMET_APPLICATION_KEY` to send turns; without it the app logs "Emet is off" and runs as before. The tenant and user are fixed in the route here; take them from your own auth.
- **A second backend.** Set `OTEL_EXPORTER_OTLP_ENDPOINT` (for example `http://localhost:4318`) to export every span there too.
- **All data is made up**, for a fictional home goods retailer.
