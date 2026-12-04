# nexus_client (Python)

One file (`nexus_client.py`), one dependency (`httpx`). Copy it into your project or put this
folder on `PYTHONPATH`. Not published to a package index.

```python
from nexus_client import NexusAPIError, NexusClient

with NexusClient("https://nexus.example.com", api_key="...") as nexus:
    doc = nexus.upload_document("policy.md", open("policy.md", "rb").read())
    nexus.wait_until_ready(doc["id"])
    try:
        result = nexus.ask("How many vacation days do we get?")
    except NexusAPIError as error:
        print(error.status, error.code, error.request_id, error.retry_after)
    else:
        print(result["answer"]["status"], result["answer"]["text"])
```

Covers what API keys may use: workspace, documents (upload, list, read, delete, re-index, wait),
`ask` (`/v1/rag/query`), `models`, `chat`. Tested against the real API
(`backend/tests/integration/test_sdk.py`).
