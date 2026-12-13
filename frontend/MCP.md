# Mechanical Dinosaurs console MCP server

The console is also an [MCP](https://modelcontextprotocol.io) server, so AI
clients such as Claude Code can manage machines, VMs, deployments and the rest
with tools. It runs inside the normal Django app (no separate process) at:

```
https://<console host>/mcp
```

Each tool calls one [v1 API](API.md) endpoint, so the MCP server can do exactly
what the API can, with the same permissions, validation and audit logging.

## Connecting

Authenticate with a console API key, exactly as for the API
([creating a key](API.md#authentication)). Give the key only the permissions
the assistant should have: a read-only key (`deployments:read`,
`machines:read`, …) is a good start.

Claude Code:

```sh
claude mcp add --transport http mechanical-dinosaurs https://<console host>/mcp \
  --header "Authorization: Bearer mdk_…"
```

Any client that supports the Streamable HTTP transport with a custom
`Authorization` header works the same way. The server does not offer OAuth, so
clients that can only connect with OAuth (such as claude.ai custom connectors)
can't use it.

## Tools

`tools/list` only shows the tools the key's permissions allow, so a read-only
key sees no tools that change anything. The audit log tools are listed only
for a superuser's key with `audit_log:read`. Tools carry the standard
`readOnlyHint` / `destructiveHint` annotations, so clients can ask before
running ones that delete or stop things.

Arguments are the endpoint's path parameters (`machine`, `vm`, `namespace`,
`deployment`, `pod`, `automation_id`, `session_id`, `tunnel_id`, `key_id`,
`entry_id`) plus its query parameters (GET) or JSON body fields (everything
else), described in [API.md](API.md). Each tool's input schema lists them.

A tool returns the endpoint's JSON as text and as `structuredContent` (pod logs
come back as plain text, and an empty `204` as `{"ok": true}`). If the API
call fails, the result has `isError: true` and the text says why, for example
`Error (403): This API key lacks the required permission: deployments:write.`

| Tool | API endpoint | Permission |
| --- | --- | --- |
| `whoami` | GET `/me/` | any |
| `list_machines` | GET `/machines/` | `machines:read` |
| `get_machine` | GET `/machines/{machine}/` | `machines:read` |
| `add_machine` | POST `/machines/` | `machines:write` |
| `remove_machine` | DELETE `/machines/{machine}/` | `machines:write` |
| `link_machine_tunnel` | POST `/machines/{machine}/tunnels/` | `machines:write` |
| `unlink_machine_tunnel` | DELETE `/machines/{machine}/tunnels/{tunnel_id}/` | `machines:write` |
| `download_iso` | POST `/machines/{machine}/isos/` | `vms:write` |
| `list_shell_sessions` | GET `/machines/{machine}/shell-sessions/` | `shell` |
| `create_shell_session` | POST `/machines/{machine}/shell-sessions/` | `shell` |
| `close_shell_session` | DELETE `/machines/{machine}/shell-sessions/{session_id}/` | `shell` |
| `get_vm_options` | GET `/machines/{machine}/vm-options/` | `vms:read` |
| `list_vms` | GET `/machines/{machine}/vms/` | `vms:read` |
| `get_vm` | GET `/machines/{machine}/vms/{vm}/` | `vms:read` |
| `create_vm` | POST `/machines/{machine}/vms/` | `vms:write` |
| `delete_vm` | DELETE `/machines/{machine}/vms/{vm}/` | `vms:write` |
| `start_vm` | POST `/machines/{machine}/vms/{vm}/start/` | `vms:write` |
| `stop_vm` | POST `/machines/{machine}/vms/{vm}/stop/` | `vms:write` |
| `restart_vm` | POST `/machines/{machine}/vms/{vm}/restart/` | `vms:write` |
| `list_vm_sessions` | GET `/machines/{machine}/vms/{vm}/sessions/` | `vms:read` |
| `create_vm_session` | POST `/machines/{machine}/vms/{vm}/sessions/` | `vms:write` |
| `close_vm_session` | DELETE `/machines/{machine}/vms/{vm}/sessions/{session_id}/` | `vms:write` |
| `list_deployments` | GET `/deployments/` | `deployments:read` |
| `get_deployment` | GET `/deployments/{namespace}/{deployment}/` | `deployments:read` |
| `create_deployment` | POST `/deployments/` | `deployments:write` |
| `update_deployment` | PATCH `/deployments/{namespace}/{deployment}/` | `deployments:write` |
| `delete_deployment` | DELETE `/deployments/{namespace}/{deployment}/` | `deployments:write` |
| `start_deployment` | POST `/deployments/{namespace}/{deployment}/start/` | `deployments:write` |
| `stop_deployment` | POST `/deployments/{namespace}/{deployment}/stop/` | `deployments:write` |
| `restart_deployment` | POST `/deployments/{namespace}/{deployment}/restart/` | `deployments:write` or `restart_deployment` |
| `get_deployment_metrics` | GET `/deployments/{namespace}/{deployment}/metrics/` | `deployments:read` |
| `get_pod_logs` | GET `/pods/{namespace}/{pod}/logs/` | `deployments:read` |
| `list_deployment_public_routes` | GET `/deployments/{namespace}/{deployment}/public-routes/` | `deployments:read` or `network:read` |
| `get_deployment_public_route_options` | GET `/deployments/{namespace}/{deployment}/public-route-options/` | `deployments:read` or `network:read` |
| `add_deployment_public_route` | POST `/deployments/{namespace}/{deployment}/public-routes/` | `network:write` |
| `remove_deployment_public_route` | DELETE `/deployments/{namespace}/{deployment}/public-routes/` | `network:write` |
| `get_network` | GET `/network/` | `network:read` |
| `get_network_public_route_options` | GET `/network/public-route-options/` | `network:read` |
| `add_network_public_route` | POST `/network/public-routes/` | `network:write` |
| `remove_network_public_route` | DELETE `/network/public-routes/` | `network:write` |
| `list_automations` | GET `/automations/` | `automations:read` |
| `get_automation` | GET `/automations/{automation_id}/` | `automations:read` |
| `create_automation` | POST `/automations/` | `automations:write` |
| `enable_automation` | POST `/automations/{automation_id}/enable/` | `automations:write` |
| `disable_automation` | POST `/automations/{automation_id}/disable/` | `automations:write` |
| `clear_automation_error_logs` | POST `/automations/{automation_id}/clear-error-logs/` | `automations:write` |
| `delete_automation` | DELETE `/automations/{automation_id}/` | `automations:write` |
| `get_settings` | GET `/settings/` | `settings:read` |
| `update_kubernetes_settings` | PUT `/settings/kubernetes/` | `settings:write` |
| `test_kubernetes_settings` | POST `/settings/kubernetes/test/` | `settings:write` |
| `update_cloudflare_settings` | PUT `/settings/cloudflare/` | `settings:write` |
| `test_cloudflare_settings` | POST `/settings/cloudflare/test/` | `settings:write` |
| `update_email_settings` | PUT `/settings/email/` | `settings:write` |
| `test_email_settings` | POST `/settings/email/test/` | `settings:write` |
| `list_api_keys` | GET `/api-keys/` | `api_keys:read` |
| `get_api_key` | GET `/api-keys/{key_id}/` | `api_keys:read` |
| `create_api_key` | POST `/api-keys/` | `api_keys:write` |
| `revoke_api_key` | DELETE `/api-keys/{key_id}/` | `api_keys:write` |
| `list_audit_log` | GET `/audit-log/` | `audit_log:read` + superuser |
| `get_audit_log_entry` | GET `/audit-log/{entry_id}/` | `audit_log:read` + superuser |

The three per-section settings reads (`GET /settings/kubernetes/` and so on)
have no tool of their own; `get_settings` returns all of them. Pod logs can't
be followed (`follow=true`) over MCP.

## Audit logging

Every tool call is logged as the API endpoint's own event, with source `mcp`
and the tool name in `metadata.mcp_tool`. Calling `get_deployment` records
`deployment.viewed`, "Viewed deployment web-deployment in prod", just like
the API or the web console would. A refused call (for example a missing
permission) is recorded with outcome `denied`.

The MCP endpoint also records its own events:

| Event | When |
| --- | --- |
| `mcp.connected` | A client initialized ("Connected MCP client claude-code") |
| `mcp.tools_listed` | A client listed tools |
| `mcp.tool_call_rejected` | A tool call named an unknown tool or had invalid arguments |
| `mcp.request` | Anything else: a missing or invalid key (`denied`), a bad message, an unsupported method |

Pings and notifications aren't logged; they're keep-alives and
acknowledgements, not activity. Filter MCP activity in the audit log with
`GET /api/v1/audit-log/?source=mcp`.

## Protocol details

- Transport: Streamable HTTP, stateless. Every message is one `POST` answered
  with `application/json`. There are no sessions (`Mcp-Session-Id`) and no SSE
  streams, so `GET` and `DELETE` return `405`.
- Protocol versions: `2025-11-25`, `2025-06-18`, `2025-03-26` and
  `2024-11-05`. An unsupported `MCP-Protocol-Version` header returns `400`.
- Capabilities: tools only (no resources, prompts or sampling).
- One JSON-RPC message per request; batches are refused.
- Requests with an `Origin` header from another site are refused (`403`), as
  the transport spec requires.
- Every request is authenticated on its own; a revoked key stops working
  immediately.
