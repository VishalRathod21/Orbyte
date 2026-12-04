# Nexus API reference (v1)

Generated from the OpenAPI document by `scripts/api_reference.py`; do not edit by hand. The
contract for each feature (permissions, errors, behaviour) is in
[`docs/product/api-contract.md`](../product/api-contract.md); the compatibility rules in
[ADR-0049](../adr/0049-api-compatibility-and-developer-access.md).

API version 0.1.0.

## admin

| Method | Path | Summary | Responses |
|---|---|---|---|
| GET | `/v1/admin/overview` | Get Overview | 200 |

## agents

| Method | Path | Summary | Responses |
|---|---|---|---|
| GET | `/v1/agent-runs` | List Runs | 200, 422 |
| GET | `/v1/agent-runs/{run_id}` | Get Run | 200, 422 |
| POST | `/v1/agent-runs/{run_id}/cancel` | Cancel Run | 200, 422 |
| GET | `/v1/agent-runs/{run_id}/events` | Run Events | 200, 422 |
| GET | `/v1/agents` | List Agents | 200 |
| POST | `/v1/agents` | Create Agent | 201, 422 |
| GET | `/v1/agents/{agent_id}` | Get Agent | 200, 422 |
| PATCH | `/v1/agents/{agent_id}` | Update Agent | 200, 422 |
| POST | `/v1/agents/{agent_id}/runs` | Start Run | 202, 422 |

## approvals

| Method | Path | Summary | Responses |
|---|---|---|---|
| GET | `/v1/approvals` | List Approvals | 200, 422 |
| GET | `/v1/approvals/{approval_id}` | Get Approval | 200, 422 |
| POST | `/v1/approvals/{approval_id}/approve` | Approve | 200, 422 |
| POST | `/v1/approvals/{approval_id}/reject` | Reject | 200, 422 |

## audit

| Method | Path | Summary | Responses |
|---|---|---|---|
| GET | `/v1/audit-log` | List Audit Log | 200, 422 |

## auth

| Method | Path | Summary | Responses |
|---|---|---|---|
| GET | `/.well-known/jwks.json` | Jwks | 200 |
| POST | `/v1/auth/login` | Login | 200, 422 |
| POST | `/v1/auth/logout` | Logout | 204 |
| POST | `/v1/auth/refresh` | Refresh | 200 |
| POST | `/v1/auth/signup` | Signup | 201, 422 |
| POST | `/v1/auth/switch-tenant` | Switch Tenant | 200, 422 |
| POST | `/v1/invitations/accept` | Accept Invitation | 200, 422 |
| GET | `/v1/me` | Me | 200 |
| POST | `/v1/me/password` | Change Password | 204, 422 |

## conversations

| Method | Path | Summary | Responses |
|---|---|---|---|
| GET | `/v1/conversations` | List Conversations | 200, 422 |
| POST | `/v1/conversations` | Create Conversation | 201, 422 |
| DELETE | `/v1/conversations/{conversation_id}` | Delete Conversation | 204, 422 |
| GET | `/v1/conversations/{conversation_id}` | Get Conversation | 200, 422 |
| PATCH | `/v1/conversations/{conversation_id}` | Rename Conversation | 200, 422 |
| POST | `/v1/conversations/{conversation_id}/messages` | Ask | 200, 422 |

## documents

| Method | Path | Summary | Responses |
|---|---|---|---|
| GET | `/v1/documents` | List Documents | 200, 422 |
| POST | `/v1/documents` | Upload Document | 201, 422 |
| POST | `/v1/documents/reindex` | Reindex Workspace | 202, 422 |
| POST | `/v1/documents/rescreen` | Rescreen Workspace | 202 |
| DELETE | `/v1/documents/{document_id}` | Delete Document | 204, 422 |
| GET | `/v1/documents/{document_id}` | Get Document | 200, 422 |
| GET | `/v1/documents/{document_id}/index-status` | Index Status | 200, 422 |
| POST | `/v1/documents/{document_id}/ingestion` | Request Ingestion | 202, 422 |
| POST | `/v1/documents/{document_id}/reindex` | Reindex Document | 202, 422 |
| POST | `/v1/documents/{document_id}/trust` | Review Trust | 200, 422 |

## evaluations

| Method | Path | Summary | Responses |
|---|---|---|---|
| GET | `/v1/evals/datasets` | List Datasets | 200 |
| POST | `/v1/evals/datasets` | Create Dataset | 201, 422 |
| GET | `/v1/evals/datasets/{dataset_id}` | Get Dataset | 200, 422 |
| POST | `/v1/evals/datasets/{dataset_id}/runs` | Start Run | 202, 422 |
| GET | `/v1/evals/runs` | List Runs | 200, 422 |
| GET | `/v1/evals/runs/{run_id}` | Get Run | 200, 422 |
| POST | `/v1/evals/runs/{run_id}/cancel` | Cancel Run | 200, 422 |

## llm

| Method | Path | Summary | Responses |
|---|---|---|---|
| POST | `/v1/llm/chat` | Chat | 200, 422 |
| GET | `/v1/llm/models` | List Models | 200 |
| GET | `/v1/llm/providers` | Provider Health | 200 |
| GET | `/v1/llm/usage` | Usage Summary | 200, 422 |

## management

| Method | Path | Summary | Responses |
|---|---|---|---|
| GET | `/v1/api-keys` | List Api Keys | 200, 422 |
| POST | `/v1/api-keys` | Create Api Key | 201, 422 |
| DELETE | `/v1/api-keys/{key_id}` | Revoke Api Key | 204, 422 |
| GET | `/v1/invitations` | List Invitations | 200, 422 |
| POST | `/v1/invitations` | Create Invitation | 201, 422 |
| DELETE | `/v1/invitations/{invitation_id}` | Revoke Invitation | 204, 422 |
| GET | `/v1/members` | List Members | 200, 422 |
| DELETE | `/v1/members/{membership_id}` | Remove Member | 204, 422 |
| PATCH | `/v1/members/{membership_id}` | Change Member Role | 200, 422 |
| GET | `/v1/roles` | List Roles | 200 |
| GET | `/v1/tenant` | Get Tenant | 200 |
| PATCH | `/v1/tenant` | Update Tenant | 200, 422 |

## ops

| Method | Path | Summary | Responses |
|---|---|---|---|
| GET | `/healthz` | Healthz | 200 |
| GET | `/readyz` | Readyz | 200, 503 |

## rag

| Method | Path | Summary | Responses |
|---|---|---|---|
| POST | `/v1/rag/query` | Query | 200, 422 |

## retention

| Method | Path | Summary | Responses |
|---|---|---|---|
| GET | `/v1/retention` | Get Retention | 200 |
| PUT | `/v1/retention` | Put Retention | 200, 422 |

## tools

| Method | Path | Summary | Responses |
|---|---|---|---|
| GET | `/v1/tools` | List Tools | 200 |
| POST | `/v1/tools` | Register | 201, 422 |
| GET | `/v1/tools/servers` | List Servers | 200 |
| GET | `/v1/tools/servers/{alias}/tools` | Discover | 200, 422 |
| PATCH | `/v1/tools/{tool_id}` | Update | 200, 422 |
