# Nexus API for developers

- **Reference** (every endpoint, generated): [reference.md](reference.md)
- **Contract** (permissions, errors, behaviour per feature): [../product/api-contract.md](../product/api-contract.md)
- **Compatibility rules**: [ADR-0049](../adr/0049-api-compatibility-and-developer-access.md)
- **Python client**: [`sdk/python`](../../sdk/python/README.md)

## Quick start with an API key
An owner or admin creates a key in Settings → API keys (roles developer, member or viewer).

```bash
curl -sS -X POST "$NEXUS/v1/documents?filename=policy.md" \
  -H "X-API-Key: $NEXUS_KEY" -H "Content-Type: text/markdown" --data-binary @policy.md
curl -sS -X POST "$NEXUS/v1/rag/query" -H "X-API-Key: $NEXUS_KEY" \
  -H "Content-Type: application/json" -d '{"question": "How many vacation days do we get?"}'
```

Errors are problem responses; branch on `code`, show `detail`, quote `X-Request-ID` when
reporting a problem. On 429, wait `Retry-After` seconds.
