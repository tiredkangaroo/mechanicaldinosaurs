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

There are two ways to connect. Both act as one person's account, limited to
the permissions they chose.

### Sign in with OAuth (per person)

Add `https://<console host>/mcp` to the app as a remote MCP server, without any
headers. The app finds the console's sign-in on its own, sends you to the
console to sign in, and shows a consent screen where you pick what it may do
(read permissions are pre-selected). After you approve, the app acts as you.

This works with apps that only support OAuth, such as claude.ai custom
connectors, and with Claude Code:

```sh
claude mcp add --transport http mechanical-dinosaurs https://<console host>/mcp
```

(then run `/mcp` in Claude Code and choose **Authenticate**).

Your connections are listed under **Settings → Connected apps**, with what
each may do and when it was last used. **Disconnect** stops an app at once.
Connecting the same app again replaces its permissions rather than adding a
second connection. Deactivating a user disconnects all their apps.

### API key

Send a console API key, exactly as for the API
([creating a key](API.md#authentication)). Useful for scripts and for clients
that can set headers but can't do OAuth:

```sh
claude mcp add --transport http mechanical-dinosaurs https://<console host>/mcp \
  --header "Authorization: Bearer mdk_…"
```

Give the key only the permissions the assistant should have: a read-only key
(`deployments:read`, `machines:read`, …) is a good start.

## Tools

`tools/list` only shows the tools the key's (or connection's) permissions allow, so a read-only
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
| `get_machine_metrics_history` | GET `/machines/{machine}/metrics/history/` | `machines:read` |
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
| `update_vm` | PATCH `/machines/{machine}/vms/{vm}/` | `vms:write` |
| `delete_vm` | DELETE `/machines/{machine}/vms/{vm}/` | `vms:write` |
| `start_vm` | POST `/machines/{machine}/vms/{vm}/start/` | `vms:write` |
| `stop_vm` | POST `/machines/{machine}/vms/{vm}/stop/` | `vms:write` |
| `restart_vm` | POST `/machines/{machine}/vms/{vm}/restart/` | `vms:write` |
| `list_vm_sessions` | GET `/machines/{machine}/vms/{vm}/sessions/` | `vms:read` |
| `create_vm_session` | POST `/machines/{machine}/vms/{vm}/sessions/` | `vms:write` |
| `close_vm_session` | DELETE `/machines/{machine}/vms/{vm}/sessions/{session_id}/` | `vms:write` |
| `get_launch_options` | GET `/launch-options/` | `vms:read` |
| `launch_vm` | POST `/launches/` | `vms:write` |
| `get_vm_launch` | GET `/machines/{machine}/vms/{vm}/launch/` | `vms:read` |
| `cancel_vm_launch` | DELETE `/machines/{machine}/vms/{vm}/launch/` | `vms:write` |
| `get_vm_shared_folder` | GET `/machines/{machine}/vms/{vm}/shared-folder/` | `vms:read` |
| `set_vm_shared_folder` | PUT `/machines/{machine}/vms/{vm}/shared-folder/` | `vms:write` |
| `delete_vm_shared_folder` | DELETE `/machines/{machine}/vms/{vm}/shared-folder/` | `vms:write` |
| `list_vm_shared_files` | GET `/machines/{machine}/vms/{vm}/shared-folder/files/` | `vms:read` |
| `read_vm_shared_file` | GET `/machines/{machine}/vms/{vm}/shared-folder/content/` | `vms:read` |
| `create_vm_shared_file` | POST `/machines/{machine}/vms/{vm}/shared-folder/files/` | `vms:write` |
| `move_vm_shared_file` | PATCH `/machines/{machine}/vms/{vm}/shared-folder/files/` | `vms:write` |
| `delete_vm_shared_file` | DELETE `/machines/{machine}/vms/{vm}/shared-folder/files/` | `vms:write` |
| `list_deployments` | GET `/deployments/` | `deployments:read` |
| `get_deployment` | GET `/deployments/{namespace}/{deployment}/` | `deployments:read` |
| `inspect_image` | GET `/images/inspect/` | `deployments:read` |
| `create_deployment` | POST `/deployments/` | `deployments:write` |
| `update_deployment` | PATCH `/deployments/{namespace}/{deployment}/` | `deployments:write` |
| `delete_deployment` | DELETE `/deployments/{namespace}/{deployment}/` | `deployments:write` |
| `start_deployment` | POST `/deployments/{namespace}/{deployment}/start/` | `deployments:write` |
| `stop_deployment` | POST `/deployments/{namespace}/{deployment}/stop/` | `deployments:write` |
| `restart_deployment` | POST `/deployments/{namespace}/{deployment}/restart/` | `deployments:write` or `restart_deployment` |
| `get_deployment_metrics` | GET `/deployments/{namespace}/{deployment}/metrics/` | `deployments:read` |
| `get_deployment_metrics_history` | GET `/deployments/{namespace}/{deployment}/metrics/history/` | `deployments:read` |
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
| `update_automation` | PUT `/automations/{automation_id}/` | `automations:write` |
| `run_automation` | POST `/automations/{automation_id}/run/` | `automations:write` |
| `enable_automation` | POST `/automations/{automation_id}/enable/` | `automations:write` |
| `disable_automation` | POST `/automations/{automation_id}/disable/` | `automations:write` |
| `clear_automation_error_logs` (clears the run history) | POST `/automations/{automation_id}/clear-error-logs/` | `automations:write` |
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
be followed (`follow=true`) over MCP. `read_vm_shared_file` returns only the
beginning of a long file, and files can only be written as text; use the
[API](API.md#vm-shared-folders) to upload others.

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
| `oauth.client_registered` | An app registered itself |
| `oauth.consent_viewed` | Someone opened the consent screen (or was sent to sign in first) |
| `oauth.authorized` / `oauth.denied` | They approved (with the permissions chosen) or declined |
| `oauth.connected` | The app exchanged its code for tokens; the connection is created or updated |
| `oauth.token_refreshed` | The app refreshed its access token |
| `oauth.token_revoked` | The app revoked a token |
| `oauth.disconnected` | Someone disconnected the app in Settings, or an admin disconnected connections |
| `oauth.app_deleted` / `oauth.connection_deleted` | An admin deleted apps or connections in the Django admin |

Pings, notifications and the two public discovery documents aren't logged;
they aren't activity. Codes, tokens, PKCE verifiers and client secrets are
never recorded. Filter MCP activity in the audit log with
`GET /api/v1/audit-log/?source=mcp`.

## OAuth details

The console is its own authorization server, following the
[MCP authorization spec](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)
(OAuth 2.1). Clients normally discover all of this themselves.

| Endpoint | |
| --- | --- |
| `/.well-known/oauth-protected-resource/mcp` | Protected resource metadata (RFC 9728). The MCP endpoint's `401` points here in `WWW-Authenticate: Bearer resource_metadata="…"`. |
| `/.well-known/oauth-authorization-server` | Authorization server metadata (RFC 8414) |
| `POST /oauth/register` | Dynamic client registration (RFC 7591). Open to anyone: registering an app grants nothing until a person approves it. Refused once the [registration limit](#registration-limit-and-cleanup) is reached. |
| `/oauth/authorize` | Sign-in and consent screen |
| `POST /oauth/token` | Authorization code and refresh token grants |
| `POST /oauth/revoke` | Token revocation (RFC 7009) |

- **Grant:** authorization code with PKCE (`S256` only). No implicit or
  password grants.
- **Scopes** are the [API key permissions](API.md#permissions). An app's
  `scope` only pre-selects boxes on the consent screen; the person decides.
  `audit_log:read` can only be granted by a superuser.
- **Redirect URIs** must be `https`, or `http` to `localhost`/`127.0.0.1`
  (any port, RFC 8252). An unregistered redirect URI is shown as an error
  page, never redirected to.
- **Clients** can be public (`token_endpoint_auth_method: none`) or
  confidential (`client_secret_basic` or `client_secret_post`; the secret is
  returned once at registration).
- **Tokens:** access tokens (`mdo_…`) last 1 hour, refresh tokens (`mdr_…`)
  30 days. Refreshing replaces both, and using a refresh token twice revokes
  the connection's tokens (it may have leaked). Only hashes are stored.
- **Audience:** tokens are issued for `https://<console host>/mcp` (the
  `resource` parameter, RFC 8707) and only work on the MCP endpoint, not on
  the REST API.
- The authorization response includes `iss` (RFC 9207).

### Registration limit and cleanup

Because anyone can register an app, at most `OAUTH_MAX_REGISTERED_APPS`
apps (an environment variable, default `50`) can be registered at once. At the
limit, `POST /oauth/register` returns `403`
`{"error": "registration_limit_reached", …}` and the attempt is logged as a
denied `oauth.client_registered`. Already-registered apps keep working.

To make room, delete apps in the Django admin under **Console → OAuth
clients**. The list shows each app's active connections, so unused ones are
easy to spot. Deleting an app also deletes everyone's connections to it and
their tokens.

People's connections are under **Console → OAuth connections**:

- **Disconnect selected connections** (an admin action) revokes them and keeps
  the record, like Disconnect in Settings.
- **Delete** removes the connection and its tokens. Audit entries it made
  keep the person but lose their link to the connection, so prefer Disconnect
  unless you want it gone.

Apps and connections can't be added or edited in the admin. Deletions are
logged as `oauth.app_deleted` and `oauth.connection_deleted`.

Each connection appears in the API's `/api-keys/` listing with
`"kind": "oauth"`, and in the audit log as that key.

## Protocol details

- Transport: Streamable HTTP, stateless. Every message is one `POST` answered
  with `application/json`. There are no sessions (`Mcp-Session-Id`) and no SSE
  streams, so `GET` and `DELETE` return `405`.
- Protocol versions: `2025-11-25`, `2025-06-18`, `2025-03-26` and
  `2024-11-05`. An unsupported `MCP-Protocol-Version` header returns `400`.
- Capabilities: tools only (no resources, prompts or sampling).
- One JSON-RPC message per request; batches are refused.
- CORS is open (`Access-Control-Allow-Origin: *`), so browser-based clients
  work from any site. That's safe because the server never uses cookies:
  every request needs an API key or access token.
- Every request is authenticated on its own; a revoked key or disconnected
  app stops working immediately.
