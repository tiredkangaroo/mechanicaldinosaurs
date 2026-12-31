"""The MCP server's tools.

Each tool is a thin wrapper around one v1 API endpoint: calling the tool calls
that endpoint, so permissions, validation and audit events are exactly the
API's. Arguments named in the path template fill the URL; the rest become the
query string (GET) or the JSON body (other methods).
"""

import re

PATH_PARAM = re.compile(r"{(\w+)}")


class Tool:
    def __init__(self, name, title, description, method, path, *, params=None, required=(),
                 read_only=None, destructive=False, idempotent=None):
        self.name = name
        self.title = title
        self.description = description
        self.method = method
        self.path = path
        self.params = params or {}
        self.path_params = PATH_PARAM.findall(path)
        self.required = tuple(dict.fromkeys((*self.path_params, *required)))
        self.read_only = method == "GET" if read_only is None else read_only
        self.destructive = destructive
        self.idempotent = method in ("GET", "PUT", "DELETE") if idempotent is None else idempotent
        missing = set(self.required) - set(self.params)
        if missing:
            raise ValueError(f"{name}: no schema for {sorted(missing)}")

    def definition(self):
        annotations = {"title": self.title, "readOnlyHint": self.read_only, "openWorldHint": True}
        if not self.read_only:
            annotations["destructiveHint"] = self.destructive
            annotations["idempotentHint"] = self.idempotent
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": self.params,
                "required": list(self.required),
                "additionalProperties": False,
            },
            "annotations": annotations,
        }


# --- schema helpers ---------------------------------------------------------------

def string(description, **extra):
    return {"type": "string", "description": description, **extra}


def integer(description, **extra):
    return {"type": "integer", "description": description, **extra}


def number(description, **extra):
    return {"type": "number", "description": description, **extra}


def boolean(description):
    return {"type": "boolean", "description": description}


MACHINE = string("Machine name, as listed by list_machines.")
VM = string("VM name, as listed by list_vms.")
NAMESPACE = string("Kubernetes namespace.")
DEPLOYMENT = string("Deployment name, e.g. web-deployment (as listed by list_deployments).")
AUTOMATION_ID = string("Automation ID.")
AUTOMATION_FORMAT = (
    "Empty deployment/machine/VM targets in a trigger mean any; in an action they mean the one that fired "
    "the trigger. Triggers: schedule.once {at: unix or ISO 8601}; schedule.interval {every: seconds >= 10}; "
    "schedule.cron {cron, timezone}; deployment.status {namespace, deployment, from: [], to: [] of Healthy, "
    "Scaling Up, Scaling Down, Critical, Stopping, Stopped}; deployment.metric {namespace, deployment, metric: "
    "cpu_percent_of_limit|cpu_percent_of_request|cpu_millicores|memory_percent_of_limit|memory_percent_of_request|"
    "memory_mib|ready_replicas|unavailable_replicas, op: above|below, threshold, for_seconds, repeat}; "
    "deployment.health {namespace, deployment, event: failing|healthy, for_seconds}; deployment.pods {event: "
    "restarted|oom_killed|crash_loop|''}; deployment.rollout {event: started|completed|failed|''}; "
    "deployment.lifecycle {event: created|deleted|''}; machine.connectivity {machine, event: offline|online, "
    "for_seconds}; machine.metric {machine, metric: cpu_usage|cpu_temp|memory_percent|storage_percent, op, "
    "threshold, for_seconds, repeat}; machine.rebooted {machine}; vm.status {machine, vm, from, to of running|"
    "paused|stopped|unknown}; webhook {regenerate_token: true to replace the URL} (the URL token is returned "
    "only by the create or update that makes it, as trigger.token, and never read back); manual {}; automation.finished {automation_id, outcome: "
    "succeeded|failed|''}. Conditions: {match: all|any, items: [{type: compare, variable (e.g. event.to, "
    "deployments.<ns>.<name>.ready_replicas, machines.<name>.cpu_temp, vms.<machine>.<vm>.status), op: equals|"
    "greater than|less than|greater than or equal|less than or equal|contains|starts with|ends with|regex match, "
    "value, not} or {type: time_window, from: 'HH:MM', to: 'HH:MM', weekdays: [1-7], timezone}]}. Actions: "
    "email {to, subject, body}; slack {conversation_id, message}; webhook {url, method, body}; deployment.scale "
    "{namespace, deployment, mode: set|increase|decrease, amount, min, max}; deployment.resources {namespace, "
    "deployment, resources: [{resource: cpu|memory, kind: requests|limits, mode: set|multiply, value: quantity "
    "or factor, max}]}; deployment.restart|stop|start|rollback {namespace, deployment}; deployment.set_env "
    "{namespace, deployment, name, value}; vm.power {machine, vm, operation: start|stop|restart, force}; wait "
    "{seconds <= 3600}; automation.toggle {automation_id, operation: enable|disable}. Texts may use "
    "{{ event.<field> }} templates."
)
AUTOMATION_ACTION_PERMISSIONS = (
    "This key also needs the permissions of the automation's actions: deployments:update for deployment.*, "
    "vms:update for vm.power, and those of any "
    "automation an automation.toggle action enables; otherwise the call fails with 403."
)
AUTOMATION_PARAMS = {
    "name": string("Short name."),
    "description": string("Optional notes."),
    "trigger": {"type": "object", "description": "When it runs: {type, ...}."},
    "conditions": {"type": "object", "description": "Optional: {match, items}."},
    "actions": {"type": "array", "items": {"type": "object"}, "description": "What it does, in order: [{type, ...}]."},
    "cooldown_seconds": number("Least time between two triggered runs (default 0)."),
}
SESSION_ID = string("Session ID.")
FORCE = boolean("Power off immediately instead of shutting down cleanly. Default false.")
RESOURCES = {
    "type": "object",
    "description": 'CPU and memory, e.g. {"requests": {"cpu": "250m", "memory": "256Mi"}, '
                   '"limits": {"cpu": "1", "memory": "512Mi"}}.',
    "properties": {
        section: {
            "type": ["object", "null"],
            "properties": {"cpu": {"type": ["string", "null"]}, "memory": {"type": ["string", "null"]}},
            "additionalProperties": False,
        }
        for section in ("requests", "limits")
    },
    "additionalProperties": False,
}
ENV = {
    "type": ["object", "array"],
    "description": 'Environment variables: {"KEY": "value"} or [{"name": "KEY", "value": "value"}].',
}
PORTS = {
    "type": "array",
    "description": 'Port mappings, e.g. [{"container_port": 8080, "service_port": 80}]. '
                   "Creates a Kubernetes Service; [] removes it.",
    "items": {
        "type": "object",
        "properties": {"container_port": {"type": "integer"}, "service_port": {"type": "integer"}},
        "required": ["container_port", "service_port"],
    },
}
PULL_POLICY = {
    "type": ["string", "null"],
    "enum": ["IfNotPresent", "Always", "Never", None],
    "description": "Image pull policy.",
}
COMMAND = {
    "type": ["array", "string", "null"],
    "items": {"type": "string"},
    "description": 'Replaces the image\'s ENTRYPOINT, e.g. ["node", "server.js"]. Empty uses the image\'s own. '
                   "With a command but no args, the image's CMD isn't used either.",
}
ARGS = {
    "type": ["array", "string", "null"],
    "items": {"type": "string"},
    "description": "Arguments, replacing the image's CMD. Empty uses the image's own.",
}
HEALTH_CHECK = {
    "type": ["object", "null"],
    "description": 'A check that Kubernetes runs on each pod: {"type": "http", "path": "/health", "port": 8080}, '
                   '{"type": "tcp", "port": 5432} or {"type": "command", "command": ["pg_isready"]}. Failing pods get '
                   "no traffic. null removes it.",
    "properties": {
        "type": {"type": "string", "enum": ["http", "tcp", "command"]},
        "path": {"type": "string"},
        "port": {"type": "integer"},
        "command": {"type": ["array", "string"], "items": {"type": "string"}},
        "interval_seconds": {"type": "integer", "description": "Default 10."},
        "timeout_seconds": {"type": "integer", "description": "Default 5."},
        "retries": {"type": "integer", "description": "Failures in a row before it counts. Default 3."},
        "start_period_seconds": {"type": "integer", "description": "How long to wait before restarting. Default 0."},
        "restart": {"type": "boolean", "description": "Also restart containers that keep failing. Default false."},
    },
    "additionalProperties": False,
}
HEALTH_CHECK_URL = string(
    "An http(s) URL that must return 2xx while the deployment is up. Empty turns the check off.",
)
ROUTE_TARGET = {
    "machine_name": string("Machine whose linked Cloudflare tunnel carries the route."),
    "tunnel_id": string("Tunnel ID (from the route options)."),
}
ROUTE_CREATE = {
    **ROUTE_TARGET,
    "zone_id": string("Cloudflare zone ID (from the route options)."),
    "subdomain": string("One DNS label; the route is published at <subdomain>.<zone>."),
    "protocol": string("Protocol.", enum=["http", "https", "tcp", "ssh", "rdp", "smb"]),
    "service_port": integer("Port to publish."),
    "path": string("Optional path prefix such as /api (http and https only)."),
}
ROUTE_DELETE = {
    **ROUTE_TARGET,
    "hostname": string("Route hostname."),
    "service_url": string("The route's service_url, as listed."),
    "service_port": integer("The route's service_port, as listed."),
    "path": string("The route's path, if it has one."),
}
CLEAR_CREDENTIALS = boolean("Remove saved secrets first.")
KUBERNETES_SETTINGS = {
    "api_server": string("Kubernetes API URL, e.g. https://10.0.0.5:6443."),
    "token": string("Service account token. Blank keeps the saved one."),
    "ca_cert": string("CA certificate (PEM). Blank keeps the saved one."),
    "client_cert": string("Client certificate (PEM), used with client_key."),
    "client_key": string("Client key (PEM), used with client_cert."),
    "clear_saved_credentials": CLEAR_CREDENTIALS,
}
CLOUDFLARE_SETTINGS = {
    "account_id": string("Cloudflare account ID."),
    "api_token": string("Cloudflare API token. Blank keeps the saved one."),
    "clear_saved_credentials": CLEAR_CREDENTIALS,
}
EMAIL_SETTINGS = {
    "domain": string("Sending domain (verified in Resend)."),
    "email_address": string("Sender address on that domain, or just the part before @."),
    "api_key": string("Resend API key. Blank keeps the saved one."),
    "clear_saved_credentials": CLEAR_CREDENTIALS,
}
REGISTRY_ID = integer("Registry login ID, as listed by get_settings.")
REGISTRY_LOGIN = {
    "name": string("Name for this login. Default: the registry and path."),
    "registry": string("Registry host as in image names, e.g. ghcr.io, or docker.io for Docker Hub."),
    "path": string("Only for images below this path, e.g. an organization. Blank for the whole registry."),
    "username": string("Username."),
    "password": string("Password or access token. For ghcr.io, a classic personal access token with read:packages."),
}
APP_ID = integer("Connected app ID, as listed by list_apps.")
USER_ID = integer("User ID, as listed by list_users.")
INVITE_ID = integer("Invite ID, as listed by list_invites.")
PERMISSIONS = {
    "type": "array",
    "items": {"type": "string"},
    "description": "Permissions such as deployments:read: a sector and create, read, update or delete. "
                   "Only permissions the calling key has can be granted.",
}


def _deployment_path(suffix=""):
    return "/api/v1/deployments/{namespace}/{deployment}/" + suffix


DEPLOYMENT_ARGS = {"namespace": NAMESPACE, "deployment": DEPLOYMENT}
MACHINE_ARGS = {"machine": MACHINE}
USAGE_RANGE = string(
    "How far back. Points cover 1 minute (1h), 5 minutes (24h, the default) or 1 hour (7d, 30d).",
    enum=["1h", "24h", "7d", "30d"],
)
VM_ARGS = {"machine": MACHINE, "vm": VM}
VM_PATH = "/api/v1/machines/{machine}/vms/{vm}/"
SHARED_PATH = string("Path in the shared folder, e.g. tools/setup.sh.")


TOOLS = [
    Tool("whoami", "Who am I", "Show the user and API key this MCP connection acts as, and its permissions.",
         "GET", "/api/v1/me/"),

    # Machines
    Tool("list_machines", "List machines", "List the registered machines.", "GET", "/api/v1/machines/"),
    Tool("get_machine", "Get machine",
         "Get a machine's live info from its daemon (CPU, memory, disks, VMs, linked tunnels, shell sessions).",
         "GET", "/api/v1/machines/{machine}/", params=MACHINE_ARGS),
    Tool("get_machine_metrics_history", "Get machine metrics history",
         "Recorded CPU, temperature, memory and storage use of a machine over time, averages and peaks. "
         "Times without a point weren't recorded, for example because the machine was offline.",
         "GET", "/api/v1/machines/{machine}/metrics/history/", params={**MACHINE_ARGS, "range": USAGE_RANGE}),
    Tool("add_machine", "Add machine", "Register a machine running the machine daemon.",
         "POST", "/api/v1/machines/", params={
             "name": string("Machine name: letters, digits, - and _."),
             "hostport": string("Daemon address as host:port."),
             "secret_key": string("The daemon's secret key."),
         }, required=("name", "hostport", "secret_key"), idempotent=False),
    Tool("remove_machine", "Remove machine",
         "Unregister a machine from the console. Doesn't touch the machine itself.",
         "DELETE", "/api/v1/machines/{machine}/", params=MACHINE_ARGS, destructive=True),
    Tool("link_machine_tunnel", "Link tunnel to machine",
         "Link a Cloudflare tunnel (running on the machine) so public routes can use it.",
         "POST", "/api/v1/machines/{machine}/tunnels/", params={
             **MACHINE_ARGS,
             "tunnel_id": string("Cloudflare tunnel ID."),
             "name": string("Optional display name."),
         }, required=("tunnel_id",)),
    Tool("unlink_machine_tunnel", "Unlink tunnel from machine", "Unlink a Cloudflare tunnel from a machine.",
         "DELETE", "/api/v1/machines/{machine}/tunnels/{tunnel_id}/",
         params={**MACHINE_ARGS, "tunnel_id": string("Cloudflare tunnel ID.")}, destructive=True),
    Tool("download_iso", "Download boot image",
         "Start downloading a boot image (ISO) onto a machine, for creating VMs.",
         "POST", "/api/v1/machines/{machine}/isos/",
         params={**MACHINE_ARGS, "url": string("http(s) URL of the image.")}, required=("url",)),

    # Shell sessions
    Tool("list_shell_sessions", "List shell sessions", "List shell sessions on a machine.",
         "GET", "/api/v1/machines/{machine}/shell-sessions/", params=MACHINE_ARGS),
    Tool("create_shell_session", "Create shell session",
         "Create a shell session on a machine. Connect a WebSocket to the returned websocket_url "
         "(it carries a one-time claim token) within claim_within_seconds to use it.",
         "POST", "/api/v1/machines/{machine}/shell-sessions/", params=MACHINE_ARGS),
    Tool("close_shell_session", "Close shell session", "Disconnect and remove a shell session.",
         "DELETE", "/api/v1/machines/{machine}/shell-sessions/{session_id}/",
         params={**MACHINE_ARGS, "session_id": SESSION_ID}, destructive=True),

    # Virtual machines
    Tool("get_vm_options", "Get VM options",
         "What a new VM on this machine can use: boot files and CPU, memory and disk limits.",
         "GET", "/api/v1/machines/{machine}/vm-options/", params=MACHINE_ARGS),
    Tool("list_vms", "List VMs", "List the VMs on a machine.",
         "GET", "/api/v1/machines/{machine}/vms/", params=MACHINE_ARGS),
    Tool("get_vm", "Get VM", "Get a VM's details and remote sessions.", "GET", VM_PATH, params=VM_ARGS),
    Tool("create_vm", "Create VM", "Create a VM on a machine. Waits until the daemon has created it.",
         "POST", "/api/v1/machines/{machine}/vms/", params={
             **MACHINE_ARGS,
             "name": string("VM name, no spaces or slashes."),
             "vcpus": integer("Number of virtual CPUs.", minimum=1),
             "memory_mb": number("Memory in MB."),
             "disk_gb": number("Disk size in GB."),
             "boot_file": string("Boot image, one of get_vm_options' boot_files."),
             "graphics_type": string("Optional display type, e.g. vnc."),
         }, required=("name", "vcpus", "memory_mb", "disk_gb", "boot_file"), idempotent=False),
    Tool("update_vm", "Update VM",
         "Change a stopped VM's configuration; only pass what changes. The disk can only grow, which can't be undone.",
         "PATCH", VM_PATH, params={
             **VM_ARGS,
             "vcpus": integer("Number of virtual CPUs.", minimum=1),
             "memory_mib": integer("Memory in MiB, as get_vm shows it.", minimum=128),
             "disk_gib": integer("Disk size in GiB, at least what get_vm shows.", minimum=1),
             "boot_file": string("Boot image, one of get_vm_options' boot_files."),
             "graphics_type": string("Display type.", enum=["vnc", "spice"]),
         }, idempotent=True),
    Tool("delete_vm", "Delete VM", "Delete a VM and its disk. This can't be undone.",
         "DELETE", VM_PATH, params=VM_ARGS, destructive=True),
    Tool("start_vm", "Start VM", "Start a VM.", "POST", VM_PATH + "start/", params=VM_ARGS, idempotent=True),
    Tool("stop_vm", "Stop VM", "Shut down a VM.", "POST", VM_PATH + "stop/",
         params={**VM_ARGS, "force": FORCE}, destructive=True, idempotent=True),
    Tool("restart_vm", "Restart VM", "Restart a VM.", "POST", VM_PATH + "restart/",
         params={**VM_ARGS, "force": FORCE}, destructive=True),
    Tool("list_vm_sessions", "List VM sessions", "List remote display sessions for a VM.",
         "GET", VM_PATH + "sessions/", params=VM_ARGS),
    Tool("create_vm_session", "Create VM session",
         "Create a remote display session for a VM; connect a VNC/SPICE client to proxy_hostport "
         "within claim_within_seconds to use it. With browser, connect a VNC-over-WebSocket client "
         "such as noVNC to the returned one-time websocket_url instead.",
         "POST", VM_PATH + "sessions/", params={
             **VM_ARGS, "browser": boolean("Make a session for a WebSocket client. Default false."),
         }),
    Tool("close_vm_session", "Close VM session", "Disconnect and remove a VM remote session.",
         "DELETE", VM_PATH + "sessions/{session_id}/",
         params={**VM_ARGS, "session_id": SESSION_ID}, destructive=True),

    # Quick launch
    Tool("get_launch_options", "Get quick launch options",
         "Quick launch: the systems each machine can launch already set up (Ubuntu, Debian, Fedora, Windows), whether "
         "they are ready or have to be installed first, and the launches that have no VM yet.",
         "GET", "/api/v1/launch-options/"),
    Tool("launch_vm", "Quick launch VM",
         "Quick launch: make a VM whose system is already set up and logged in, and have it download files into its "
         "Downloads folder. Returns at once; follow it with get_vm_launch. The first launch of Windows on a "
         "machine takes about an hour, of a Linux desktop about 10 minutes, later ones a few minutes at most.",
         "POST", "/api/v1/launches/", params={
             "os": string("System ID from get_launch_options, e.g. debian-13 or windows-11."),
             "urls": {"type": "array", "items": {"type": "string"}, "description": "http(s) URLs of files to download, at most 20."},
             "desktop": boolean("Linux with a desktop and a browser instead of a text console. Default false."),
             "arch": string("Architecture the machine must have.", enum=["amd64", "arm64"]),
             "machine": string("Machine to use. Leave out to have one chosen."),
             "name": string("VM name. Leave out to have one chosen."),
             "vcpus": integer("vCPUs. Leave out for a sensible number.", minimum=1),
             "memory_mib": integer("Memory in MiB. Leave out for a sensible size.", minimum=1),
             "disk_gib": integer("Disk size in GiB. Leave out for a sensible size.", minimum=1),
             "accept_windows_license": boolean("Must be true for Windows. Only set it if the user accepts Microsoft's evaluation license terms."),
         }, required=("os",)),
    Tool("get_vm_launch", "Get VM quick launch",
         "How quick launching a VM is going (preparing, starting, downloading, ready or failed), and each file's result.",
         "GET", VM_PATH + "launch/", params=VM_ARGS),
    Tool("cancel_vm_launch", "Cancel VM quick launch",
         "Cancel a quick launch that has no VM yet. If it has one, use delete_vm.",
         "DELETE", VM_PATH + "launch/", params=VM_ARGS, destructive=True),

    # Shared folders
    Tool("get_vm_shared_folder", "Get VM shared folder",
         "A VM's shared folder: whether it has one, its size limit and use, and (with vms:update) the "
         "commands that connect the VM to it.",
         "GET", VM_PATH + "shared-folder/", params=VM_ARGS),
    Tool("set_vm_shared_folder", "Set up VM shared folder",
         "Give a VM a shared folder, or change the size limit of the one it has. Its files are kept by "
         "Mechanical Dinosaurs and are available inside the VM as a network drive.",
         "PUT", VM_PATH + "shared-folder/", params={
             **VM_ARGS, "max_gib": integer("Size limit in GiB, 1 to 2048.", minimum=1, maximum=2048),
         }, required=("max_gib",)),
    Tool("delete_vm_shared_folder", "Delete VM shared folder",
         "Delete a VM's shared folder and every file in it. This can't be undone.",
         "DELETE", VM_PATH + "shared-folder/", params=VM_ARGS, destructive=True),
    Tool("list_vm_shared_files", "List VM shared files", "List one folder of a VM's shared folder.",
         "GET", VM_PATH + "shared-folder/files/", params={
             **VM_ARGS, "path": string("Folder to list, e.g. tools/bin. Leave out for the top."),
         }),
    Tool("read_vm_shared_file", "Read VM shared file", "Read a text file from a VM's shared folder.",
         "GET", VM_PATH + "shared-folder/content/", params={**VM_ARGS, "path": SHARED_PATH}, required=("path",)),
    Tool("create_vm_shared_file", "Create VM shared file",
         "Create a folder, or a text file (replacing any file at that path), in a VM's shared folder.",
         "POST", VM_PATH + "shared-folder/files/", params={
             **VM_ARGS, "path": SHARED_PATH,
             "type": string("What to create.", enum=["file", "directory"]),
             "content": string("The file's text, up to 2 MB."),
         }, required=("path", "type"), destructive=True),
    Tool("move_vm_shared_file", "Move VM shared file",
         "Rename or move a file or folder in a VM's shared folder. Never replaces anything.",
         "PATCH", VM_PATH + "shared-folder/files/", params={
             **VM_ARGS, "path": SHARED_PATH, "new_path": string("The new path."),
         }, required=("path", "new_path")),
    Tool("delete_vm_shared_file", "Delete VM shared file",
         "Delete a file, or a folder and everything in it, from a VM's shared folder. This can't be undone.",
         "DELETE", VM_PATH + "shared-folder/files/", params={**VM_ARGS, "path": SHARED_PATH},
         required=("path",), destructive=True),

    # Deployments
    Tool("list_deployments", "List deployments", "List Kubernetes deployments with their status.",
         "GET", "/api/v1/deployments/"),
    Tool("get_deployment", "Get deployment",
         "Get a deployment's containers, environment, ports, service, pods and health.",
         "GET", _deployment_path(), params=DEPLOYMENT_ARGS),
    Tool("inspect_image", "Inspect image",
         "Look up a container image without pulling it (private ones with the saved registry login): its architectures and whether the cluster's nodes "
         "can run it, and its default ports, command, args and health check.",
         "GET", "/api/v1/images/inspect/", params={"image": string("Container image, e.g. nginx:1.27.")},
         required=("image",)),
    Tool("create_deployment", "Create deployment",
         "Create a Kubernetes deployment (named <name>-deployment), and a Service if ports are given.",
         "POST", "/api/v1/deployments/", params={
             "name": string("Lowercase letters, digits and -, at most 50 characters."),
             "image": string("Container image, e.g. nginx:1.27."),
             "namespace": string("Kubernetes namespace. Default: default."),
             "replicas": integer("Number of pods. Default 1.", minimum=1),
             "image_pull_policy": PULL_POLICY,
             "resources": RESOURCES,
             "env": ENV,
             "ports": PORTS,
             "expose_externally": boolean("Make the Service a LoadBalancer instead of ClusterIP."),
             "persistent_storage": {
                 "type": "object",
                 "description": 'Persistent volume, e.g. {"size": "1Gi", "mount_path": "/data"}.',
                 "properties": {"size": {"type": "string"}, "mount_path": {"type": "string"}},
             },
             "command": COMMAND,
             "args": ARGS,
             "health_check": HEALTH_CHECK,
             "health_check_url": HEALTH_CHECK_URL,
         }, required=("name", "image"), idempotent=False),
    Tool("update_deployment", "Update deployment",
         "Change a deployment. Only the fields given change; ports and env replace the existing lists.",
         "PATCH", _deployment_path(), params={
             **DEPLOYMENT_ARGS,
             "replicas": integer("Number of pods.", minimum=1),
             "strategy": string("Rollout strategy.", enum=["RollingUpdate", "Recreate"]),
             "image": string("New container image."),
             "image_pull_policy": PULL_POLICY,
             "resources": RESOURCES,
             "ports": PORTS,
             "env": ENV,
             "command": COMMAND,
             "args": ARGS,
             "health_check": HEALTH_CHECK,
             "health_check_url": HEALTH_CHECK_URL,
         }, idempotent=True),
    Tool("delete_deployment", "Delete deployment",
         "Delete a deployment and its Service (a persistent volume claim is kept).",
         "DELETE", _deployment_path(), params=DEPLOYMENT_ARGS, destructive=True),
    Tool("start_deployment", "Start deployment", "Scale a stopped deployment back to its previous replica count.",
         "POST", _deployment_path("start/"), params=DEPLOYMENT_ARGS, idempotent=True),
    Tool("stop_deployment", "Stop deployment", "Scale a deployment to 0 pods, remembering its replica count.",
         "POST", _deployment_path("stop/"), params=DEPLOYMENT_ARGS, destructive=True, idempotent=True),
    Tool("restart_deployment", "Restart deployment", "Rolling restart of a deployment's pods.",
         "POST", _deployment_path("restart/"), params=DEPLOYMENT_ARGS),
    Tool("get_deployment_metrics", "Get deployment metrics",
         "Current CPU and memory use summed over the deployment's pods (needs metrics-server).",
         "GET", _deployment_path("metrics/"), params=DEPLOYMENT_ARGS),
    Tool("get_deployment_metrics_history", "Get deployment metrics history",
         "Recorded CPU, memory and network use over time, averages and peaks, summed over the deployment's pods. "
         "Times without a point, and nulls in one, weren't recorded.",
         "GET", _deployment_path("metrics/history/"), params={**DEPLOYMENT_ARGS, "range": USAGE_RANGE}),
    Tool("get_pod_logs", "Get pod logs", "Get the last lines of a pod's logs.",
         "GET", "/api/v1/pods/{namespace}/{pod}/logs/", params={
             "namespace": NAMESPACE,
             "pod": string("Pod name, as listed by get_deployment."),
             "tail_lines": integer("Lines to return, 1 to 10000. Default 100.", minimum=1, maximum=10000),
         }),

    # Public routes
    Tool("list_deployment_public_routes", "List deployment public routes",
         "List the public (Cloudflare tunnel) routes of a deployment, by service port.",
         "GET", _deployment_path("public-routes/"), params=DEPLOYMENT_ARGS),
    Tool("get_deployment_public_route_options", "Get public route options",
         "Machines with linked tunnels, and Cloudflare zones, that a deployment route can use.",
         "GET", _deployment_path("public-route-options/"), params=DEPLOYMENT_ARGS),
    Tool("add_deployment_public_route", "Add deployment public route",
         "Publish a deployment's service port at https://<subdomain>.<zone> through a Cloudflare tunnel.",
         "POST", _deployment_path("public-routes/"), params={**DEPLOYMENT_ARGS, **ROUTE_CREATE},
         required=("machine_name", "tunnel_id", "zone_id", "subdomain", "protocol", "service_port"),
         idempotent=False),
    Tool("remove_deployment_public_route", "Remove deployment public route",
         "Remove a deployment's public route. Copy the fields from list_deployment_public_routes.",
         "DELETE", _deployment_path("public-routes/"), params={**DEPLOYMENT_ARGS, **ROUTE_DELETE},
         required=("machine_name", "tunnel_id", "hostname", "service_url", "service_port"), destructive=True),
    Tool("get_network", "Get network", "Machines, their open ports and Kubernetes services, and public routes.",
         "GET", "/api/v1/network/"),
    Tool("get_network_public_route_options", "Get machine route options",
         "Tunnels and zones a route for one machine's port can use.",
         "GET", "/api/v1/network/public-route-options/",
         params={"machine_name": string("Machine name.")}, required=("machine_name",)),
    Tool("add_network_public_route", "Add machine public route",
         "Publish a port on a machine (not a deployment) through a Cloudflare tunnel.",
         "POST", "/api/v1/network/public-routes/", params={
             **ROUTE_CREATE,
             "service_name": string("Kubernetes Service name, if the port belongs to one (see get_network)."),
             "namespace": string("That Service's namespace."),
         }, required=("machine_name", "tunnel_id", "zone_id", "subdomain", "protocol", "service_port"),
         idempotent=False),
    Tool("remove_network_public_route", "Remove machine public route",
         "Remove a machine port's public route. Copy the fields from get_network.",
         "DELETE", "/api/v1/network/public-routes/", params=ROUTE_DELETE,
         required=("machine_name", "tunnel_id", "hostname", "service_url", "service_port"), destructive=True),

    # Automations
    Tool("list_automations", "List automations", "List automations.", "GET", "/api/v1/automations/"),
    Tool("get_automation", "Get automation", "Get an automation, including its recent runs.",
         "GET", "/api/v1/automations/{automation_id}/", params={"automation_id": AUTOMATION_ID}),
    Tool("create_automation", "Create automation",
         "Create an automation: when the trigger fires and the conditions hold, run the actions in order. "
         + AUTOMATION_ACTION_PERMISSIONS + " " + AUTOMATION_FORMAT,
         "POST", "/api/v1/automations/", params={
             **AUTOMATION_PARAMS,
             "enabled": boolean("Turn it on straight away (default false)."),
         }, required=("name", "trigger", "actions"), idempotent=False),
    Tool("update_automation", "Update automation",
         "Replace an automation's name, trigger, conditions, actions and cooldown, keeping its history "
         "and whether it is enabled. Send every field, as for create_automation. " + AUTOMATION_ACTION_PERMISSIONS
         + " " + AUTOMATION_FORMAT,
         "PUT", "/api/v1/automations/{automation_id}/", params={
             "automation_id": AUTOMATION_ID, **AUTOMATION_PARAMS,
         }, required=("automation_id", "name", "trigger", "actions"), idempotent=True),
    Tool("run_automation", "Run automation",
         "Run an automation's actions now, skipping its trigger, conditions and cooldown. With dry_run, "
         "check the conditions and describe what each action would do without doing it, and return that run. "
         + AUTOMATION_ACTION_PERMISSIONS,
         "POST", "/api/v1/automations/{automation_id}/run/", params={
             "automation_id": AUTOMATION_ID,
             "dry_run": boolean("Only describe what would happen."),
         }, required=("automation_id",), idempotent=False),
    Tool("enable_automation", "Enable automation", "Enable an automation. " + AUTOMATION_ACTION_PERMISSIONS,
         "POST", "/api/v1/automations/{automation_id}/enable/", params={"automation_id": AUTOMATION_ID},
         idempotent=True),
    Tool("disable_automation", "Disable automation", "Disable an automation.",
         "POST", "/api/v1/automations/{automation_id}/disable/", params={"automation_id": AUTOMATION_ID},
         idempotent=True),
    Tool("clear_automation_error_logs", "Clear automation history", "Clear an automation's run history.",
         "POST", "/api/v1/automations/{automation_id}/clear-error-logs/",
         params={"automation_id": AUTOMATION_ID}, destructive=True, idempotent=True),
    Tool("delete_automation", "Delete automation", "Delete an automation.",
         "DELETE", "/api/v1/automations/{automation_id}/", params={"automation_id": AUTOMATION_ID},
         destructive=True),

    # Settings
    Tool("list_network_log", "Read network log",
         "Which hosts the machines' services and deployments talked to, newest first, 100 at a time.",
         "GET", "/api/v1/network-log/",
         params={
             "q": string("Part of a host or IP address, or a port."),
             "filters": string(
                 'JSON list of up to 20 filters, such as [{"field": "machine", "op": "any", "values": ["pi"]}]. '
                 "Fields: machine, source (deployment/<namespace>/<name> or service//<name>), direction (in or out), "
                 "protocol, domain, ip, port. Ops: any, none; for domain and ip also contains, excludes."
             ),
             "match": string("Whether all filters must match, or any.", enum=["all", "any"]),
             "internal": string("1 to include traffic within private networks.", enum=["0", "1"]),
             "before": string("`next` from the previous page."),
         }),
    Tool("get_settings", "Get settings",
         "Kubernetes, Cloudflare and email settings, and registry logins. Secrets are never returned, only whether they're set.",
         "GET", "/api/v1/settings/"),
    Tool("update_kubernetes_settings", "Update Kubernetes settings", "Save the Kubernetes connection.",
         "PUT", "/api/v1/settings/kubernetes/", params=KUBERNETES_SETTINGS, required=("api_server",),
         destructive=True),
    Tool("test_kubernetes_settings", "Test Kubernetes settings",
         "Check a Kubernetes connection without saving it (blank secrets use the saved ones).",
         "POST", "/api/v1/settings/kubernetes/test/", params=KUBERNETES_SETTINGS, required=("api_server",),
         read_only=True, idempotent=True),
    Tool("update_cloudflare_settings", "Update Cloudflare settings", "Save the Cloudflare account.",
         "PUT", "/api/v1/settings/cloudflare/", params=CLOUDFLARE_SETTINGS, required=("account_id",),
         destructive=True),
    Tool("test_cloudflare_settings", "Test Cloudflare settings",
         "Check Cloudflare credentials without saving them (a blank token uses the saved one).",
         "POST", "/api/v1/settings/cloudflare/test/", params=CLOUDFLARE_SETTINGS, required=("account_id",),
         read_only=True, idempotent=True),
    Tool("update_email_settings", "Update email settings", "Save the email (Resend) settings.",
         "PUT", "/api/v1/settings/email/", params=EMAIL_SETTINGS, required=("domain",), destructive=True),
    Tool("test_email_settings", "Send test email",
         "Send a test email with the given settings (blank key uses the saved one) without saving them.",
         "POST", "/api/v1/settings/email/test/",
         params={**EMAIL_SETTINGS, "test_email": string("Address to send the test email to.")},
         required=("domain", "test_email"), read_only=False, idempotent=False),
    Tool("create_registry_login", "Add registry login",
         "Save a container registry login, so that deployments can use private images.",
         "POST", "/api/v1/settings/registries/", params=REGISTRY_LOGIN,
         required=("registry", "username", "password")),
    Tool("update_registry_login", "Update registry login",
         "Change a registry login. A new registry or username needs the password again.",
         "PATCH", "/api/v1/settings/registries/{registry_id}/",
         params={"registry_id": REGISTRY_ID, **REGISTRY_LOGIN}, destructive=True, idempotent=True),
    Tool("delete_registry_login", "Delete registry login",
         "Delete a registry login. What runs keeps running, but its images can't be pulled again.",
         "DELETE", "/api/v1/settings/registries/{registry_id}/", params={"registry_id": REGISTRY_ID},
         destructive=True),
    Tool("test_registry_login", "Test registry login",
         "Check a registry login without saving it, or a saved one by its registry_id.",
         "POST", "/api/v1/settings/registries/test/",
         params={"registry_id": REGISTRY_ID, **REGISTRY_LOGIN,
                 "image": string("Also check that it can read this image, e.g. ghcr.io/me/app:1.0.")},
         read_only=True, idempotent=True),

    # API keys
    Tool("list_api_keys", "List API keys", "List your API keys, revoked ones included.",
         "GET", "/api/v1/api-keys/"),
    Tool("get_api_key", "Get API key", "Get one of your API keys.",
         "GET", "/api/v1/api-keys/{key_id}/", params={"key_id": integer("API key ID.")}),
    Tool("create_api_key", "Create API key",
         "Create an API key for your account. The raw key is returned only once.",
         "POST", "/api/v1/api-keys/", params={"name": string("What the key is for."), "permissions": PERMISSIONS},
         required=("name", "permissions"), idempotent=False),
    Tool("update_api_key", "Update API key",
         "Rename one of your API keys, or replace its permissions. What it loses, keys it created lose too.",
         "PATCH", "/api/v1/api-keys/{key_id}/",
         params={"key_id": integer("API key ID."), "name": string("New name."), "permissions": PERMISSIONS},
         destructive=True, idempotent=True),
    Tool("revoke_api_key", "Revoke API key",
         "Revoke one of your API keys, and the keys it created, immediately. Revoking the key this connection uses ends its access.",
         "DELETE", "/api/v1/api-keys/{key_id}/", params={"key_id": integer("API key ID.")}, destructive=True),

    # Connected apps
    Tool("list_apps", "List connected apps", "List the apps you connected by signing in, which can include this one.",
         "GET", "/api/v1/apps/"),
    Tool("get_app", "Get connected app", "Get one of your connected apps.",
         "GET", "/api/v1/apps/{key_id}/", params={"key_id": APP_ID}),
    Tool("update_app", "Update connected app", "Replace what one of your connected apps can do.",
         "PATCH", "/api/v1/apps/{key_id}/", params={"key_id": APP_ID, "permissions": PERMISSIONS},
         required=("permissions",), destructive=True, idempotent=True),
    Tool("disconnect_app", "Disconnect app",
         "Disconnect one of your connected apps, and revoke the API keys it created.",
         "DELETE", "/api/v1/apps/{key_id}/", params={"key_id": APP_ID}, destructive=True),

    # Users
    Tool("list_users", "List users", "List the console's users and what they can do.", "GET", "/api/v1/users/"),
    Tool("get_user", "Get user", "Get one user.", "GET", "/api/v1/users/{user_id}/", params={"user_id": USER_ID}),
    Tool("list_invites", "List invites", "List the people who were invited and have no account yet.",
         "GET", "/api/v1/users/invites/"),
    Tool("invite_user", "Invite user",
         "Email someone a link to make their account, with their own username and password. It works once, for "
         "7 days. Without permissions they can sign in but do nothing.",
         "POST", "/api/v1/users/invites/",
         params={"email": string("Email address to send the invite to."), "permissions": PERMISSIONS},
         required=("email",), idempotent=False),
    Tool("resend_invite", "Send invite again", "Email an invite again, with a new link. The earlier link stops working.",
         "POST", "/api/v1/users/invites/{invite_id}/resend/", params={"invite_id": INVITE_ID}, idempotent=False),
    Tool("withdraw_invite", "Withdraw invite", "Delete an invite, so that its link stops working.",
         "DELETE", "/api/v1/users/invites/{invite_id}/", params={"invite_id": INVITE_ID}, destructive=True),
    Tool("update_user", "Update user",
         "Change a user's name, email address, password or permissions; only what is sent changes. Permissions they lose are "
         "taken from their API keys and apps too. Works for users who can do nothing that this key can't.",
         "PATCH", "/api/v1/users/{user_id}/",
         params={"user_id": USER_ID, "username": string("New name to sign in with."),
                 "email": string("New email address."),
                 "password": string("New password."), "permissions": PERMISSIONS},
         destructive=True, idempotent=True),
    Tool("deactivate_user", "Deactivate user", "Stop a user from signing in, and delete their API keys and apps.",
         "POST", "/api/v1/users/{user_id}/deactivate/", params={"user_id": USER_ID}, destructive=True, idempotent=True),
    Tool("activate_user", "Reactivate user", "Let a deactivated user sign in again. Their API keys don't come back.",
         "POST", "/api/v1/users/{user_id}/activate/", params={"user_id": USER_ID}, idempotent=True),
    Tool("delete_user", "Delete user", "Delete a user with their API keys and apps. The audit log stays.",
         "DELETE", "/api/v1/users/{user_id}/", params={"user_id": USER_ID}, destructive=True),

    # Audit log (read-only)
    Tool("list_audit_log", "Read audit log",
         "Read the audit log, newest first. Pass next_before from a result as before to get older entries.",
         "GET", "/api/v1/audit-log/", params={
             "action": string("Exact event name, e.g. deployment.viewed."),
             "action_prefix": string("Event name prefix, e.g. deployment."),
             "actor": string("Username."),
             "source": string("Where it came from.", enum=["ui", "api", "mcp"]),
             "outcome": string("Outcome.", enum=["success", "failure", "denied"]),
             "target_type": string("Target type, e.g. deployment or machine."),
             "target_id": string("Target ID, e.g. prod/web-deployment."),
             "api_key_id": integer("API key ID."),
             "since": string("Only entries at or after this ISO 8601 time."),
             "until": string("Only entries before this ISO 8601 time."),
             "before": integer("Only entries with a smaller ID (for paging)."),
             "limit": integer("Entries to return, 1 to 500. Default 100.", minimum=1, maximum=500),
         }),
    Tool("get_audit_log_entry", "Get audit log entry", "Get one audit log entry.",
         "GET", "/api/v1/audit-log/{entry_id}/", params={"entry_id": integer("Entry ID.")}),
]

TOOLS_BY_NAME = {tool.name: tool for tool in TOOLS}
