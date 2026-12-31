from django.urls import include, path, re_path
from django.views.decorators.cache import never_cache
from . import views
from . import auth_views
from . import machine_views
from . import vm_views
from . import shared_folder_views
from . import launch_views
from . import k3_views
from . import automation_views
from . import tunnels_views
from . import shell_views
from . import kubernetes_views
from . import cloudflare_views
from . import email_views
from . import linked_apis_views
from . import api_key_views
from . import usage_history
from . import user_views
from . import invites
from . import admin_views
from . import admin_database
from . import network_log_views
from . import process_views
from . import services_views
from . import registry_views
from .api.base import ui_endpoint
from .mcp_server import views as mcp_views
from . import oauth

deployment_metrics_history = never_cache(ui_endpoint(GET=usage_history.deployment_history))
machine_metrics_history = never_cache(ui_endpoint(GET=usage_history.machine_history))

urlpatterns = [
    path('', views.index, name='index'),
    path('data/overview/', views.index_data, name='index_data'),
    
    path('login/', auth_views.login_view, name='login'),
    path('logout/', auth_views.logout_view, name='logout'),
    path('settings/', linked_apis_views.settings_page, name='console_settings'),
    path('settings/kubernetes/', kubernetes_views.kubernetes_settings, name='kubernetes_settings'),
    path('settings/cloudflare/', cloudflare_views.cloudflare_settings, name='cloudflare_settings'),
    path('settings/email/', email_views.email_settings, name='email_settings'),
    path('settings/registries/', registry_views.registries, name='registries'),
    path('settings/registries/create/', registry_views.create_registry, name='create_registry'),
    path('settings/registries/test/', registry_views.test_registry, name='test_registry'),
    path('settings/registries/<int:registry_id>/update/', registry_views.update_registry, name='update_registry'),
    path('settings/registries/<int:registry_id>/delete/', registry_views.delete_registry, name='delete_registry'),
    path('settings/apis/', linked_apis_views.linked_apis, name='linked_apis'),
    path('settings/api-keys/', api_key_views.api_keys, name='api_keys'),
    path('settings/api-keys/create/', api_key_views.create_api_key, name='create_api_key'),
    path('settings/api-keys/<int:key_id>/revoke/', api_key_views.revoke_api_key, name='revoke_api_key'),
    path('settings/api-keys/<int:key_id>/update/', api_key_views.update_api_key, name='update_api_key'),
    path('settings/connected-apps/<int:key_id>/update/', api_key_views.update_app, name='update_app'),
    path('settings/connected-apps/<int:key_id>/disconnect/', api_key_views.disconnect_app, name='disconnect_app'),
    path('settings/users/', user_views.users, name='users'),
    path('settings/users/invite/', invites.invite_user_view, name='invite_user'),
    path('settings/users/invites/<int:invite_id>/resend/', invites.resend_invite_view, name='resend_invite'),
    path('settings/users/invites/<int:invite_id>/withdraw/', invites.withdraw_invite_view, name='withdraw_invite'),
    # with or without a slash, as a link that isn't found would be in the audit log
    re_path(r'^invite/(?P<token>[\w-]+)/?$', invites.accept_invite, name='accept_invite'),

    path('admin/', admin_views.overview, name='admin_overview'),
    path('admin/audit-log/', admin_views.audit_log, name='admin_audit_log'),
    path('admin/audit-log/data/', admin_views.audit_log_data, name='admin_audit_log_data'),
    path('admin/users/', admin_views.users, name='admin_users'),
    path('admin/users/<int:user_id>/', admin_views.user, name='admin_user'),
    path('admin/database/', admin_database.tables, name='admin_database'),
    path('admin/database/<str:table>/', admin_database.records, name='admin_table'),
    path('admin/database/<str:table>/cell/', admin_database.cell, name='admin_cell'),
    path('admin/database/<str:table>/record/', admin_database.record, name='admin_record'),
    path('admin/database/<str:table>/delete/', admin_database.delete, name='admin_delete'),

    path('settings/users/<int:user_id>/update/', user_views.update_user, name='update_user'),
    path('settings/users/<int:user_id>/deactivate/', user_views.deactivate_user, name='deactivate_user'),
    path('settings/users/<int:user_id>/activate/', user_views.activate_user, name='activate_user'),
    path('settings/users/<int:user_id>/delete/', user_views.delete_user, name='delete_user'),
    path('api/v1/', include('console.api.urls')),
    # MCP server (Streamable HTTP). Both spellings, since APPEND_SLASH can't redirect a POST.
    re_path(r'^mcp/?$', mcp_views.mcp_endpoint, name='mcp'),
    # OAuth for the MCP server (see console/oauth.py).
    re_path(
        r'^\.well-known/oauth-protected-resource(?:/mcp)?/?$',
        oauth.protected_resource_metadata,
        name='oauth_protected_resource',
    ),
    re_path(
        r'^\.well-known/oauth-authorization-server/?$',
        oauth.authorization_server_metadata,
        name='oauth_authorization_server',
    ),
    path('oauth/register', oauth.register, name='oauth_register'),
    path('oauth/authorize', oauth.authorize, name='oauth_authorize'),
    path('oauth/token', oauth.token, name='oauth_token'),
    path('oauth/revoke', oauth.revoke, name='oauth_revoke'),

    path('machines/', machine_views.machines, name='machines'),
    path('machine/add/', machine_views.add_machine, name='add_machine'),
    # perhaps find some way to invalidate "add" being the name of a machine lol
    path('machine/<str:machine_name>/', machine_views.machine_detail, name='machine_detail'),
    path('machine/<str:machine_name>/data/', machine_views.machine_detail_data, name='machine_detail_data'),
    path('machine/<str:machine_name>/delete/', machine_views.machine_delete, name='machine_delete'),

    path("launch/", launch_views.launch_page, name="launch"),
    path("launch/options", launch_views.launch_options_data, name="launch_options_data"),
    path("launch/vms", launch_views.launch_vms, name="launch_vms"),
    path("machine/<str:machine_name>/vms/<str:vm_name>/launch", launch_views.vm_launch, name="vm_launch"),
    path("machine/<str:machine_name>/vms/<str:vm_name>/launch/content", launch_views.vm_launch_content, name="vm_launch_content"),

    path("machine/<str:machine_name>/vms/create", vm_views.create_vm, name="create_vm"),
    path("machine/<str:machine_name>/vms/<str:vm_name>", vm_views.vm_detail, name="vm_detail"),
    path("machine/<str:machine_name>/vms/<str:vm_name>/edit", vm_views.vm_edit, name="vm_edit"),
    path("machine/<str:machine_name>/vms/<str:vm_name>/start", vm_views.vm_start, name="vm_start"),
    path("machine/<str:machine_name>/vms/<str:vm_name>/stop", vm_views.vm_stop, name="vm_stop"),
    path("machine/<str:machine_name>/vms/<str:vm_name>/restart", vm_views.vm_restart, name="vm_restart"),
    path("machine/<str:machine_name>/vms/<str:vm_name>/delete", vm_views.vm_delete, name="vm_delete"),
    path("machine/<str:machine_name>/vms/<str:vm_name>/connect", vm_views.vm_connect, name="vm_connect"),
    path("machine/<str:machine_name>/vms/<str:vm_name>/display", vm_views.vm_display, name="vm_display"),
    path("machine/<str:machine_name>/vms/<str:vm_name>/shared-folder", shared_folder_views.vm_shared_folder, name="vm_shared_folder"),
    path("machine/<str:machine_name>/vms/<str:vm_name>/shared-folder/files", shared_folder_views.vm_shared_files, name="vm_shared_files"),
    path("machine/<str:machine_name>/vms/<str:vm_name>/shared-folder/content", shared_folder_views.vm_shared_content, name="vm_shared_content"),
    path("machine/<str:machine_name>/vms/<str:vm_name>/<str:session_id>/disconnect", vm_views.vm_disconnect, name="vm_disconnect"), 
    path("machine/<str:machine_name>/download-iso", vm_views.download_iso, name="download_iso"),

    path("machine/<str:machine_name>/metrics/history/", machine_metrics_history, name="machine_metrics_history"),

    path("machine/<str:machine_name>/processes/data/", process_views.processes_data, name="processes_data"),
    path("machine/<str:machine_name>/services/", services_views.services, name="services"),
    # names of services end in .service, so these can't be one
    path("machine/<str:machine_name>/services/data/", services_views.services_data, name="services_data"),
    path("machine/<str:machine_name>/services/new/", services_views.create_service, name="create_service"),
    path("machine/<str:machine_name>/services/<str:service_name>/", services_views.service_detail, name="service_detail"),
    path("machine/<str:machine_name>/services/<str:service_name>/data/", services_views.service_data, name="service_data"),
    path("machine/<str:machine_name>/services/<str:service_name>/action/", services_views.service_action, name="service_action"),
    path("machine/<str:machine_name>/services/<str:service_name>/logs/", services_views.service_logs_data, name="service_logs"),

    path("machine/<str:machine_name>/shell", shell_views.shell, name="shell"),
    path("machine/<str:machine_name>/shell/<str:session_id>/kill", shell_views.kill_shell_session, name="kill_shell_session"),

    path('k3/deploy/', k3_views.deploy, name='deploy'),
    path('k3/deploy/image/', k3_views.deploy_image, name='deploy_image'),
    path('k3/deploy/routes/', k3_views.deploy_routes, name='deploy_routes'),
    path('k3/deploy/address/', k3_views.deploy_address, name='deploy_address'),
    path('k3/deployments/<str:namespace>/<str:deployment_name>/', k3_views.deployment_detail, name='deployment_detail'),
    path('k3/deployments/<str:namespace>/<str:deployment_name>/data/', k3_views.deployment_detail_data, name='deployment_detail_data'),
    path(
        'k3/deployments/<str:namespace>/<str:deployment_name>/metrics/',
        k3_views.deployment_metrics,
        name='deployment_metrics',
    ),
    path(
        'k3/deployments/<str:namespace>/<str:deployment_name>/metrics/history/',
        deployment_metrics_history,
        name='deployment_metrics_history',
    ),
    path('k3/deployments/<str:namespace>/<str:deployment_name>/update', k3_views.update_deployment, name='update_deployment'),
    path(
        'k3/deployments/<str:namespace>/<str:deployment_name>/health-check/',
        k3_views.update_deployment_health_check,
        name='update_deployment_health_check',
    ),
    path('k3/deployments/<str:namespace>/<str:deployment_name>/start', k3_views.start_deployment, name='start_deployment'),
    path('k3/deployments/<str:namespace>/<str:deployment_name>/stop', k3_views.stop_deployment, name='stop_deployment'),
    path('k3/deployments/<str:namespace>/<str:deployment_name>/delete', k3_views.delete_deployment, name='delete_deployment'), 
    path('k3/pod/<str:namespace>/<str:pod_name>/logs', k3_views.pod_logs, name='pod_logs'),

    path('automations/create/', automation_views.create_automation, name='create_automation'),
    path('automations/<str:automation_id>/', automation_views.automation_detail, name='automation_detail'),
    path('automations/<str:automation_id>/edit/', automation_views.edit_automation, name='edit_automation'),
    path('automations/<str:automation_id>/run/', automation_views.run_automation_now, name='run_automation'),
    path('automations/<str:automation_id>/dry-run/', automation_views.dry_run_automation, name='dry_run_automation'),
    path('automations/<str:automation_id>/enable/', automation_views.enable_automation, name='enable_automation'),
    path('automations/<str:automation_id>/disable/', automation_views.disable_automation, name='disable_automation'),
    path('automations/<str:automation_id>/delete/', automation_views.delete_automation, name='delete_automation'),
    path('automations/<str:automation_id>/regenerate-webhook/', automation_views.regenerate_automation_webhook, name='regenerate_automation_webhook'),
    path('automations/<str:automation_id>/clear-error-logs', automation_views.clear_automation_error_logs, name='clear_automation_error_logs'),
    path('hooks/automations/<str:token>/', automation_views.automation_webhook, name='automation_webhook'),
    path('internal/automations/state/', automation_views.engine_state, name='automation_engine_state'),
    path('internal/network/workloads/', automation_views.engine_network_workloads, name='network_engine_workloads'),
    path('internal/network/routes/', automation_views.engine_network_routes, name='network_engine_routes'),
    path('internal/automations/actions/', automation_views.engine_action, name='automation_engine_action'),

    path('network-log/', network_log_views.network_log, name='network_log'),
    path('network-log/data/', network_log_views.network_log_data, name='network_log_data'),

    path('tunnels/', tunnels_views.tunnels, name='tunnels'),
    path('tunnels/data/', tunnels_views.tunnels_data, name='tunnels_data'),
    path('tunnels/public-route-options/', tunnels_views.tunnels_public_route_options, name='tunnels_public_route_options'),
    path('tunnels/public-routes/create/', tunnels_views.create_machine_public_route, name='create_machine_public_route'),
    path('tunnels/public-routes/delete/', tunnels_views.delete_machine_public_route, name='delete_machine_public_route'),
    path('machine/<str:machine_name>/tunnels/add-tunnel/', tunnels_views.add_tunnel, name='add_tunnel'),
    path('machine/<str:machine_name>/tunnels/<str:tunnel_id>/remove', tunnels_views.remove_tunnel, name='remove_tunnel'),
    path(
        'k3/deployments/<str:namespace>/<str:deployment_name>/public-route-options/',
        tunnels_views.deployment_public_route_options,
        name='deployment_public_route_options',
    ),
    path(
        'k3/deployments/<str:namespace>/<str:deployment_name>/public-routes/create/',
        tunnels_views.create_deployment_public_route,
        name='create_deployment_public_route',
    ),
    path(
        'k3/deployments/<str:namespace>/<str:deployment_name>/public-routes/delete/',
        tunnels_views.delete_deployment_public_route,
        name='delete_deployment_public_route',
    ),
]
