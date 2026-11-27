from django.shortcuts import render, HttpResponse, redirect, reverse
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.views.decorators.cache import never_cache
from django.http import StreamingHttpResponse
from .models import Machine, Automation, AuditLog, Deployment
from .deployment_sync import (
    check_http_health,
    deployment_status,
    sync_deployment_records,
)
import requests, math, uuid, socket, urllib3
from dateutil import parser 
from django.contrib.auth.decorators import login_required
from django.contrib.auth import authenticate, login, logout
from os import environ, path
from kubernetes import client, config
from kubernetes.client.rest import ApiException
from django.conf import settings
from django.views.decorators.clickjacking import xframe_options_exempt
from django.utils.safestring import mark_safe
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import k3
from . import automation_views
# note: organize imports

# Create your views here.

# note: fix this
automation_engine_url = environ.get("AUTOMATION_ENGINE_URL")
automation_engine_secret = environ.get("AUTOMATION_ENGINE_SECRET")


@login_required
def index(request):
    machines = list(Machine.objects.all())
    automations = _dashboard_automations()

    operation_to_symbol = {
        "greater than": ">",
        "less than": "<",
        "equals": "==",
        "greater than or equal": ">=",
        "less than or equal": "<=",
    }
    for automation in automations:
        if automation["trigger"]["type"] == "time":
            automation["trigger"]["name"] = mark_safe(f"<b>at</b> {automation['trigger']['time']}")
        elif automation["trigger"]["type"] == "interval":
            automation["trigger"]["name"] = mark_safe(f"<b>every</b> {automation['trigger']['every']} <b>seconds</b>")
        elif automation["trigger"]["type"] == "machines info refresh":
            automation["trigger"]["name"] = mark_safe("<b>on</b> machine info refresh")
        automation["condition"]["name"] = mark_safe(
            f"<div style='display: flex; flex-direction: row; gap: 2px; width: 100%;'>"
            f"{'<b>NOT</b> ' if automation['condition']['not'] else ''}"
            f"<pre>{automation['condition']['variable']}</pre> "
            f"<p>{operation_to_symbol.get(automation['condition']['op'], automation['condition']['op'])} "
            f"{automation['condition']['value']}</p></div>"
        )
        if automation["action"]["type"] == "email":
            automation["action"]["name"] = mark_safe(f"<b>send email to</b> {automation['action']['email']['to']}")
        if automation["action"]["type"] == "slack":
            automation["action"]["name"] = mark_safe(
                f"<b>send slack message to </b><code>{automation['action']['slack']['conversation_id']}</code>"
            )

    return render(request, 'index.html', {
        'machines': machines,
        'automations': automations,
        'index_data_url': reverse("index_data"),
        'cache_key': f"dashboard:{request.user.pk}",
    })


def _dashboard_automations():
    try:
        return [automation.json_data for automation in Automation.objects.all()]
    except Exception as error:
        print(f"error fetching automations: {str(error)}")
        return []


def _dashboard_deployments():
    deployments_by_namespace = {}
    deployment_sync_error = None
    try:
        k3.configure()
        deployments_list = k3.kube_app_api.list_deployment_for_all_namespaces(
            watch=False, _request_timeout=1
        )
        try:
            services_list = k3.kube_core_api.list_service_for_all_namespaces(
                watch=False, _request_timeout=1
            )
            sync_deployment_records(deployments_list.items, services_list.items)
        except Exception as error:
            print(f"error fetching services from cluster: {str(error)}")
            deployment_sync_error = (
                "Kubernetes deployments were fetched, but Services could not be "
                "loaded; deployment records were not synced."
            )

        deployment_records = {
            (record.namespace, record.name): record
            for record in Deployment.objects.all()
        }
        enabled_checks = {
            (deploy.metadata.namespace, deploy.metadata.name): record.health_check_url
            for deploy in deployments_list.items
            if (
                (record := deployment_records.get(
                    (deploy.metadata.namespace, deploy.metadata.name)
                ))
                and record.health_check_url
            )
        }
        health_results = {}
        if enabled_checks:
            with ThreadPoolExecutor(
                max_workers=min(8, len(enabled_checks))
            ) as health_executor:
                health_futures = {
                    health_executor.submit(check_http_health, url): key
                    for key, url in enabled_checks.items()
                }
                for future in as_completed(health_futures):
                    health_results[health_futures[future]] = future.result()

        for deploy in deployments_list.items:
            desired = deploy.spec.replicas or 0
            ready = deploy.status.ready_replicas or 0
            current = deploy.status.replicas or 0
            namespace = deploy.metadata.namespace
            deployment_name = deploy.metadata.name
            status = deployment_status(
                desired,
                ready,
                current,
                health_check_healthy=health_results.get(
                    (namespace, deployment_name)
                ),
            )
            deployments_by_namespace.setdefault(namespace, []).append({
                "name": deployment_name,
                "display_name": deployment_name.replace("-deployment", ""),
                "namespace": namespace,
                "replicas_desired": desired,
                "replicas_ready": ready,
                "status": status,
                "image": (
                    deploy.spec.template.spec.containers[0].image
                    if deploy.spec.template.spec.containers else "Unknown"
                ),
                "created_at": deploy.metadata.creation_timestamp,
            })
    except Exception as error:
        print(f"error fetching deployments from cluster: {str(error)}")
        deployment_sync_error = (
            "Could not connect to Kubernetes. Check the console's "
            "frontend/k3s-config.yaml and cluster access."
        )

    for deploys in deployments_by_namespace.values():
        deploys.sort(key=lambda deployment: (deployment["status"], deployment["created_at"]))
    return deployments_by_namespace, deployment_sync_error


@login_required
@never_cache
def index_data(request):
    machines = list(Machine.objects.all())
    machine_statuses = {}
    machine_vms_by_pk = {}
    vms = []

    def fetch_machine_vms(machine):
        response = requests.get(
            f"http://{machine.hostport}/api/vms/list",
            headers={'Authorization': f'Bearer {machine.secret_key}'},
            timeout=settings.DEFAULT_TIMEOUT,
        )
        response.raise_for_status()
        return response.json()

    # Machines and Kubernetes are independent data sources. Start them together
    # so one source doesn't add its full latency after the other.
    with ThreadPoolExecutor(max_workers=1) as cluster_executor:
        deployments_future = cluster_executor.submit(_dashboard_deployments)
        # Machine daemons are independent; don't let one unavailable host block
        # calls to the other registered machines.
        with ThreadPoolExecutor(max_workers=max(1, min(12, len(machines)))) as executor:
            futures = {
                executor.submit(fetch_machine_vms, machine): machine
                for machine in machines
            }
            for future in as_completed(futures):
                machine = futures[future]
                try:
                    machine_vms = future.result()
                    machine_statuses[machine.pk] = "reachable"
                    if isinstance(machine_vms, list):
                        machine_vms_by_pk[machine.pk] = machine_vms
                except Exception as error:
                    print(f"error fetching vms for machine {machine.name}: {str(error)}")
                    machine_statuses[machine.pk] = "unreachable"
        for machine in machines:
            for vm in machine_vms_by_pk.get(machine.pk, []):
                if isinstance(vm, dict):
                    vm["machine"] = machine
                    vms.append(vm)
        deployments_by_namespace, deployment_sync_error = deployments_future.result()

    for machine in machines:
        machine.status = machine_statuses.get(machine.pk, "unreachable")
    context = {"machines": machines}
    response_data = {
        "machines": render_to_string("partials/dashboard_machines.html", context, request=request),
        "vms": render_to_string("partials/dashboard_vms.html", {"vms": vms}, request=request),
        "deployments": render_to_string(
            "partials/dashboard_deployments.html",
            {
                "deployments_by_ns": deployments_by_namespace,
                "deployment_sync_error": deployment_sync_error,
            },
            request=request,
        ),
    }
    return JsonResponse(response_data)
