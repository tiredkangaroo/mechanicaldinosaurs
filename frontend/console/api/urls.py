from django.urls import path

from . import views

M = "machines/<str:machine_name>"
VM = f"{M}/vms/<str:vm_name>"
D = "deployments/<str:namespace>/<str:deployment_name>"
A = "automations/<str:automation_id>"

urlpatterns = [
    path("me/", views.api_me, name="api_me"),

    path("machines/", views.api_machines, name="api_machines"),
    path(f"{M}/", views.api_machine, name="api_machine"),
    path(f"{M}/metrics/history/", views.api_machine_metrics_history, name="api_machine_metrics_history"),
    path(f"{M}/tunnels/", views.api_machine_tunnels, name="api_machine_tunnels"),
    path(f"{M}/tunnels/<str:tunnel_id>/", views.api_machine_tunnel, name="api_machine_tunnel"),
    path(f"{M}/isos/", views.api_machine_isos, name="api_machine_isos"),
    path(f"{M}/shell-sessions/", views.api_machine_shell_sessions, name="api_machine_shell_sessions"),
    path(f"{M}/shell-sessions/<str:session_id>/", views.api_machine_shell_session, name="api_machine_shell_session"),
    path("launch-options/", views.api_launch_options, name="api_launch_options"),
    path("launches/", views.api_launches, name="api_launches"),
    path(f"{VM}/launch/", views.api_vm_launch, name="api_vm_launch"),
    path(f"{VM}/launch/content/", views.api_vm_launch_content, name="api_vm_launch_content"),
    path(f"{M}/vm-options/", views.api_vm_options, name="api_vm_options"),
    path(f"{M}/vms/", views.api_vms, name="api_vms"),
    path(f"{VM}/", views.api_vm, name="api_vm"),
    path(f"{VM}/start/", views.api_vm_start, name="api_vm_start"),
    path(f"{VM}/stop/", views.api_vm_stop, name="api_vm_stop"),
    path(f"{VM}/restart/", views.api_vm_restart, name="api_vm_restart"),
    path(f"{VM}/sessions/", views.api_vm_sessions, name="api_vm_sessions"),
    path(f"{VM}/sessions/<str:session_id>/", views.api_vm_session, name="api_vm_session"),
    path(f"{VM}/shared-folder/", views.api_vm_shared_folder, name="api_vm_shared_folder"),
    path(f"{VM}/shared-folder/files/", views.api_vm_shared_files, name="api_vm_shared_files"),
    path(f"{VM}/shared-folder/content/", views.api_vm_shared_content, name="api_vm_shared_content"),

    path("images/inspect/", views.api_image, name="api_image"),
    path("deployments/", views.api_deployments, name="api_deployments"),
    path(f"{D}/", views.api_deployment, name="api_deployment"),
    path(f"{D}/start/", views.api_deployment_start, name="api_deployment_start"),
    path(f"{D}/stop/", views.api_deployment_stop, name="api_deployment_stop"),
    path(f"{D}/restart/", views.api_restart_deployment, name="api_restart_deployment"),
    path(f"{D}/metrics/", views.api_deployment_metrics, name="api_deployment_metrics"),
    path(f"{D}/metrics/history/", views.api_deployment_metrics_history, name="api_deployment_metrics_history"),
    path(f"{D}/public-routes/", views.api_deployment_public_routes, name="api_deployment_public_routes"),
    path(
        f"{D}/public-route-options/",
        views.api_deployment_public_route_options,
        name="api_deployment_public_route_options",
    ),
    path("pods/<str:namespace>/<str:pod_name>/logs/", views.api_pod_logs, name="api_pod_logs"),

    path("automations/", views.api_automations, name="api_automations"),
    path(f"{A}/", views.api_automation, name="api_automation"),
    path(f"{A}/enable/", views.api_automation_enable, name="api_automation_enable"),
    path(f"{A}/run/", views.api_automation_run, name="api_automation_run"),
    path(f"{A}/disable/", views.api_automation_disable, name="api_automation_disable"),
    path(f"{A}/clear-error-logs/", views.api_automation_clear_error_logs, name="api_automation_clear_error_logs"),

    path("network/", views.api_network, name="api_network"),
    path(
        "network/public-route-options/",
        views.api_network_public_route_options,
        name="api_network_public_route_options",
    ),
    path("network/public-routes/", views.api_network_public_routes, name="api_network_public_routes"),
    path("network-log/", views.api_network_log, name="api_network_log"),

    path("settings/", views.api_settings, name="api_settings"),
    path("settings/kubernetes/", views.api_settings_kubernetes, name="api_settings_kubernetes"),
    path("settings/kubernetes/test/", views.api_settings_kubernetes_test, name="api_settings_kubernetes_test"),
    path("settings/cloudflare/", views.api_settings_cloudflare, name="api_settings_cloudflare"),
    path("settings/cloudflare/test/", views.api_settings_cloudflare_test, name="api_settings_cloudflare_test"),
    path("settings/email/", views.api_settings_email, name="api_settings_email"),
    path("settings/email/test/", views.api_settings_email_test, name="api_settings_email_test"),
    path("settings/registries/", views.api_settings_registries, name="api_settings_registries"),
    path("settings/registries/test/", views.api_settings_registries_test, name="api_settings_registries_test"),
    path("settings/registries/<int:registry_id>/", views.api_settings_registry, name="api_settings_registry"),

    path("api-keys/", views.api_api_keys, name="api_api_keys"),
    path("api-keys/<int:key_id>/", views.api_api_key, name="api_api_key"),
    path("apps/", views.api_apps, name="api_apps"),
    path("apps/<int:key_id>/", views.api_app, name="api_app"),

    path("users/", views.api_users, name="api_users"),
    path("users/invites/", views.api_user_invites, name="api_user_invites"),
    path("users/invites/<int:invite_id>/", views.api_user_invite, name="api_user_invite"),
    path("users/invites/<int:invite_id>/resend/", views.api_user_invite_resend, name="api_user_invite_resend"),
    path("users/<int:user_id>/", views.api_user, name="api_user"),
    path("users/<int:user_id>/deactivate/", views.api_user_deactivate, name="api_user_deactivate"),
    path("users/<int:user_id>/activate/", views.api_user_activate, name="api_user_activate"),

    path("audit-log/", views.api_audit_log, name="api_audit_log"),
    path("audit-log/<int:entry_id>/", views.api_audit_log_entry, name="api_audit_log_entry"),
]
