"""Which audit event each route records.

``EVENTS`` maps a URL name to either an :class:`Event`, a dict of HTTP method
to Event (``"*"`` matches any other method), or a callable
``(request, data) -> Event`` for routes whose meaning depends on the input.

Description and target templates can use the route's URL kwargs, any listed
``fields`` taken from the request body, and context added by the view with
``audit.annotate(request, context=...)``. Never list a secret field here.

``console.tests.AuditEventRegistryTests`` fails if a route is missing.
"""

from .audit import Event


def _settings_event(kind, label, fields):
    def event(request, data):
        if (data.get("action") or "save") == "test":
            return Event(
                f"settings.{kind}.tested",
                f"Tested the {label} connection",
                "settings", kind, fields=fields,
            )
        return Event(
            f"settings.{kind}.updated",
            f"Updated {label} settings",
            "settings", kind, fields=fields,
        )
    return event


def _service_action_event(request, data):
    from .services_views import ACTIONS
    done = ACTIONS.get(str(data.get("action")))
    if done is None:
        return Event("service.unknown_action", "Sent an unknown action for service {service_name} on machine {machine_name}", *SERVICE)
    return Event(f"service.{done}", f"{done.capitalize()} service {{service_name}} on machine {{machine_name}}", *SERVICE)


KUBERNETES_FIELDS = ("action", "api_server", "clear_saved_credentials")
CLOUDFLARE_FIELDS = ("action", "account_id", "clear_saved_credentials")
REGISTRY_FIELDS = ("name", "registry", "path", "username")
EMAIL_FIELDS = ("action", "email_address", "domain", "test_email", "clear_saved_credentials")

DEPLOYMENT = ("deployment", "{namespace}/{deployment_name}")
MACHINE = ("machine", "{machine_name}")
VM = ("vm", "{machine_name}/{vm_name}")
REGISTRY = ("settings", "registry/{registry_id}")
SERVICE = ("service", "{machine_name}/{service_name}")
AUTOMATION = ("automation", "{automation_id}")
USER = ("user", "{user_id}")
INVITE = ("invite", "{invite_id}")
RECORD = ("database", "{table}/{pk}")

DEPLOY_FIELDS = (
    "name", "namespace", "image", "replicas", "image_pull_policy", "ports",
    "expose_externally", "health_check_url", "use_persistent_storage",
    "storage_size", "storage_mount_path", "persistent_storage",
    "cpuResourceRequest", "memoryResourceRequest", "cpuResourceLimit",
    "memoryResourceLimit", "resources",
)
UPDATE_DEPLOYMENT_FIELDS = (
    "image", "image_pull_policy", "replicas", "strategy", "ports",
    "cpuResourceRequest", "memoryResourceRequest", "cpuResourceLimit",
    "memoryResourceLimit", "resources", "health_check_url",
)
DEPLOYMENT_ROUTE_FIELDS = (
    "machine_name", "tunnel_id", "zone_id", "subdomain", "protocol", "path",
    "service_port", "hostname", "service_url",
)
NETWORK_ROUTE_FIELDS = DEPLOYMENT_ROUTE_FIELDS + ("service_name", "namespace")
AUTOMATION_FIELDS = (
    # API (JSON) form; the web form sends one JSON "definition" field
    "name", "trigger", "condition", "conditions", "cooldown_seconds",
)
VM_CREATE_FIELDS = ("vm_name", "name", "vcpus", "memory_mb", "boot_file", "disk_gb", "graphics_type")
VM_UPDATE_FIELDS = ("vcpus", "memory_mib", "disk_gib", "boot_file", "graphics_type")

EVENTS = {
    # --- Sign-in -----------------------------------------------------------
    "login": {
        "GET": Event("auth.login_page_viewed", "Viewed the sign-in page"),
        "POST": Event("auth.login", "Signed in as {username}", "user", "{username}", fields=("username",)),
    },
    "logout": Event("auth.logout", "Signed out"),

    # --- Dashboard ---------------------------------------------------------
    "index": Event("dashboard.viewed", "Viewed the dashboard"),
    "index_data": Event("dashboard.data_loaded", "Loaded machines, VMs and deployments for the dashboard"),

    # --- Settings & API keys ----------------------------------------------
    "console_settings": Event("settings.viewed", "Viewed settings"),
    "linked_apis": Event("settings.viewed", "Viewed settings"),
    "kubernetes_settings": {
        "GET": Event("settings.kubernetes.viewed", "Viewed Kubernetes settings", "settings", "kubernetes"),
        "POST": _settings_event("kubernetes", "Kubernetes", KUBERNETES_FIELDS),
    },
    "cloudflare_settings": {
        "GET": Event("settings.cloudflare.viewed", "Viewed Cloudflare settings", "settings", "cloudflare"),
        "POST": _settings_event("cloudflare", "Cloudflare", CLOUDFLARE_FIELDS),
    },
    "email_settings": {
        "GET": Event("settings.email.viewed", "Viewed email settings", "settings", "email"),
        "POST": _settings_event("email", "email", EMAIL_FIELDS),
    },
    # "password" is a secret field, so its value is never recorded
    "registries": Event("settings.registries.viewed", "Viewed registry logins", "settings", "registries"),
    "create_registry": Event("settings.registry.created", "Added the registry login {registry_name}", *REGISTRY, fields=REGISTRY_FIELDS),
    "update_registry": Event("settings.registry.updated", "Changed the registry login {registry_name}", *REGISTRY, fields=REGISTRY_FIELDS),
    "delete_registry": Event("settings.registry.deleted", "Deleted the registry login {registry_name}", *REGISTRY),
    "test_registry": Event(
        "settings.registry.tested", "Tested a login for {registry}", "settings", "registries",
        fields=("registry_id", *REGISTRY_FIELDS, "image"),
    ),
    "api_keys": Event("api_key.list_viewed", "Viewed API keys"),
    "create_api_key": Event(
        "api_key.created", "Created API key {name}", "api_key", "{key_id}",
        fields=("name", "permissions"),
    ),
    "update_api_key": Event(
        "api_key.updated", "Changed API key {key_name}", "api_key", "{key_id}", fields=("name", "permissions"),
    ),
    "revoke_api_key": Event("api_key.revoked", "Revoked API key {key_name}", "api_key", "{key_id}"),
    "update_app": Event(
        "oauth.permissions_updated", "Changed what {key_name} can do", "api_key", "{key_id}", fields=("permissions",),
    ),
    "disconnect_app": Event("oauth.disconnected", "Disconnected {key_name}", "api_key", "{key_id}"),
    # users have no pages of their own: these are for the admin pages and the API
    "users": Event("user.list_viewed", "Viewed users"),
    # "password" is never recorded, only that the username or permissions were sent
    "invite_user": Event("invite.sent", "Invited {email}", *INVITE, fields=("email", "permissions")),
    "resend_invite": Event("invite.resent", "Sent the invite for {email} again", *INVITE),
    "withdraw_invite": Event("invite.withdrawn", "Withdrew the invite for {email}", *INVITE),
    "accept_invite": {
        "GET": Event("invite.opened", "Opened the invite for {email}", *INVITE),
        "POST": Event("invite.accepted", "Accepted the invite for {email}", *INVITE, fields=("username",)),
    },
    "update_user": Event("user.updated", "Changed user {username}", *USER, fields=("username", "email", "permissions")),
    "deactivate_user": Event("user.deactivated", "Deactivated user {username}", *USER),
    "activate_user": Event("user.activated", "Reactivated user {username}", *USER),
    "delete_user": Event("user.deleted", "Deleted user {username}", *USER),

    # --- Machines ----------------------------------------------------------
    "machines": Event("machine.list_viewed", "Viewed machines"),
    "add_machine": {
        "GET": Event("machine.create_form_viewed", "Opened the add machine form"),
        "POST": Event("machine.created", "Added machine {name}", "machine", "{name}", fields=("name", "hostport")),
    },
    "machine_detail": Event("machine.viewed", "Viewed machine {machine_name}", *MACHINE),
    "machine_detail_data": Event("machine.data_loaded", "Loaded status, VMs and sessions for machine {machine_name}", *MACHINE),
    "machine_metrics_history": Event(
        "machine.metrics_history_viewed", "Viewed recorded resource usage for machine {machine_name}", *MACHINE, fields=("range",),
    ),
    "machine_delete": Event("machine.deleted", "Deleted machine {machine_name}", *MACHINE),
    "add_tunnel": Event(
        "machine.tunnel_linked", "Linked Cloudflare tunnel {tunnel_id} to machine {machine_name}",
        *MACHINE, fields=("tunnel_id", "name"),
    ),
    "remove_tunnel": Event(
        "machine.tunnel_unlinked", "Unlinked Cloudflare tunnel {tunnel_id} from machine {machine_name}", *MACHINE,
    ),
    "download_iso": {
        "GET": Event("machine.iso_form_viewed", "Opened the ISO download form for machine {machine_name}", *MACHINE),
        "POST": Event("machine.iso_downloaded", "Started an ISO download on machine {machine_name}", *MACHINE, fields=("url",)),
    },
    "shell": Event("machine.shell_opened", "Opened a shell on machine {machine_name}", *MACHINE),
    "kill_shell_session": Event(
        "machine.shell_closed", "Closed shell session {session_id} on machine {machine_name}", *MACHINE,
    ),

    # --- Services ----------------------------------------------------------
    "processes_data": Event("machine.processes_viewed", "Viewed the processes of machine {machine_name}", *MACHINE),
    "services": Event("service.list_viewed", "Viewed the services of machine {machine_name}", *MACHINE),
    "services_data": {
        "GET": Event("service.list_loaded", "Loaded the services of machine {machine_name}", *MACHINE),
        "POST": Event("service.created", "Created service {service_name} on machine {machine_name}", *SERVICE),
    },
    "create_service": Event("service.create_form_viewed", "Opened the new service form for machine {machine_name}", *MACHINE),
    "service_detail": Event("service.viewed", "Viewed service {service_name} on machine {machine_name}", *SERVICE),
    "service_data": {
        "GET": Event("service.data_loaded", "Loaded service {service_name} on machine {machine_name}", *SERVICE),
        "PUT": Event("service.updated", "Changed the file of service {service_name} on machine {machine_name}", *SERVICE),
        "DELETE": Event("service.deleted", "Deleted the file of service {service_name} on machine {machine_name}", *SERVICE),
    },
    "service_action": {"POST": _service_action_event},
    "service_logs": Event("service.logs_viewed", "Viewed the logs of service {service_name} on machine {machine_name}", *SERVICE),

    # --- Virtual machines --------------------------------------------------
    "create_vm": {
        "GET": Event("vm.create_form_viewed", "Opened the create VM form on machine {machine_name}", *MACHINE),
        "POST": Event("vm.created", "Created VM {vm_name} on machine {machine_name}", "vm", "{machine_name}/{vm_name}", fields=VM_CREATE_FIELDS),
    },
    "vm_detail": Event("vm.viewed", "Viewed VM {vm_name} on machine {machine_name}", *VM),
    "vm_edit": {
        "GET": Event("vm.edit_form_viewed", "Opened the configuration form of VM {vm_name} on machine {machine_name}", *VM),
        "POST": Event("vm.updated", "Changed the configuration of VM {vm_name} on machine {machine_name}", *VM, fields=VM_UPDATE_FIELDS),
    },
    "vm_start": Event("vm.started", "Started VM {vm_name} on machine {machine_name}", *VM),
    "vm_stop": Event("vm.stopped", "Stopped VM {vm_name} on machine {machine_name}", *VM, fields=("force",)),
    "vm_restart": Event("vm.restarted", "Restarted VM {vm_name} on machine {machine_name}", *VM, fields=("force",)),
    "vm_delete": Event("vm.deleted", "Deleted VM {vm_name} on machine {machine_name}", *VM),
    "vm_connect": Event("vm.session_created", "Created a remote session for VM {vm_name} on machine {machine_name}", *VM),
    "launch": Event("vm.launch_form_viewed", "Opened quick launch"),
    "launch_options_data": Event("vm.launch_options_viewed", "Viewed what quick launch can launch"),
    "launch_vms": Event("vm.launched", "Quick launched VM {vm_name} on machine {machine_name}", *VM),
    "vm_launch": {
        "GET": Event("vm.launch_viewed", "Viewed the launch of VM {vm_name} on machine {machine_name}", *VM),
        "DELETE": Event("vm.launch_cancelled", "Cancelled launching VM {vm_name} on machine {machine_name}", *VM),
    },
    "vm_launch_content": Event("vm.launch_file_uploaded", "Uploaded {file_path} for the quick launch of VM {vm_name} on machine {machine_name}", *VM),
    "vm_display": Event("vm.display_opened", "Opened the display of VM {vm_name} on machine {machine_name}", *VM),
    "vm_shared_folder": {
        "GET": Event("vm.shared_folder_viewed", "Viewed the shared folder of VM {vm_name} on machine {machine_name}", *VM),
        "PUT": Event(
            "vm.shared_folder_set", "Set up the shared folder of VM {vm_name} on machine {machine_name} ({max_gib} GiB)",
            *VM, fields=("max_gib",),
        ),
        "DELETE": Event("vm.shared_folder_deleted", "Deleted the shared folder of VM {vm_name} on machine {machine_name}", *VM),
    },
    "vm_shared_files": {
        "GET": Event("vm.shared_files_listed", "Listed shared files of VM {vm_name} on machine {machine_name}", *VM),
        "POST": Event("vm.shared_file_created", "Created {file_path} in the shared folder of VM {vm_name} on machine {machine_name}", *VM),
        "PATCH": Event("vm.shared_file_moved", "Moved {file_path} to {new_path} in the shared folder of VM {vm_name} on machine {machine_name}", *VM),
        "DELETE": Event("vm.shared_file_deleted", "Deleted {file_path} from the shared folder of VM {vm_name} on machine {machine_name}", *VM),
    },
    "vm_shared_content": {
        "GET": Event("vm.shared_file_downloaded", "Downloaded {file_path} from the shared folder of VM {vm_name} on machine {machine_name}", *VM),
        "PUT": Event("vm.shared_file_uploaded", "Uploaded {file_path} to the shared folder of VM {vm_name} on machine {machine_name}", *VM),
    },
    "vm_disconnect": Event(
        "vm.session_closed", "Closed session {session_id} for VM {vm_name} on machine {machine_name}", *VM,
    ),

    # --- Deployments -------------------------------------------------------
    "deploy": {
        "GET": Event("deployment.create_form_viewed", "Opened the new deployment form"),
        "POST": Event(
            "deployment.created", "Created deployment {name} in {namespace}",
            "deployment", "{namespace}/{deployment_name}", fields=DEPLOY_FIELDS,
        ),
    },
    # The start command and health check command aren't recorded: they can contain secrets.
    "deploy_image": Event("image.inspected", "Looked up a container image", fields=("image",)),
    "deploy_routes": Event("network.public_route_options_viewed", "Viewed public address options for a new deployment"),
    "deploy_address": Event(
        "network.public_address_checked", "Checked whether a public address is free", fields=("subdomain", "path", "protocol"),
    ),
    "deployment_detail": Event("deployment.viewed", "Viewed deployment {deployment_name} in {namespace}", *DEPLOYMENT),
    "deployment_detail_data": Event(
        "deployment.data_loaded", "Loaded details of deployment {deployment_name} in {namespace}", *DEPLOYMENT,
    ),
    "deployment_metrics": Event("deployment.metrics_viewed", "Viewed resource usage for deployment {deployment_name} in {namespace}", *DEPLOYMENT),
    "deployment_metrics_history": Event(
        "deployment.metrics_history_viewed", "Viewed recorded resource usage for deployment {deployment_name} in {namespace}",
        *DEPLOYMENT, fields=("range",),
    ),
    "update_deployment": Event(
        "deployment.updated", "Updated deployment {deployment_name} in {namespace}", *DEPLOYMENT,
        fields=UPDATE_DEPLOYMENT_FIELDS,
    ),
    "update_deployment_health_check": Event(
        "deployment.health_check_updated", "Updated the health check for deployment {deployment_name} in {namespace}",
        *DEPLOYMENT, fields=("health_check_url",),
    ),
    "start_deployment": Event("deployment.started", "Started deployment {deployment_name} in {namespace}", *DEPLOYMENT),
    "stop_deployment": Event("deployment.stopped", "Stopped deployment {deployment_name} in {namespace}", *DEPLOYMENT),
    "delete_deployment": Event("deployment.deleted", "Deleted deployment {deployment_name} in {namespace}", *DEPLOYMENT),
    "pod_logs": Event("pod.logs_viewed", "Viewed logs for pod {pod_name} in {namespace}", "pod", "{namespace}/{pod_name}"),
    "deployment_public_route_options": Event(
        "deployment.public_route_options_viewed", "Viewed public route options for deployment {deployment_name} in {namespace}", *DEPLOYMENT,
    ),
    "create_deployment_public_route": Event(
        "deployment.public_route_created", "Created public route {hostname} for deployment {deployment_name} in {namespace}",
        *DEPLOYMENT, fields=DEPLOYMENT_ROUTE_FIELDS,
    ),
    "delete_deployment_public_route": Event(
        "deployment.public_route_deleted", "Removed public route {hostname} from deployment {deployment_name} in {namespace}",
        *DEPLOYMENT, fields=DEPLOYMENT_ROUTE_FIELDS,
    ),

    # --- Automations -------------------------------------------------------
    "create_automation": {
        "GET": Event("automation.create_form_viewed", "Opened the new automation form"),
        "POST": Event("automation.created", "Created automation {automation_id}", "automation", "{automation_id}", fields=AUTOMATION_FIELDS),
    },
    "edit_automation": {
        "GET": Event("automation.edit_form_viewed", "Opened the edit form for automation {automation_id}", *AUTOMATION),
        "POST": Event("automation.updated", "Updated automation {automation_id}", *AUTOMATION),
    },
    "run_automation": Event("automation.run", "Ran automation {automation_id} by hand", *AUTOMATION),
    "dry_run_automation": Event("automation.dry_run", "Dry-ran automation {automation_id}", *AUTOMATION),
    "automation_webhook": Event("automation.webhook_called", "Called the webhook of automation {automation_id}", *AUTOMATION),
    "network_engine_workloads": Event("automation_engine.workloads_read", "The automation engine read pods and services"),
    "network_engine_routes": Event("automation_engine.routes_read", "The automation engine read tunnel routes"),
    "automation_engine_state": Event("automation_engine.state_read", "The automation engine read deployment state"),
    "automation_engine_action": Event("automation_engine.action_run", "The automation engine ran an action"),
    "automation_detail": Event("automation.viewed", "Viewed automation {automation_id}", *AUTOMATION),
    "enable_automation": Event("automation.enabled", "Enabled automation {automation_id}", *AUTOMATION),
    "disable_automation": Event("automation.disabled", "Disabled automation {automation_id}", *AUTOMATION),
    "delete_automation": Event("automation.deleted", "Deleted automation {automation_id}", *AUTOMATION),
    "regenerate_automation_webhook": Event("automation.webhook_regenerated", "Regenerated the webhook URL of automation {automation_id}", *AUTOMATION),
    "clear_automation_error_logs": Event("automation.history_cleared", "Cleared the run history of automation {automation_id}", *AUTOMATION),

    # --- Network -----------------------------------------------------------
    "network_log": Event("network.log_viewed", "Viewed the network log"),
    "network_log_data": Event("network.log_loaded", "Loaded network log entries"),
    "tunnels": Event("network.viewed", "Viewed the network page"),
    "tunnels_data": Event("network.data_loaded", "Loaded network routes"),
    "tunnels_public_route_options": Event(
        "network.public_route_options_viewed", "Viewed public route options for machine {machine_name}",
        "machine", "{machine_name}", fields=("machine_name",),
    ),
    "create_machine_public_route": Event(
        "network.public_route_created", "Created public route {hostname} on machine {machine_name}",
        "machine", "{machine_name}", fields=NETWORK_ROUTE_FIELDS,
    ),
    "delete_machine_public_route": Event(
        "network.public_route_deleted", "Removed public route {hostname} from machine {machine_name}",
        "machine", "{machine_name}", fields=NETWORK_ROUTE_FIELDS,
    ),
}

# --- API (v1) -------------------------------------------------------------
API_EVENTS = {
    "api_me": Event("api.identity_viewed", "Viewed the API key's identity"),
    "api_machines": {
        "GET": Event("machine.list_viewed", "Listed machines"),
        "POST": Event("machine.created", "Added machine {name}", "machine", "{name}", fields=("name", "hostport")),
    },
    "api_machine": {
        "GET": Event("machine.viewed", "Viewed machine {machine_name}", *MACHINE),
        "DELETE": Event("machine.deleted", "Deleted machine {machine_name}", *MACHINE),
    },
    "api_machine_tunnels": Event(
        "machine.tunnel_linked", "Linked Cloudflare tunnel {tunnel_id} to machine {machine_name}",
        *MACHINE, fields=("tunnel_id", "name"),
    ),
    "api_machine_tunnel": EVENTS["remove_tunnel"],
    "api_machine_isos": Event("machine.iso_downloaded", "Started an ISO download on machine {machine_name}", *MACHINE, fields=("url",)),
    "api_machine_shell_sessions": {
        "GET": Event("machine.shell_sessions_viewed", "Listed shell sessions on machine {machine_name}", *MACHINE),
        "POST": Event("machine.shell_opened", "Opened a shell session {session_id} on machine {machine_name}", *MACHINE),
    },
    "api_machine_shell_session": EVENTS["kill_shell_session"],
    "api_vm_options": Event("vm.create_options_viewed", "Viewed VM creation options on machine {machine_name}", *MACHINE),
    "api_vms": {
        "GET": Event("vm.list_viewed", "Listed VMs on machine {machine_name}", *MACHINE),
        "POST": Event("vm.created", "Created VM {name} on machine {machine_name}", "vm", "{machine_name}/{name}", fields=VM_CREATE_FIELDS),
    },
    "api_vm": {
        "GET": EVENTS["vm_detail"],
        "PATCH": EVENTS["vm_edit"]["POST"],
        "DELETE": EVENTS["vm_delete"],
    },
    "api_vm_start": EVENTS["vm_start"],
    "api_vm_stop": EVENTS["vm_stop"],
    "api_vm_restart": EVENTS["vm_restart"],
    "api_vm_sessions": {
        "GET": Event("vm.sessions_viewed", "Listed sessions for VM {vm_name} on machine {machine_name}", *VM),
        "POST": Event("vm.session_created", "Created remote session {session_id} for VM {vm_name} on machine {machine_name}", *VM),
    },
    "api_vm_session": EVENTS["vm_disconnect"],
    "api_launch_options": EVENTS["launch_options_data"],
    "api_launches": EVENTS["launch_vms"],
    "api_vm_launch": EVENTS["vm_launch"],
    "api_vm_launch_content": EVENTS["vm_launch_content"],
    "api_vm_shared_folder": EVENTS["vm_shared_folder"],
    "api_vm_shared_files": EVENTS["vm_shared_files"],
    "api_vm_shared_content": EVENTS["vm_shared_content"],
    "api_deployments": {
        "GET": Event("deployment.list_viewed", "Listed deployments"),
        "POST": EVENTS["deploy"]["POST"],
    },
    "api_image": EVENTS["deploy_image"],
    "api_deployment": {
        "GET": EVENTS["deployment_detail"],
        "PATCH": EVENTS["update_deployment"],
        "DELETE": EVENTS["delete_deployment"],
    },
    "api_deployment_start": EVENTS["start_deployment"],
    "api_deployment_stop": EVENTS["stop_deployment"],
    "api_restart_deployment": Event("deployment.restarted", "Restarted deployment {deployment_name} in {namespace}", *DEPLOYMENT),
    "api_deployment_metrics": EVENTS["deployment_metrics"],
    "api_deployment_metrics_history": EVENTS["deployment_metrics_history"],
    "api_machine_metrics_history": EVENTS["machine_metrics_history"],
    "api_deployment_public_route_options": EVENTS["deployment_public_route_options"],
    "api_deployment_public_routes": {
        "GET": Event("deployment.public_routes_viewed", "Listed public routes for deployment {deployment_name} in {namespace}", *DEPLOYMENT),
        "POST": EVENTS["create_deployment_public_route"],
        "DELETE": EVENTS["delete_deployment_public_route"],
    },
    "api_pod_logs": EVENTS["pod_logs"],
    "api_automations": {
        "GET": Event("automation.list_viewed", "Listed automations"),
        "POST": EVENTS["create_automation"]["POST"],
    },
    "api_automation": {
        "GET": EVENTS["automation_detail"],
        "PUT": EVENTS["edit_automation"]["POST"],
        "DELETE": EVENTS["delete_automation"],
    },
    "api_automation_run": {"POST": lambda request, data: (
        EVENTS["dry_run_automation"] if data.get("dry_run") else EVENTS["run_automation"]
    )},
    "api_automation_enable": EVENTS["enable_automation"],
    "api_automation_disable": EVENTS["disable_automation"],
    "api_automation_clear_error_logs": EVENTS["clear_automation_error_logs"],
    "api_network": Event("network.viewed", "Viewed network routes"),
    "api_network_public_route_options": EVENTS["tunnels_public_route_options"],
    "api_network_public_routes": {
        "POST": EVENTS["create_machine_public_route"],
        "DELETE": EVENTS["delete_machine_public_route"],
    },
    "api_settings": Event("settings.viewed", "Viewed settings"),
    "api_settings_kubernetes": {
        "GET": EVENTS["kubernetes_settings"]["GET"],
        "PUT": Event("settings.kubernetes.updated", "Updated Kubernetes settings", "settings", "kubernetes", fields=KUBERNETES_FIELDS),
    },
    "api_settings_kubernetes_test": Event("settings.kubernetes.tested", "Tested the Kubernetes connection", "settings", "kubernetes", fields=KUBERNETES_FIELDS),
    "api_settings_cloudflare": {
        "GET": EVENTS["cloudflare_settings"]["GET"],
        "PUT": Event("settings.cloudflare.updated", "Updated Cloudflare settings", "settings", "cloudflare", fields=CLOUDFLARE_FIELDS),
    },
    "api_settings_cloudflare_test": Event("settings.cloudflare.tested", "Tested the Cloudflare connection", "settings", "cloudflare", fields=CLOUDFLARE_FIELDS),
    "api_settings_email": {
        "GET": EVENTS["email_settings"]["GET"],
        "PUT": Event("settings.email.updated", "Updated email settings", "settings", "email", fields=EMAIL_FIELDS),
    },
    "api_settings_email_test": Event("settings.email.tested", "Sent a test email to {test_email}", "settings", "email", fields=EMAIL_FIELDS),
    "api_settings_registries": {"GET": EVENTS["registries"], "POST": EVENTS["create_registry"]},
    "api_settings_registry": {
        "GET": Event("settings.registry.viewed", "Viewed the registry login {registry_name}", *REGISTRY),
        "PATCH": EVENTS["update_registry"],
        "DELETE": EVENTS["delete_registry"],
    },
    "api_settings_registries_test": EVENTS["test_registry"],
    "api_api_keys": {
        "GET": EVENTS["api_keys"],
        "POST": EVENTS["create_api_key"],
    },
    "api_api_key": {
        "GET": Event("api_key.viewed", "Viewed API key {key_name}", "api_key", "{key_id}"),
        "PATCH": EVENTS["update_api_key"],
        "DELETE": EVENTS["revoke_api_key"],
    },
    "api_apps": Event("oauth.connections_viewed", "Viewed connected apps"),
    "api_app": {
        "GET": Event("oauth.connection_viewed", "Viewed connected app {key_name}", "api_key", "{key_id}"),
        "PATCH": EVENTS["update_app"],
        "DELETE": EVENTS["disconnect_app"],
    },
    "api_users": EVENTS["users"],
    "api_user_invites": {
        "GET": Event("invite.list_viewed", "Viewed invites"),
        "POST": EVENTS["invite_user"],
    },
    "api_user_invite": EVENTS["withdraw_invite"],
    "api_user_invite_resend": EVENTS["resend_invite"],
    "api_user": {
        "GET": Event("user.viewed", "Viewed user {username}", *USER),
        "PATCH": EVENTS["update_user"],
        "DELETE": EVENTS["delete_user"],
    },
    "api_user_deactivate": EVENTS["deactivate_user"],
    "api_user_activate": EVENTS["activate_user"],
    "api_network_log": EVENTS["network_log"],
    "api_audit_log": Event("audit_log.viewed", "Read the audit log"),
    "api_audit_log_entry": Event("audit_log.entry_viewed", "Read audit log entry {entry_id}", "audit_log", "{entry_id}"),
}
EVENTS.update(API_EVENTS)


def _admin_action(actions):
    """The admin pages have one address for several actions."""
    return lambda request, data: actions.get(
        data.get("action"), Event("admin.unknown_action", "Sent an unknown action to an admin page"),
    )


EVENTS.update({
    "admin_overview": Event("admin.viewed", "Viewed the admin overview"),
    "admin_audit_log": Event("audit_log.viewed", "Viewed the audit log"),
    "admin_audit_log_data": Event("audit_log.loaded", "Loaded audit log entries"),
    "admin_users": {
        "GET": EVENTS["users"],
        "POST": _admin_action({
            "invite": EVENTS["invite_user"],
            "resend": EVENTS["resend_invite"],
            "withdraw": EVENTS["withdraw_invite"],
        }),
    },
    "admin_user": {
        "GET": Event("user.viewed", "Viewed user {username}", *USER),
        "POST": _admin_action({
            "update": Event(
                "user.updated", "Changed user {username}", *USER,
                fields=("username", "email", "permissions", "is_superuser"),
            ),
            "deactivate": EVENTS["deactivate_user"],
            "activate": EVENTS["activate_user"],
            "delete": EVENTS["delete_user"],
            "sign_out": Event("user.signed_out", "Signed out user {username} everywhere", *USER),
            "revoke_key": Event("api_key.revoked", "Revoked {key_name} of user {username}", *USER, fields=("key_id",)),
        }),
    },
    "admin_keys": {
        "GET": Event("api_key.list_viewed", "Viewed everyone's API keys and connected apps", "api_key"),
        "POST": _admin_action({
            "revoke_selected": Event("api_key.revoked", "Revoked several API keys or connected apps", "api_key"),
            "delete_clients": Event("oauth.client_deleted", "Deleted several registered apps", "oauth_client"),
        }),
    },
    "admin_key": {
        "GET": Event("api_key.viewed", "Viewed {key_name} of user {username}", "api_key", "{key_id}"),
        "POST": _admin_action({
            "revoke": Event("api_key.revoked", "Revoked {key_name} of user {username}", "api_key", "{key_id}"),
            "update": Event(
                "api_key.updated", "Changed {key_name} of user {username}", "api_key", "{key_id}",
                fields=("name", "permissions"),
            ),
            "delete": Event("api_key.deleted", "Deleted {key_name} of user {username}", "api_key", "{key_id}"),
        }),
    },
    "admin_client": {
        "GET": Event("oauth.client_viewed", "Viewed registered app {client_name}", "oauth_client", "{client_id}"),
        "POST": _admin_action({
            "update": Event("oauth.client_updated", "Changed registered app {client_name}", "oauth_client", "{client_id}"),
            "disconnect": Event("oauth.disconnected", "Disconnected everyone from {client_name}", "oauth_client", "{client_id}"),
            "delete": Event("oauth.client_deleted", "Deleted registered app {client_name}", "oauth_client", "{client_id}"),
        }),
    },
    "admin_database": Event("database.viewed", "Viewed the database tables", "database"),
    "admin_table": Event("database.table_viewed", "Viewed the database table {table}", "database", "{table}"),
    # what was changed, from what to what, is added by the views; of JSON only where
    "admin_cell": {
        "GET": Event("database.record_viewed", "Viewed a value of {table}: {record}", *RECORD),
        "POST": Event("database.record_changed", "Changed a record of {table}: {record}", *RECORD),
    },
    "admin_record": {
        "GET": Event("database.record_viewed", "Viewed a record of {table}: {record}", *RECORD),
        "POST": Event("database.record_changed", "Changed a record of {table}: {record}", *RECORD),
    },
    "admin_delete": {
        "GET": Event("database.delete_viewed", "Opened the page to delete records of {table}", "database", "{table}"),
        "POST": Event("database.records_deleted", "Deleted records of {table}: {record}", "database", "{table}"),
    },
})
# The MCP endpoint names its own events (mcp.connected, mcp.tools_listed, …),
# and each tool call is recorded as the API endpoint it calls, with source "mcp".
EVENTS["mcp"] = Event("mcp.request", "Sent an MCP request")

# OAuth connections to the MCP server (console/oauth.py). The views fill in
# client_name/client_id; secrets (codes, tokens, client secrets)
# are never recorded.
OAUTH_CLIENT = ("oauth_client", "{client_id}")
EVENTS.update({
    "oauth_register": Event("oauth.client_registered", "Registered OAuth app {client_name}", *OAUTH_CLIENT),
    "oauth_authorize": {
        "GET": Event("oauth.consent_viewed", "Viewed the request to connect {client_name}", *OAUTH_CLIENT),
        "POST": Event("oauth.authorized", "Approved connecting {client_name}", *OAUTH_CLIENT),
    },
    "oauth_token": Event(
        "oauth.token_requested", "Requested tokens for {client_name}", "api_key", fields=("grant_type",),
    ),
    "oauth_revoke": Event("oauth.token_revoked", "Revoked a token for {client_name}", "api_key"),
})


def fallback_event(match, request):
    """Used for a route nobody registered yet: still logged, but generic."""
    return Event(
        "request.unclassified",
        f"{request.method} {match.route}",
    )
