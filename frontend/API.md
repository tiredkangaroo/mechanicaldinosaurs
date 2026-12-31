# Mechanical Dinosaurs console API (v1)

The API can do everything the web console can do, plus read the audit log.
It is served by the console under `/api/v1/`.

The same operations are available to AI clients through the console's
[MCP server](MCP.md) at `/mcp`.

- [Authentication](#authentication)
- [Permissions](#permissions)
- [Conventions](#conventions)
- [Audit logging](#audit-logging)
- Endpoints: [Identity](#identity) · [Machines](#machines) ·
  [Virtual machines](#virtual-machines) · [Shell sessions](#shell-sessions) ·
  [Deployments](#deployments) · [Public routes](#public-routes) ·
  [Automations](#automations) · [Network](#network) · [Settings](#settings) ·
  [API keys](#api-keys) · [Audit log](#audit-log)
- [Endpoint summary](#endpoint-summary)

## Authentication

Every request needs an API key in the `Authorization` header:

```http
Authorization: Bearer mdk_…
```

Create a key in the console under **Settings → API keys** (or with
[`POST /api-keys/`](#create-a-key)). The key is shown once; only its SHA-256
hash is stored.

A key acts as the user who created it. It stops working when it is revoked or
when its user is deactivated. Signed-in browser sessions do **not**
authenticate API requests, so CSRF tokens are not needed.

| Status | Meaning |
| --- | --- |
| `401` | No key, an unknown or revoked key, or an inactive user. The response has `WWW-Authenticate: Bearer`. |
| `403` | The key is valid but lacks the permission for this endpoint, or (audit log) its user isn't a superuser. |

## Permissions

Each key carries a list of permissions. An endpoint lists which permission it
needs; when two are listed, either is enough.

| Permission | Allows |
| --- | --- |
| `machines:read` | List and view machines |
| `machines:write` | Add and delete machines, link and unlink Cloudflare tunnels |
| `vms:read` | List and view VMs, VM sessions and VM creation options; list and download shared files |
| `vms:write` | Create, launch, edit, start, stop, restart and delete VMs; open and close VM sessions; set up shared folders and change their files; download ISOs |
| `shell` | Open, list and close machine shell sessions |
| `deployments:read` | List and view deployments, resource metrics and pod logs |
| `deployments:write` | Create, update, start, stop, restart and delete deployments |
| `restart_deployment` | Restart a deployment, and nothing else (for CI/image-build workflows) |
| `automations:read` | List and view automations |
| `automations:write` | Create, edit, run, enable, disable, clear the history of and delete automations (deployment and VM actions also need `deployments:write` / `vms:write`; see [Permissions for actions](#permissions-for-actions)) |
| `network:read` | View network routes, tunnels and public-route options |
| `network:write` | Create and remove public routes |
| `settings:read` | View Kubernetes, Cloudflare and email settings (never secrets) |
| `settings:write` | Change and test those settings |
| `api_keys:read` | List your own API keys |
| `api_keys:write` | Create and revoke your own API keys |
| `audit_log:read` | Read the audit log. **The key's user must also be a superuser.** Only superusers can grant it. |

A key can't create another key with permissions it doesn't have itself.

## Conventions

- **Base URL:** `https://<console host>/api/v1/`. Every path ends in a slash;
  a request without one is redirected (and a non-GET redirect fails).
- **Request bodies** are JSON objects with `Content-Type: application/json`
  (except [shared file uploads](#vm-shared-folders)).
  Unknown fields are rejected with `400` so typos don't go unnoticed.
- **Responses** are JSON, except pod logs (plain text), file downloads and `204 No Content`.
- **Errors** look like `{"error": "Human-readable message."}`.

| Status | Meaning |
| --- | --- |
| `200` / `201` / `202` / `204` | OK / created / accepted (the change is in progress) / done, no body |
| `400` | Invalid input |
| `404` | The machine, VM, deployment, automation, key or entry doesn't exist |
| `405` | The endpoint doesn't support this method (the `Allow` header lists those it does) |
| `409` | Conflict: the name is taken, an unclaimed session exists, or saved credentials can't be decrypted |
| `507` | A VM's shared folder is full |
| `502` / `503` / `504` | A machine daemon, Kubernetes, Cloudflare, Resend or the automation engine failed or is unreachable |

Examples below use:

```sh
export MD=https://mechanicaldinosaurs.net/api/v1
export KEY=mdk_…
```

## Audit logging

Every API call is written to the audit log in the same way as console
activity, as a named event such as `deployment.created` ("Created deployment web
in prod"), together with the key, its user, the outcome, the IP address and the
user agent. Calls that fail authentication or permission checks are recorded
as `denied`.

Request bodies are never stored in full. Only named, non-secret fields are
recorded (for example a deployment's image and replica count, but never its
environment variables, a machine's secret key, tokens or API keys).

---

## Identity

### `GET /me/`

Any permission. Returns the key and its user.

```json
{
  "user": {"username": "aji", "is_superuser": false},
  "api_key": {
    "id": 4, "name": "CI", "key_prefix": "mdk_AbCdEfGh",
    "permissions": ["deployments:read", "restart_deployment"],
    "created_at": "2026-12-01T10:00:00+00:00",
    "last_used_at": "2026-12-12T09:30:00+00:00",
    "revoked_at": null,
    "kind": "key"
  }
}
```

## Machines

A machine object never includes its daemon secret:

```json
{"name": "pineapple", "hostport": "10.0.0.5:8000", "tunnels": [{"id": "c0ffee…", "name": "home"}]}
```

### `GET /machines/` — `machines:read`

```json
{"machines": [ {…machine…} ]}
```

### `POST /machines/` — `machines:write`

| Field | Type | |
| --- | --- | --- |
| `name` | string | Required. 1–63 letters, digits, `.`, `_` or `-`; not `add`. |
| `hostport` | string | Required. The machine daemon's `host:port`. |
| `secret_key` | string | Required. The daemon's bearer secret. Never returned. |

Returns `201` with the machine. `409` if the name is taken.

### `GET /machines/{machine}/` — `machines:read`

Queries the machine daemon and Cloudflare. Each part fails on its own and is
then `{"error": "…"}`. `info.version` is the commit the daemon was built from. It is
empty if unknown, and missing for daemons from before it was added.

```json
{
  "name": "pineapple", "hostport": "10.0.0.5:8000", "tunnels": [],
  "info": {"version": "a16f709", "cpu": "…", "cpu_num": 8, "memory": 17179869184, "memory_used": 4294967296,
           "storage_capacity": 512110190592, "storage_used": 1073741824, "uptime": 86400, "os": "linux"},
  "vms_available": true,
  "vms": [ {…as returned by the daemon…} ],
  "account_tunnels": [{"id": "c0ffee…", "name": "home"}],
  "shell_sessions": [ {…session…} ]
}
```

### `GET /machines/{machine}/metrics/history/` — `machines:read`

Resource usage recorded in the background by the automation engine. `range` is
how far back to go:

| `range` | Each point covers |
|---|---|
| `1h` | 1 minute |
| `24h` (default) | 5 minutes |
| `7d`, `30d` | 1 hour |

```json
{"range": "24h", "resolution_seconds": 300, "since": "…", "until": "…",
 "latest": {…the last recorded minute, as in points…},
 "points": [{"time": "2026-12-24T10:00:00+00:00",
             "cpu_percent": 12.5, "cpu_percent_max": 48.1, "cpu_temp": 51.2, "cpu_temp_max": 55,
             "memory_used_bytes": 4294967296, "memory_used_bytes_max": 4509715660,
             "memory_capacity_bytes": 17179869184,
             "storage_used_bytes": 1073741824, "storage_capacity_bytes": 512110190592}]}
```

Nothing older than 30 days is kept. `time` is when the point starts. Values are averages, and `…_max` is the highest
single reading. A time without a point wasn't recorded: the machine or the
automation engine was off. `latest` is `null` if nothing was recorded in the
last week. `cpu_temp` is `null` without a sensor.

### `DELETE /machines/{machine}/` — `machines:write`

Removes the machine from the console (nothing on the machine is touched). `204`.

### `POST /machines/{machine}/tunnels/` — `machines:write`

Links a Cloudflare tunnel to the machine: `{"tunnel_id": "c0ffee…", "name": "home"}`
(`name` is optional). Returns `201` with the machine. Linking twice is harmless.

### `DELETE /machines/{machine}/tunnels/{tunnel_id}/` — `machines:write`

Unlinks a tunnel. `204`, or `404` if it isn't linked.

### `POST /machines/{machine}/isos/` — `vms:write`

Starts downloading a boot image onto the machine: `{"url": "https://…/image.iso"}`.
Returns `202 {"status": "downloading", "url": "…"}`.

## Virtual machines

### `GET /machines/{machine}/vm-options/` — `vms:read`

What can be used to create a VM:

```json
{"boot_files": ["debian-12.iso"], "max_memory_mb": 16384, "max_cpus": 8, "max_disk_gb": 476}
```

### Quick launch

Makes a VM whose system is already set up and logged in, and puts
files into its Downloads folder: the VM downloads URLs itself, and gets files that
you upload from the machine.

- `GET /launch-options/` — `vms:read` — what each machine can launch:

  ```json
  {"browser_display": true, "machines": [
    {"machine": "box", "arch": "amd64", "max_vcpus": 8, "uploads": true, "launches": [],
     "systems": [{"id": "debian-13", "name": "Debian 13", "family": "linux", "variants": [
       {"desktop": true, "ready": false, "vcpus": 2, "memory_mib": 4096, "disk_gib": 40,
        "min_memory_mib": 2048, "min_disk_gib": 20}]}]},
    {"machine": "other", "error": "Could not reach …"}]}
  ```

  `ready` is false if the system has to be downloaded or installed first, which
  the first launch does. `uploads` is true if the machine takes `files` (below).
  `launches` holds the launches that have no VM (yet).
- `POST /launches/` — `vms:write` — launches a VM. Returns `202` with the
  launch, before the VM exists.

  | Field | Type | |
  | --- | --- | --- |
  | `os` | string | Required, a system `id` |
  | `urls` | list of strings | `http` or `https` URLs |
  | `files` | list of objects | Files you will upload, as `{"name": "setup.sh", "size": 1234}`. At most 20 with `urls` |
  | `desktop` | boolean | Linux with a desktop. Default `false`; Windows always has one |
  | `arch` | string | `amd64` or `arm64`: the architecture the machine must have |
  | `machine` | string | Chosen for you if left out |
  | `name` | string | Chosen for you if left out |
  | `vcpus`, `memory_mib`, `disk_gib` | integer | The variant's sizes if left out |
  | `accept_windows_license` | boolean | Must be `true` for Windows: accepts Microsoft's evaluation license terms |

  `409` if no machine can launch it.
- `PUT /machines/{machine}/vms/{vm}/launch/content/?file=1&offset=0` — `vms:write`
  — uploads one of the launch's `files`; the VM starts once all have arrived. `file`
  is its position (from 0) in the `files` of the launch that `POST` returned, where
  uploads come after URLs and have an empty `url`. The body is the raw content, with a
  `Content-Length`. Send large files in parts, in order, with the `offset` each starts
  at; a part that failed can be sent again. Returns
  `{"name": "setup.sh", "received": 1234, "complete": true}`. The launch fails if
  nothing arrives for 30 minutes, and the files are deleted from the machine once the
  VM has them.

  ```bash
  curl -X PUT -H "Authorization: Bearer $KEY" --data-binary @setup.sh \
    "https://…/api/v1/machines/box/vms/debian-13-x7kq/launch/content/?file=0"
  ```
- `GET /machines/{machine}/vms/{vm}/launch/` — `vms:read` — how it's going:

  ```json
  {"machine": "box", "name": "debian-13-x7kq", "system": "debian-13", "system_name": "Debian 13",
   "desktop": true, "state": "downloading", "has_vm": true, "created_at": "…",
   "files": [{"url": "https://…/setup.sh", "state": "done", "name": "setup.sh"},
             {"url": "https://…/x", "state": "failed", "error": "…404"}]}
  ```

  `state` is `preparing` (no VM yet; `step` says what is happening, and
  `installing_in` is the temporary VM the system is being installed in),
  `starting`, `downloading`, `ready` or `failed` (see `error`). A launch is
  `ready` even if some files could not be downloaded. Keys without `vms:write`
  don't see the query part of the URLs. `404` if the VM wasn't launched this way.
- `DELETE /machines/{machine}/vms/{vm}/launch/` — `vms:write` — cancels a launch
  that has no VM yet; `204`. If it has one, delete the VM instead.

### `GET /machines/{machine}/vms/` — `vms:read`

`{"vms": [ … ]}` as reported by the machine daemon.

### `POST /machines/{machine}/vms/` — `vms:write`

| Field | Type | |
| --- | --- | --- |
| `name` | string | Required. No spaces or slashes. |
| `vcpus` | integer | Required, ≥ 1 |
| `memory_mb` | number | Required (MB) |
| `disk_gb` | number | Required (GB) |
| `boot_file` | string | Required, one of `vm-options.boot_files` |
| `graphics_type` | string | Optional, e.g. `vnc` |

Waits for the daemon to create the VM, then returns `201 {"machine": "…", "name": "…"}`.

### `GET /machines/{machine}/vms/{vm}/` — `vms:read`

`{"vm": {…daemon VM details…}, "sessions": [ {…session…} ]}`

### `PATCH /machines/{machine}/vms/{vm}/` — `vms:write`

Changes the configuration of a stopped VM (`409` if it isn't stopped). Fields that
are left out stay as they are.

| Field | Type | |
| --- | --- | --- |
| `vcpus` | integer | ≥ 1 |
| `memory_mib` | integer | ≥ 128 (MiB, as in the VM's `config`) |
| `disk_gib` | integer | GiB. Disks can only grow, and the VM may have to extend its partition |
| `boot_file` | string | One of `vm-options.boot_files` |
| `graphics_type` | string | `vnc` or `spice` |

Returns `{"vm": {…daemon VM details…}}`. The machine's daemon has to support it too;
older ones answer with an error.

### `DELETE /machines/{machine}/vms/{vm}/` — `vms:write`

Deletes the VM, its disk and its shared folder. `204`.

### `POST /machines/{machine}/vms/{vm}/start/` · `stop/` · `restart/` — `vms:write`

`stop` and `restart` accept `{"force": true}` (default `false`) to power off
instead of shutting down cleanly. Returns
`{"machine": "…", "name": "…", "action": "stop", "force": false}`.

### VM remote sessions

A session lets a client connect to the VM's display through the console's
proxy. Create one, then connect a VNC/SPICE client to `proxy_hostport` within
`claim_within_seconds` (60 by default, `PROXY_SESSION_CLAIM_SECONDS`): the proxy
hands the first raw TCP connection to the unclaimed VM session. Only one
unclaimed VM session can exist at a time, and one nobody claims in time expires.

- `GET /machines/{machine}/vms/{vm}/sessions/` — `vms:read` — `{"sessions": [ … ]}`
- `POST /machines/{machine}/vms/{vm}/sessions/` — `vms:write` — `201`, or `409`
  if an unclaimed session already exists. With `{"browser": true}`, the session is
  for a VNC client that uses WebSockets, such as noVNC: connect it to the returned
  `websocket_url` instead. The URL holds a one-time token, is shown only in this
  response, and isn't affected by other unclaimed sessions. `409` if the VM
  isn't running, or has no VNC display yet (a VM with SPICE graphics gets one the next time it starts)
- `DELETE /machines/{machine}/vms/{vm}/sessions/{session_id}/` — `vms:write` —
  disconnects it if claimed and removes it; `204`

A session object:

```json
{"session_id": "3f0c…", "claimed": false, "claimed_by": null,
 "created_at": "2026-12-12T09:30:00+00:00", "browser": false,
 "proxy_hostport": "proxy.example:7000"}
```

(`proxy_hostport` and `claim_within_seconds` are only included when the session
is created.)

### VM shared folders

A VM can have one shared folder. Its files are stored by the daemon of the
machine the VM runs on, which never runs them, and the VM sees them as a network
drive. Deleting the VM deletes the folder. Paths are relative to the folder,
with `/` between names, for example `tools/setup.sh`.

- `GET /machines/{machine}/vms/{vm}/shared-folder/` — `vms:read` — the folder:

  ```json
  {"enabled": true, "max_bytes": 21474836480, "used_bytes": 9437184,
   "mount": {"url": "http://192.168.122.1:6338/…/", "linux_command": "…",
             "windows_command": "…"}}
  ```

  Run the command for the VM's system once inside the VM to connect it. `mount`
  is only shown to keys with `vms:write`, because whoever has the address can
  change the files. If VMs can't reach shared folders, `mount` has an `error`
  instead.
- `PUT /machines/{machine}/vms/{vm}/shared-folder/` — `vms:write` —
  `{"max_gib": 20}` (1 to 2048) sets the folder up, or changes its size limit.
- `DELETE /machines/{machine}/vms/{vm}/shared-folder/` — `vms:write` — deletes
  the folder **and every file in it**; `204`

Files and folders, under `/machines/{machine}/vms/{vm}/shared-folder/files/`:

- `GET ?path=tools` — `vms:read` — lists one folder (the top one without `path`):
  `{"path": "tools", "files": [{"name": "setup.sh", "type": "file", "size": 120,
  "modified_at": "…"}]}`. `type` is `file` or `directory`.
- `POST` — `vms:write` — `{"path": "tools", "type": "directory"}` creates a
  folder; `{"path": "a.txt", "type": "file", "content": "hi"}` writes a small
  text file, replacing any file there. `201`
- `PATCH` — `vms:write` — `{"path": "a.txt", "new_path": "tools/b.txt"}` renames
  or moves. Never replaces anything (`409`).
- `DELETE` — `vms:write` — `{"path": "tools"}` deletes a file, or a folder and
  everything in it; `204`

File contents, at `/machines/{machine}/vms/{vm}/shared-folder/content/?path=…`:

- `GET` — `vms:read` — downloads the file. Supports `Range`.
- `PUT` — `vms:write` — writes the file from the raw request body (not JSON),
  replacing any file there. Needs a `Content-Length`.

```sh
curl -H "Authorization: Bearer $KEY" -T setup.exe \
  "$MD/machines/box/vms/devbox/shared-folder/content/?path=tools/setup.exe"
```

Large files can be sent in parts, which also gets them past the request size
limits of proxies such as Cloudflare. Add `upload_id` (any new UUID, the same for
every part), `offset` (where this part starts) and `total` (the whole file's size)
to the query, and send the parts in order. Each answer has `received` and
`complete`; the file appears once it is complete.

A full folder answers `507`.

## Shell sessions

The same flow, for a shell on the machine itself. Needs the console proxy to be
enabled (`503` otherwise). All need the `shell` permission.

- `GET /machines/{machine}/shell-sessions/` — `{"sessions": [ … ]}`
- `POST /machines/{machine}/shell-sessions/` — `201` with the session,
  `proxy_hostport`, `claim_token`, `websocket_url` and `claim_within_seconds`.
  Connect a WebSocket to `websocket_url` (the console's
  `PROXY_WEBSOCKET_URL`, or `ws://{proxy_hostport}`, with `/?token={claim_token}`)
  within `claim_within_seconds`. The token is shown only in this response, and
  the proxy gives the shell only to a connection that presents it.
- `DELETE /machines/{machine}/shell-sessions/{session_id}/` — `204`

## Deployments

Deployments are Kubernetes Deployments. Names created through the console end
in `-deployment` (creating `web` makes `web-deployment`, plus `web-service` if
it exposes ports).

### `GET /deployments/` — `deployments:read`

```json
{
  "deployments": [
    {"name": "web-deployment", "namespace": "prod", "replicas_desired": 2, "replicas_ready": 2,
     "status": "Healthy", "image": "nginx:1.27", "created_at": "2026-12-01T10:00:00+00:00"}
  ],
  "warning": null
}
```

`status` is one of `Healthy`, `Scaling Up`, `Scaling Down`, `Stopping`,
`Stopped`, `Critical` or `Unknown` (a failing health check makes a running
deployment `Critical`). `warning` is set when Services couldn't be loaded.
Returns `503` when Kubernetes is unreachable.

### `POST /deployments/` — `deployments:write`

| Field | Type | |
| --- | --- | --- |
| `name` | string | Required. Lowercase letters, digits and `-`, at most 50 characters. |
| `image` | string | Required, e.g. `nginx:1.27` |
| `namespace` | string | Default `default` |
| `replicas` | integer | Default `1`, at least 1 |
| `image_pull_policy` | string | `IfNotPresent`, `Always` or `Never` |
| `resources` | object | `{"requests": {"cpu": "250m", "memory": "256Mi"}, "limits": {"cpu": "1", "memory": "512Mi"}}` |
| `env` | object or list | `{"KEY": "value"}` or `[{"name": "KEY", "value": "value"}]` |
| `ports` | list | `[{"container_port": 8080, "service_port": 80}]` (or `[[8080, 80]]`). Creates a Service. |
| `expose_externally` | boolean | Make that Service a `LoadBalancer` instead of `ClusterIP` |
| `persistent_storage` | object | `{"size": "1Gi", "mount_path": "/data"}` creates (or reuses) a `ReadWriteOnce` claim |
| `command` | list or string | Replaces the image's `ENTRYPOINT`, e.g. `["/bin/sh", "-c"]`. A string is split like in a shell. The image's `CMD` isn't used then, so also set `args`. |
| `args` | list or string | Replaces the image's `CMD` |
| `health_check` | object | What Kubernetes checks on every pod, see [below](#health-checks) |
| `health_check_url` | string | Optional `http(s)` URL that must return 2xx while the deployment is up. The console requests it, from outside the cluster. |

```sh
curl -X POST "$MD/deployments/" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"name": "web", "image": "nginx:1.27", "namespace": "prod", "replicas": 2,
       "ports": [{"container_port": 80, "service_port": 8080}],
       "env": {"MODE": "production"}}'
```

Returns `201 {"namespace": "prod", "name": "web-deployment"}`.

#### Health checks

`health_check` is one of these:

```json
{"type": "http", "path": "/health", "port": 8080}
{"type": "tcp", "port": 5432}
{"type": "command", "command": ["pg_isready", "-U", "postgres"]}
```

A pod that fails gets no traffic. With `"restart": true`, its container is also
restarted. Optional: `interval_seconds` (default 10), `timeout_seconds` (5),
`retries` (3, failures in a row) and `start_period_seconds` (0, how long to wait
after a start before a failure can restart it). An image's own `HEALTHCHECK` is
ignored by Kubernetes; [inspect the image](#get-imagesinspect--deploymentsread)
to get it in this format.

### `GET /images/inspect/` — `deployments:read`

What the image `?image=nginx:1.27` says about itself, read from its registry
without pulling it, and whether the cluster can run it. Only works for public
images; for others `found` is `false` and `error` says why.

```json
{"found": true, "error": "", "architectures": ["amd64"], "ports": [80],
 "command": ["/docker-entrypoint.sh"], "command_text": "/docker-entrypoint.sh",
 "args": ["nginx", "-g", "daemon off;"], "args_text": "nginx -g 'daemon off;'",
 "health_check": null,
 "compatibility": {"status": "incompatible", "image": "nginx:1.27", "architectures": ["amd64"],
                   "node_architectures": ["arm64"], "message": "nginx:1.27 is only built for amd64, but …"}}
```

`compatibility.status` is `compatible`, `partial` (only some nodes can run it),
`incompatible` or `unknown`. `health_check` also has a `command_text`, which has
to be left out when you use it to create a deployment.

### `GET /deployments/{namespace}/{name}/` — `deployments:read`

```json
{
  "deployment": {"name": "web-deployment", "namespace": "prod", "status": "Healthy",
                 "strategy": "RollingUpdate", "replicas_desired": 2, "replicas_ready": 2,
                 "replicas_updated": 2, "replicas_available": 2, "replicas_running": 2,
                 "labels": {}, "created_at": "…", "health_check_url": "", "health_check_healthy": null},
  "containers": [{"name": "web-container", "image": "nginx:1.27", "image_pull_policy": "IfNotPresent",
                  "env": {"MODE": "production"}, "resources": {"requests": {}, "limits": {}},
                  "ports": [{"containerPort": 80}], "command": null, "volume_mounts": null, "…": "…"}],
  "service_name": "web-service",
  "service_cluster_ip": "10.43.0.12",
  "service_ports": [{"name": "port-80", "port": 8080, "target_port": 80, "public_routes": []}],
  "public_routes_status": "available",
  "pods": [{"name": "web-deployment-6d…", "status": "Running", "ip": "10.42.0.7", "node": "pineapple",
            "node_machine_name": "pineapple", "restarts": 0, "created_at": "…", "volumes": […]}]
}
```

`image_problems` lists images that some or all nodes can't run because of their
architecture, like `compatibility` in [Inspect](#get-imagesinspect--deploymentsread).
It's only checked while fewer replicas are ready than there should be. Containers also have
`args` and `health_check` (its type is `custom` if it was made elsewhere and
doesn't fit the format above).

Environment values are shown as they are in the console; values that come from
a Secret or ConfigMap show as `[Value From Source]`.

### `PATCH /deployments/{namespace}/{name}/` — `deployments:write`

Changes only the fields you send. Updates the first container.

| Field | |
| --- | --- |
| `replicas` | At least 1 |
| `strategy` | `RollingUpdate` or `Recreate` |
| `image` | New image |
| `image_pull_policy` | `IfNotPresent`, `Always`, `Never`, or `null` to unset |
| `resources` | Same shape as create; an empty string or `null` value removes that entry |
| `ports` | Replaces all port mappings; `[]` removes the Service |
| `env` | Replaces all literal variables; ones from Secrets/ConfigMaps are kept unless you set the same name |
| `command`, `args` | New ones, or `null` to use the image's own |
| `health_check` | Replaces the [health check](#health-checks); `null` removes it |
| `health_check_url` | New URL, or `""` to turn the check off |

```sh
curl -X PATCH "$MD/deployments/prod/web-deployment/" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"image": "nginx:1.28"}'
```

Returns `{"namespace", "name", "replicas_desired", "service_name", "health_check_url"}`.

### `DELETE /deployments/{namespace}/{name}/` — `deployments:write`

Deletes the Deployment and its Service (a persistent volume claim is kept). `204`.

### `POST /deployments/{namespace}/{name}/start/` · `stop/` — `deployments:write`

`stop` scales to 0 and remembers the replica count; `start` scales back to it
(default 1). Returns `202 {"status": "starting", …, "replicas": 2}` or
`202 {"status": "stopping", …}`.

### `POST /deployments/{namespace}/{name}/restart/` — `deployments:write` or `restart_deployment`

Rolling restart (like `kubectl rollout restart`). Returns
`202 {"status": "restarting", "namespace": "prod", "deployment": "web-deployment"}`.

### `GET /deployments/{namespace}/{name}/metrics/` — `deployments:read`

Current resource usage summed over the deployment's pods (needs
metrics-server; `503` without it):

```json
{"available": true, "sampled_at": "…", "pod_count": 2,
 "cpu_millicores": 12, "memory_bytes": 52428800,
 "cpu_request_millicores": 500, "memory_request_bytes": 536870912,
 "cpu_limit_millicores": 2000, "memory_limit_bytes": 1073741824}
```

### `GET /deployments/{namespace}/{name}/metrics/history/` — `deployments:read`

Recorded usage over time, with the same `range` and response as
[a machine's](#get-machinesmachinemetricshistory--machinesread). Each point has
`pod_count`, `cpu_millicores`, `cpu_millicores_max`, `memory_bytes`,
`memory_bytes_max`, and the requests and limits at the time
(`cpu_request_millicores`, `cpu_limit_millicores`, `memory_request_bytes`,
`memory_limit_bytes`; `0` if not set), and the network traffic
(`network_received_bytes_per_second`, `network_sent_bytes_per_second` and their
`…_max`, the busiest minute). The traffic is what the machines' daemons see their
pods send and receive, also inside the cluster, and is about a minute behind.
Usage and traffic are recorded separately, so the fields of one can be `null`
in a point. Nothing is recorded while a deployment has no pods. A deleted deployment's history can still be read. A deployment that
never existed has no points, instead of a `404`.

### `GET /pods/{namespace}/{pod}/logs/` — `deployments:read`

Plain-text pod logs. Query parameters: `tail_lines` (1–10000, default 100) and
`follow=true` to keep the response open and stream new lines.

## Public routes

A public route publishes `https://<subdomain>.<zone>` through a Cloudflare
tunnel linked to a machine. Creating one adds an ingress rule to the tunnel and
a proxied CNAME record; removing the last route for a hostname removes the
record.

### Route options

- `GET /deployments/{namespace}/{name}/public-route-options/` — `deployments:read` or `network:read`
- `GET /network/public-route-options/?machine_name={machine}` — `network:read`

```json
{"machines": [{"name": "pineapple", "tunnels": [{"id": "c0ffee…", "name": "home"}]}],
 "zones": [{"id": "zone123", "name": "example.com"}]}
```

### Deployment routes

`GET /deployments/{namespace}/{name}/public-routes/` — `deployments:read` or `network:read`

```json
{"status": "available",
 "routes_by_port": {"8080": [{"hostname": "web.example.com", "type": "http", "machine_name": "pineapple",
                              "tunnel_id": "c0ffee…", "path": null, "service_url": "http://10.43.0.12:8080",
                              "service_port": 8080}]}}
```

`status` is `available`, `not_configured` (Cloudflare isn't set up) or `unavailable`.

`POST /deployments/{namespace}/{name}/public-routes/` — `network:write`

| Field | |
| --- | --- |
| `machine_name`, `tunnel_id` | Required. A tunnel linked to that machine. |
| `zone_id` | Required. A zone from the options. |
| `subdomain` | Required. One DNS label. |
| `protocol` | Required. `http`, `https`, `tcp`, `ssh`, `rdp` or `smb`. |
| `service_port` | Required. A port the deployment's Service exposes. |
| `path` | Optional path prefix such as `/api` (HTTP and HTTPS only). |

Returns `201 {"hostname": "web.example.com", "url": "https://web.example.com"}`.

`DELETE /deployments/{namespace}/{name}/public-routes/` — `network:write` — with
a JSON body identifying the route, copied from the listing: `machine_name`,
`tunnel_id`, `hostname`, `service_url`, `service_port` and `path` (the route's
`path` value, if any). `204`.

### Machine port routes

For ports on a machine that aren't a deployment (from [`GET /network/`](#network)).

- `POST /network/public-routes/` — `network:write` — the same fields as a
  deployment route, plus `service_name` and `namespace` when the port belongs to
  a Kubernetes Service (as shown by `GET /network/`). `201`.
- `DELETE /network/public-routes/` — `network:write` — `machine_name`,
  `tunnel_id`, `hostname`, `service_url`, `service_port` and `path`. `204`.

## Automations

An automation has a **trigger**, optional **conditions** and one or more
**actions**, which run in order. The automation engine watches deployments
(every 20 seconds), machines and VMs (every 30 seconds) and turns what changes
into trigger events. Changes to deployments and VMs are made by the console,
so they show in the audit log with source `auto` and actor
`automation: <name>`.

### `GET /automations/` — `automations:read`

`{"automations": [ {…automation…} ]}`

### `GET /automations/{id}/` — `automations:read`

```json
{"id": "8b3e…", "version": 2, "name": "Scale web when busy", "description": "",
 "enabled": true, "cooldown_seconds": 600,
 "trigger": {"type": "deployment.metric", "namespace": "prod", "deployment": "web",
             "metric": "cpu_percent_of_limit", "op": "above", "threshold": 80, "for_seconds": 180},
 "conditions": {"match": "all", "items": [
   {"type": "time_window", "from": "08:00", "to": "22:00", "weekdays": [1,2,3,4,5], "timezone": "Europe/London"}]},
 "actions": [
   {"type": "deployment.scale", "mode": "increase", "amount": 1, "max": 6},
   {"type": "slack", "conversation_id": "C0123", "message": "Scaled {{ event.deployment }} to {{ deployments.prod.web.replicas }}"}],
 "last_triggered": "…", "last_run": "…", "last_skip": null,
 "runs": [{"id": "…", "cause": "…", "outcome": "succeeded", "dry_run": false,
           "started": "…", "finished": "…", "event": {…}, "steps": [{"type": "…", "outcome": "…", "message": "…"}]}]}
```

`runs` holds the last 50 runs, newest first. `last_skip` says why the last
event did not run the automation (cooldown or conditions).

### Triggers

| `type` | Fields | Fires when |
| --- | --- | --- |
| `schedule.once` | `at` (Unix seconds or ISO 8601 with an offset) | Once at that time, then the automation turns itself off |
| `schedule.interval` | `every` (seconds, at least 10) | Every so often |
| `schedule.cron` | `cron` (5 fields or `@hourly`, `@daily`, …), `timezone` | On the cron schedule |
| `deployment.status` | `namespace`, `deployment`, `from` [], `to` [] (`Healthy`, `Scaling Up`, `Scaling Down`, `Critical`, `Stopping`, `Stopped`) | The status changes |
| `deployment.metric` | `namespace`, `deployment`, `metric`, `op` (`above`/`below`), `threshold`, `for_seconds`, `repeat` | A metric crosses the threshold and stays there `for_seconds` |
| `deployment.health` | `namespace`, `deployment`, `event` (`failing`/`healthy`), `for_seconds` | The health check starts failing or recovers |
| `deployment.pods` | `namespace`, `deployment`, `event` (empty for any, `restarted`, `oom_killed`, `crash_loop`) | A container restarts, is OOM-killed or crash-loops |
| `deployment.rollout` | `namespace`, `deployment`, `event` (empty for any, `started`, `completed`, `failed`) | A rollout starts, completes or stalls |
| `deployment.lifecycle` | `namespace`, `event` (empty for any, `created`, `deleted`) | A deployment appears or disappears |
| `machine.connectivity` | `machine`, `event` (`offline`/`online`), `for_seconds` | A machine's daemon stops or starts answering |
| `machine.metric` | `machine`, `metric` (`cpu_usage`, `cpu_temp`, `memory_percent`, `storage_percent`), `op`, `threshold`, `for_seconds`, `repeat` | As for `deployment.metric` |
| `machine.rebooted` | `machine` | Uptime goes down |
| `vm.status` | `machine`, `vm`, `from` [], `to` [] (`running`, `paused`, `stopped`, `unknown`) | A VM's status changes |
| `webhook` | `regenerate_token` (optional, `true` to replace the URL) | `POST /hooks/automations/{token}/` is called; its JSON body is `event.payload` |
| `manual` | | Only when run by hand |
| `automation.finished` | `automation_id`, `outcome` (empty for any, `succeeded`, `failed`) | Another automation finishes a run |

Deployment metrics: `cpu_percent_of_limit`, `cpu_percent_of_request`,
`cpu_millicores`, `memory_percent_of_limit`, `memory_percent_of_request`,
`memory_mib`, `ready_replicas`, `unavailable_replicas`. `from`/`to` lists
left empty match any status. Leave `namespace`,
`deployment`, `machine` or `vm` empty to watch all of them. Without `repeat` a
threshold trigger fires once per crossing.

A `webhook` trigger's `token` is made for you and is the secret part of its
URL. Only its SHA-256 hash is stored, so the token is returned **once**, as
`trigger.token`, by the `POST /automations/` or `PUT /automations/{id}/` that
makes it; save it then. It is never returned by `GET` (or any other read), the
MCP server or the audit log. To get a new URL, `PUT` the automation with
`"trigger": {"type": "webhook", "regenerate_token": true}`; the old URL stops
working.

### Conditions

`{"match": "all" | "any", "items": [ … ]}`, each item one of:

- `{"type": "compare", "variable": "…", "op": "…", "value": …, "not": false}`.
  `op` is `equals`, `greater than`, `less than`, `greater than or equal`,
  `less than or equal`, `contains`, `starts with`, `ends with` or
  `regex match`.
- `{"type": "time_window", "from": "HH:MM", "to": "HH:MM", "weekdays": [1–7], "timezone": "…", "not": false}`.
  Monday is 1; a window may wrap past midnight.

Variables are dotted paths: `event.*` (what fired the trigger),
`deployments.<namespace>.<name>.*`, `machines.<name>.*`,
`vms.<machine>.<vm>.*`, `automation.*` and `time.hour`, `time.weekday`, ….
`event.deployment`, `event.machine` and `event.vm` are names (text); the
fields of what fired the trigger are on `event` itself, such as
`event.status`. Every variable and its type is listed in
`console/automation_variables.py`, which the automation builder uses to
suggest them.

### Actions

| `type` | Fields |
| --- | --- |
| `email` | `to`, `subject`, `body` |
| `slack` | `conversation_id`, `message` |
| `webhook` | `url`, `method` (`POST` by default), `body` (empty sends JSON with the automation, event and time) |
| `wait` | `seconds` (at most an hour) |
| `automation.toggle` | `automation_id`, `operation` (`enable`/`disable`) |
| `deployment.scale` | `mode` (`set`, `increase`, `decrease`), `amount`, `min`, `max` |
| `deployment.resources` | `resources`: 1–4 of `{"resource": "cpu"\|"memory", "kind": "requests"\|"limits", "mode": "set", "value": "500m"}` or `{…, "mode": "multiply", "value": 1.5, "max": "2"}` |
| `deployment.restart`, `deployment.stop`, `deployment.start`, `deployment.rollback` | |
| `deployment.set_env` | `name`, `value` (changing it restarts the pods) |
| `vm.power` | `machine`, `vm`, `operation` (`start`, `stop`, `restart`), `force` |

Deployment actions take `namespace` and `deployment`; leave them out to act
on the deployment that fired a `deployment.*` trigger. `vm.power` does the
same for a `vm.status` trigger. Text fields can use `{{ path }}` with the same
paths as conditions, such as `{{ event.deployment }}`. A failed step stops the
run.

#### Permissions for actions

The automation engine carries out deployment and VM actions itself, so a key
that creates, updates, runs (including dry runs) or enables an automation must
also hold the permissions its actions need; otherwise the request fails with
`403` and an error listing what is missing:

| Action | Also needs |
| --- | --- |
| `deployment.restart` | `deployments:write` or `restart_deployment` |
| Other `deployment.*` actions | `deployments:write` |
| `vm.power` | `vms:write` |
| `automation.toggle` with `operation` `enable` | The permissions of the automation it enables (and of any it enables in turn) |
| `email`, `slack`, `webhook`, `wait`, `automation.toggle` (`disable`) | Nothing more |

Disabling, clearing the history of and deleting automations need only
`automations:write`. People signed in to the web console are not limited by
key permissions.

### `POST /automations/` — `automations:write`

The automation as above, without `id`, `version`, `runs` or the timestamps.
`enabled` is optional and `false` by default. Returns `201` with the
automation (with `trigger.token` for a webhook trigger, this once). The older format (`trigger` of type `time`, `interval` or
`machines info refresh`, `condition` and `action`) is still accepted and
converted.

### `PUT /automations/{id}/` — `automations:write`

Replaces the definition and keeps the history (and the webhook URL, unless
`trigger.regenerate_token` is set). Returns the automation; `trigger.token` is
included only when a new webhook token was made.

### `POST /automations/{id}/run/` — `automations:write` (and the actions' permissions)

`{"dry_run": false}`. Runs the actions now, skipping the trigger, conditions
and cooldown, and returns `202`. With `"dry_run": true` it checks the
conditions against what is happening now and returns `200` with the run,
whose steps say what each action would do. Nothing is changed.

### Other automation actions — `automations:write`

- `POST /automations/{id}/enable/` (also needs the actions' permissions) and `disable/` → the automation
- `POST /automations/{id}/clear-error-logs/` → `{"runs": []}` (clears the run history)
- `DELETE /automations/{id}/` → `204`

## Network

### `GET /network/` — `network:read`

The data behind the console's Network page: for each machine, the ports it
exposes (including Kubernetes Services on the Kubernetes node) and the
Cloudflare routes pointing at them.

```json
{
  "cloudflare_configured": true,
  "errors": [],
  "machine_tunnels": {"pineapple": ["c0ffee…"]},
  "machine_exposed_port_services": {
    "pineapple": {
      "8080": {"name": "web-service", "k3_deployment_name": "web-deployment", "k3_namespace": "prod",
               "k3_service_name": "web-service", "ingress_type": "http",
               "ingress_rules": [{"tunnel_id": "c0ffee…", "ingress_type": "http",
                                  "ingress_rule": {"hostname": "web.example.com", "service": "http://10.43.0.12:8080"}}]}
    }
  }
}
```

## Settings

Secrets (tokens, keys, certificates) can be set but are never returned; the
response says whether they are configured. They are encrypted with
`CONSOLE_CREDENTIALS_ENCRYPTION_KEY`. A blank or missing secret field keeps
the saved value; `"clear_saved_credentials": true` removes saved secrets first.
If saved secrets can't be decrypted, changes are refused with `409` unless you
clear them.

### `GET /settings/` — `settings:read`

```json
{"kubernetes": {"api_server": "https://10.0.0.5:6443", "credentials_configured": true, "error": ""},
 "cloudflare": {"account_id": "abc123", "credentials_configured": true, "error": ""},
 "email": {"email_address": "alerts@example.com", "domain": "example.com", "credentials_configured": true, "error": ""}}
```

Each section is also at `GET /settings/kubernetes/`, `/settings/cloudflare/`
and `/settings/email/` (`settings:read`).

### Change and test — `settings:write`

`PUT` saves and returns `{"message": "…", …settings…}`. `POST …/test/` checks
the given values (merged with saved secrets) without saving and returns
`{"message": "…"}`, or `502` with the reason it failed.

| Endpoint | Fields |
| --- | --- |
| `PUT /settings/kubernetes/`, `POST /settings/kubernetes/test/` | `api_server` (required, `https://…:6443`), `token`, `ca_cert`, `client_cert`, `client_key` (cert and key together), `clear_saved_credentials` |
| `PUT /settings/cloudflare/`, `POST /settings/cloudflare/test/` | `account_id` (required), `api_token`, `clear_saved_credentials` |
| `PUT /settings/email/`, `POST /settings/email/test/` | `domain` (required), `email_address` (on that domain, or just the part before `@`), `api_key` (Resend), `clear_saved_credentials`; the test also needs `test_email`, the address to send the test to |

## API keys

You can only see and revoke your own keys. Apps you connected to the
[MCP server](MCP.md#sign-in-with-oauth-per-person) with OAuth are listed too,
with `"kind": "oauth"` (and `key_prefix` `oauth`); revoking one disconnects the app.

### `GET /api-keys/` — `api_keys:read`

`{"api_keys": [ {…key…} ]}` (the same shape as `api_key` in [`/me/`](#identity), revoked keys included).

### Create a key

`POST /api-keys/` — `api_keys:write`

```json
{"name": "Image build workflow", "permissions": ["restart_deployment"]}
```

Returns `201` with the key object plus `"key": "mdk_…"`, the only time the
raw key is shown. You can only grant permissions the calling key has
(`403` otherwise), and `audit_log:read` only as a superuser.

### `GET /api-keys/{id}/` — `api_keys:read`

### `DELETE /api-keys/{id}/` — `api_keys:write`

Revokes the key immediately (it can be the calling key). `204`.

## Audit log

Read-only. Needs `audit_log:read` **and** a superuser. There is no endpoint
that creates, changes or deletes entries; any other method returns `405` and
is itself logged. (The audit log is also read-only in the Django admin and is
not shown in the console.) Reading the audit log is recorded as
`audit_log.viewed`.

### `GET /audit-log/`

Newest first. Query parameters (all optional):

| Parameter | |
| --- | --- |
| `action` | Exact event name, e.g. `deployment.deleted` |
| `action_prefix` | e.g. `deployment.` for every deployment event |
| `actor` | Username |
| `source` | `ui`, `api` or `mcp` (the [MCP server](MCP.md)) |
| `outcome` | `success`, `failure` or `denied` |
| `target_type`, `target_id` | e.g. `deployment` and `prod/web-deployment` |
| `api_key_id` | Events made with one key |
| `since`, `until` | ISO 8601 date-times (`since` inclusive, `until` exclusive) |
| `limit` | 1–500, default 100 |
| `before` | Return entries older than this ID (use `next_before` to page) |

```sh
curl -G "$MD/audit-log/" -H "Authorization: Bearer $KEY" \
  --data-urlencode "action_prefix=deployment." --data-urlencode "since=2026-12-01T00:00:00Z"
```

```json
{
  "entries": [
    {"id": 2334, "timestamp": "2026-12-12T20:50:21.310+00:00",
     "action": "deployment.deleted", "description": "Deleted deployment web-deployment in prod",
     "outcome": "success", "source": "api", "actor": "aji", "user_id": 1, "api_key_id": 4,
     "target_type": "deployment", "target_id": "prod/web-deployment", "status_code": 204,
     "ip_address": "203.0.113.7", "user_agent": "curl/8.7.1", "metadata": {"method": "DELETE"}}
  ],
  "next_before": 2310
}
```

`next_before` is `null` on the last page. `metadata` holds the non-secret
input recorded for the event and, for failures, an `error` message.

### `GET /audit-log/{id}/`

One entry.

### Event names

Event names are `<area>.<what happened>`. Common ones:

| Area | Events |
| --- | --- |
| `auth` | `login`, `login_failed`, `logout`, `login_page_viewed` |
| `dashboard` | `viewed`, `data_loaded` |
| `machine` | `list_viewed`, `viewed`, `data_loaded`, `metrics_history_viewed`, `processes_viewed`, `created`, `deleted`, `tunnel_linked`, `tunnel_unlinked`, `iso_downloaded`, `shell_opened`, `shell_closed`, `shell_sessions_viewed` |
| `vm` | `list_viewed`, `viewed`, `created`, `started`, `stopped`, `restarted`, `deleted`, `session_created`, `session_closed`, `sessions_viewed`, `create_options_viewed`, `launch_form_viewed`, `launch_file_uploaded`, `launch_options_viewed`, `launched`, `launch_viewed`, `launch_cancelled`, `display_opened`, `shared_folder_viewed`, `shared_folder_set`, `shared_folder_deleted`, `shared_files_listed`, `shared_file_created`, `shared_file_uploaded`, `shared_file_downloaded`, `shared_file_moved`, `shared_file_deleted` |
| `service` | `list_viewed`, `list_loaded`, `viewed`, `data_loaded`, `logs_viewed`, `create_form_viewed`, `created`, `updated`, `deleted`, `started`, `stopped`, `restarted`, `enabled`, `disabled` (systemd services; only in the console) |
| `deployment` | `list_viewed`, `viewed`, `created`, `updated`, `health_check_updated`, `started`, `stopped`, `restarted`, `deleted`, `data_loaded`, `metrics_viewed`, `metrics_history_viewed`, `public_route_created`, `public_route_deleted`, `public_routes_viewed` |
| `pod` | `logs_viewed` |
| `automation` | `list_viewed`, `viewed`, `create_form_viewed`, `edit_form_viewed`, `created`, `updated`, `run`, `dry_run`, `webhook_called`, `webhook_regenerated`, `enabled`, `disabled`, `deleted`, `history_cleared` |
| `network` | `viewed`, `data_loaded`, `public_route_created`, `public_route_deleted`, `public_route_options_viewed` |
| `settings` | `viewed`, `<kubernetes\|cloudflare\|email>.viewed`, `.updated`, `.tested` |
| `api_key` | `list_viewed`, `viewed`, `created`, `revoked` |
| `audit_log` | `viewed`, `entry_viewed` |
| other | `api.identity_viewed`, `admin.used`, `page.not_found`, `request.method_not_allowed`, `legacy.request` (entries from before events existed) |

The full list is in `console/audit_events.py`.

---

## Endpoint summary

| Method | Path | Permission |
| --- | --- | --- |
| GET | `/me/` | any |
| GET, POST | `/machines/` | `machines:read`, `machines:write` |
| GET, DELETE | `/machines/{m}/` | `machines:read`, `machines:write` |
| GET | `/machines/{m}/metrics/history/` | `machines:read` |
| POST | `/machines/{m}/tunnels/` | `machines:write` |
| DELETE | `/machines/{m}/tunnels/{tunnel_id}/` | `machines:write` |
| POST | `/machines/{m}/isos/` | `vms:write` |
| GET, POST | `/machines/{m}/shell-sessions/` | `shell` |
| DELETE | `/machines/{m}/shell-sessions/{session_id}/` | `shell` |
| GET | `/launch-options/` | `vms:read` |
| POST | `/launches/` | `vms:write` |
| GET, DELETE | `/machines/{m}/vms/{vm}/launch/` | `vms:read`, `vms:write` |
| PUT | `/machines/{m}/vms/{vm}/launch/content/` | `vms:write` |
| GET | `/machines/{m}/vm-options/` | `vms:read` |
| GET, POST | `/machines/{m}/vms/` | `vms:read`, `vms:write` |
| GET, PATCH, DELETE | `/machines/{m}/vms/{vm}/` | `vms:read`, `vms:write` |
| POST | `/machines/{m}/vms/{vm}/start/`, `stop/`, `restart/` | `vms:write` |
| GET, POST | `/machines/{m}/vms/{vm}/sessions/` | `vms:read`, `vms:write` |
| DELETE | `/machines/{m}/vms/{vm}/sessions/{session_id}/` | `vms:write` |
| GET, PUT, DELETE | `/machines/{m}/vms/{vm}/shared-folder/` | `vms:read`, `vms:write` |
| GET, POST, PATCH, DELETE | `/machines/{m}/vms/{vm}/shared-folder/files/` | `vms:read`, `vms:write` |
| GET, PUT | `/machines/{m}/vms/{vm}/shared-folder/content/` | `vms:read`, `vms:write` |
| GET, POST | `/deployments/` | `deployments:read`, `deployments:write` |
| GET | `/images/inspect/` | `deployments:read` |
| GET, PATCH, DELETE | `/deployments/{ns}/{d}/` | `deployments:read`, `deployments:write` |
| POST | `/deployments/{ns}/{d}/start/`, `stop/` | `deployments:write` |
| POST | `/deployments/{ns}/{d}/restart/` | `deployments:write` or `restart_deployment` |
| GET | `/deployments/{ns}/{d}/metrics/`, `metrics/history/` | `deployments:read` |
| GET | `/deployments/{ns}/{d}/public-routes/` | `deployments:read` or `network:read` |
| POST, DELETE | `/deployments/{ns}/{d}/public-routes/` | `network:write` |
| GET | `/deployments/{ns}/{d}/public-route-options/` | `deployments:read` or `network:read` |
| GET | `/pods/{ns}/{pod}/logs/` | `deployments:read` |
| GET, POST | `/automations/` | `automations:read`, `automations:write` |
| GET, PUT, DELETE | `/automations/{id}/` | `automations:read`, `automations:write` |
| POST | `/automations/{id}/run/`, `enable/`, `disable/`, `clear-error-logs/` | `automations:write` |
| GET | `/network/` | `network:read` |
| GET | `/network/public-route-options/` | `network:read` |
| POST, DELETE | `/network/public-routes/` | `network:write` |
| GET | `/settings/` | `settings:read` |
| GET, PUT | `/settings/kubernetes/`, `/settings/cloudflare/`, `/settings/email/` | `settings:read`, `settings:write` |
| POST | `/settings/kubernetes/test/`, `/settings/cloudflare/test/`, `/settings/email/test/` | `settings:write` |
| GET, POST | `/api-keys/` | `api_keys:read`, `api_keys:write` |
| GET, DELETE | `/api-keys/{id}/` | `api_keys:read`, `api_keys:write` |
| GET | `/audit-log/`, `/audit-log/{id}/` | `audit_log:read` + superuser |
