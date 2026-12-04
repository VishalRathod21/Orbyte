# Laptop validation runbook (Dell Inspiron 15 5518, 8 GB) — G2.8, reviewed in G2.9

Goal: measure whether Nexus plus local Ollama is practical on the laptop (i5-11320H, 8 GB RAM,
MX450 2 GB, Kubuntu), **without touching any other Docker project**. Everything runs in its own
Compose project `nexus-laptop` with its own env file, volumes and ports.

Run from the repository root, on the laptop, as a user in the `docker` group. Estimated time:
30–45 minutes, plus about 2.1 GB of downloads (model) and about 64 MB (embedding model).

**Prerequisites:** Docker Engine with Compose v2.17 or newer (`docker compose version`; needed for
`--wait-timeout`), `uv` (it runs the helper scripts with the project's Python 3.12), and about
12 GB of free disk (images, model, volumes).

**G2.9 review status:** checked on the workstation by rendering this exact configuration (`config`,
no containers) and by unit/integration tests of every component. It has **not** been executed on
the laptop yet.

## 0. Confirm the machine and record the baseline

```bash
lscpu | grep -E "Model name|^CPU\(s\)"     # expect: 11th Gen Intel Core i5-11320H, 8 CPUs
free -m                                    # expect: Mem total about 7,700 MiB
nvidia-smi --query-gpu=name,memory.total --format=csv   # expect: MX450, 2048 MiB (not used here)
docker ps --format '{{.Names}}'            # note what is already running: never touch it
uptime; vmstat 1 5                         # load and swap activity before Nexus
```

**Stop here if** `free -m` shows less than 5,500 MiB available. Close other applications first:
the stack needs about 5–6 GB.

## 1. A private env file and project (nothing shared)

```bash
uv run --project backend python scripts/generate_env.py --output .env.laptop
# Distinct host ports so nothing collides with other projects:
# NEXUS_IMAGE_TAG=laptop keeps `--build` from overwriting an existing nexus-backend:dev image.
sed -i 's/^NEXUS_IMAGE_TAG=.*/NEXUS_IMAGE_TAG=laptop/; s/^NEXUS_HOST_API_PORT=.*/NEXUS_HOST_API_PORT=48080/; s/^NEXUS_HOST_POSTGRES_PORT=.*/NEXUS_HOST_POSTGRES_PORT=45432/; s/^NEXUS_HOST_REDIS_PORT=.*/NEXUS_HOST_REDIS_PORT=46379/; s/^NEXUS_HOST_AMQP_PORT=.*/NEXUS_HOST_AMQP_PORT=45672/; s/^NEXUS_HOST_RABBITMQ_UI_PORT=.*/NEXUS_HOST_RABBITMQ_UI_PORT=45673/; s/^NEXUS_HOST_S3_PORT=.*/NEXUS_HOST_S3_PORT=48333/; s/^NEXUS_WORKER_CONCURRENCY=.*/NEXUS_WORKER_CONCURRENCY=2/' .env.laptop
grep -q '^NEXUS_WORKER_CONCURRENCY=' .env.laptop || echo 'NEXUS_WORKER_CONCURRENCY=2' >> .env.laptop
grep -E '^NEXUS_(IMAGE_TAG|HOST_API_PORT|WORKER_CONCURRENCY)=' .env.laptop   # expect laptop, 48080, 2
# A shell function (works in scripts too, unlike an alias). Every command is scoped to nexus-laptop.
dcl() { docker compose -p nexus-laptop -f deploy/compose/docker-compose.yml \
  -f deploy/compose/ollama.override.yml -f deploy/compose/rag.override.example.yml \
  ${LAPTOP_OVERRIDE:+-f "$LAPTOP_OVERRIDE"} --env-file .env.laptop "$@"; }
cat > models.laptop.toml <<'EOF'
[[models]]
alias = "local"
provider = "ollama"
model = "llama3.2:3b"
max_output_tokens = 384
temperature = true
EOF
export NEXUS_LLM_MODELS_FILE_HOST="$PWD/models.laptop.toml" NEXUS_RAG_MODEL_ALIAS=local
```

## 2. Downloads (network needed, one-off)

```bash
dcl --profile models run --rm embedding-model-pull
# expect a last line: OK BAAI/bge-small-en-v1.5 (384 dimensions) revision aa8f8b06... verified in /models/fastembed/...
dcl --profile llm-models run --rm ollama-model-pull
# expect: OK llama3.2:3b weights sha256:dde5aa3fc5ffc17176b5e8bdc82f587b24b2678c6c66101bf7da77af9f7ccdff
```

## 3. Laptop settings: a smaller context

These go to the api through a local override file, which is not committed (Compose does not pass
arbitrary `.env` variables to containers):

```bash
cat > laptop.override.yml <<'EOF'
services:
  api:
    environment:
      NEXUS_LLM_OLLAMA_NUM_CTX: "4096"       # about 0.5 GiB less than 8192 (measured on the workstation)
      NEXUS_RAG_CONTEXT_MAX_CHARS: "6000"    # about 1,500 tokens of sources
      NEXUS_RAG_TEMPERATURE: "0"
  ollama:
    # 8 GB host: cap Ollama near its measured need (about 2.7 GiB at num_ctx 4096) so a runaway
    # is stopped inside the container instead of pushing the whole laptop into swap.
    mem_limit: 3584m
EOF
export LAPTOP_OVERRIDE=laptop.override.yml
dcl --profile app config --quiet && echo "configuration OK"   # renders, starts nothing
```

## 4. Start and check

```bash
dcl --profile app up -d --build --wait --wait-timeout 600
dcl ps                       # expect every service healthy (migrate and seaweedfs-init exited 0)
free -m; docker stats --no-stream $(docker ps -q --filter label=com.docker.compose.project=nexus-laptop)
```

**Stop** (`dcl --profile app down`) if any container restarts repeatedly, or if `free -m` shows
less than 768 MiB available.

## 5. Measure, small first

```bash
# Retrieval only (no LLM), concurrency 1 -> 2 -> 4:
uv run --project backend python scripts/measure_rag_resources.py --base-url http://127.0.0.1:48080 \
  --project nexus-laptop --mode retrieve --steps 1,2,4 --queries-per-step 20 --output laptop-retrieve
# Answers with the local model, concurrency 1 then 2 only:
uv run --project backend python scripts/measure_rag_resources.py --base-url http://127.0.0.1:48080 \
  --project nexus-laptop --mode answer --steps 1,2 --queries-per-step 6 --max-p95-ms 55000 \
  --min-available-mib 768 --output laptop-answer
free -m; vmstat 1 5          # swap in/out (si/so) should stay near 0
```

Each script run signs up one throwaway workspace. Signup is limited to 5 per hour per IP; on
`rate limited`, wait, or set `NEXUS_MEASURE_EMAIL`/`NEXUS_MEASURE_PASSWORD` for an existing
account.

**Automatic stop conditions** (the script stops stepping up): any error, p95 over
`--max-p95-ms`, or `MemAvailable` under `--min-available-mib`.

**Manual stop conditions:**
- the desktop becomes unresponsive;
- `vmstat` shows sustained swap-out (`so` > 0 for several seconds);
- `docker inspect` shows `OOMKilled=true`;
- answers time out (HTTP 504 `provider_timeout` means generation exceeded the 60 s gateway
  deadline).

## 6. What to record and send back

- `laptop-retrieve.json`, `laptop-answer.json` (host facts, memory and swap before and after,
  per-container peaks, CPU, latency per step, restarts and OOM).
- `free -m` and `vmstat` output from steps 0, 4 and 5.
- Whether the machine stayed usable.

## 7. Clean up (only this project)

```bash
dcl --profile app --profile models --profile llm-models down      # keeps volumes (model caches)
# Optional, to free about 2.5 GB: dcl down -v   (removes ONLY nexus-laptop volumes)
```

## Expectations (estimates from workstation measurements, to be confirmed)

| | Expected |
|---|---|
| Ollama, `num_ctx` 4096 | about 2.5 GiB |
| Rest of Nexus | about 2.2 GiB |
| Total with OS and desktop | tight on 8 GB: swap is possible |
| Retrieval latency | tens of milliseconds (CPU-bound embedding) |
| Answer latency | several times the workstation's 3–4 s, probably 10–30 s per question at concurrency 1; concurrency above 2 is not advisable (requests queue in Ollama) |
| GPU | not used. The MX450's 2 GB could hold part of the model only with the NVIDIA container toolkit and GPU settings, which this runbook does not configure. |

If the answer path is impractical, Nexus still works for retrieval without Ollama: omit the two
Ollama files and the models file.
