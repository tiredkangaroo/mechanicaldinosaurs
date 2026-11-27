from django.shortcuts import render, HttpResponse, redirect, reverse
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.views.decorators.cache import never_cache
from django.http import StreamingHttpResponse
from .models import Machine, ProxySession
import requests, math, uuid, socket
from dateutil import parser 
from django.contrib.auth.decorators import login_required
from django.contrib.auth import authenticate, login, logout
from kubernetes import client, config
from kubernetes.client.rest import ApiException
from django.conf import settings
import resend
from django.views.decorators.clickjacking import xframe_options_exempt
from . import automation_views
from .cloudflare_credentials import get_cloudflare_credentials
from .credential_crypto import CredentialEncryptionError
from concurrent.futures import ThreadPoolExecutor

@login_required
def machines(request):
    return redirect('index')

@login_required
def add_machine(request):
    if request.method == 'POST':
        name = request.POST.get('name')
        hostport = request.POST.get('hostport')
        secret_key = request.POST.get('secret_key')

        machine = Machine(name=name, hostport=hostport, secret_key=secret_key)
        machine.save()
        machines = Machine.objects.all()
        return redirect('machine_detail', machine_name=name)
    return render(request, 'add_machine.html')

@login_required
def machine_detail(request, machine_name):
    try:
        machine = Machine.objects.get(name=machine_name)
    except Machine.DoesNotExist:
        return HttpResponse("Machine not found", status=404)
    machine.tunnels = machine.cf_tunnels if machine.cf_tunnels else []
    proxy_enabled = settings.PROXY_HOSTPORT is not None and len(settings.PROXY_HOSTPORT) > 0
    return render(request, 'machine_detail.html', {
        'machine': machine,
        'proxy_enabled': proxy_enabled,
        'data_url': reverse("machine_detail_data", kwargs={"machine_name": machine.name}),
        'cache_key': f"machine:{request.user.pk}:{machine.pk}",
    })


@login_required
@never_cache
def machine_detail_data(request, machine_name):
    try:
        machine = Machine.objects.get(name=machine_name)
    except Machine.DoesNotExist:
        return JsonResponse({"error": "Machine not found."}, status=404)

    headers = {'Authorization': f'Bearer {machine.secret_key}'}

    def get_info():
        response = requests.get(
            f"http://{machine.hostport}/api/info",
            headers=headers,
            timeout=settings.DEFAULT_TIMEOUT,
        )
        response.raise_for_status()
        return response.json()

    def get_vm_availability():
        return requests.get(
            f"http://{machine.hostport}/api/vms/available",
            headers=headers,
            timeout=settings.DEFAULT_TIMEOUT,
        )

    def get_account_tunnels():
        cloudflare = get_cloudflare_credentials()
        if not cloudflare.get("account_id") or not cloudflare.get("api_token"):
            return {
                "error": "Cloudflare is not configured. Ask a staff member to add credentials in Linked APIs → Cloudflare."
            }
        response = requests.get(
            f"https://api.cloudflare.com/client/v4/accounts/{cloudflare['account_id']}/cfd_tunnel",
            headers={"Authorization": f"Bearer {cloudflare['api_token']}"},
            timeout=settings.DEFAULT_TIMEOUT,
        )
        if response.status_code == 200:
            return [
                {"id": tunnel["id"], "name": tunnel["name"]}
                for tunnel in response.json().get("result", [])
            ]
        return {"error": f"Cloudflare returned HTTP {response.status_code}."}

    account_tunnels = []
    try:
        with ThreadPoolExecutor(max_workers=3) as executor:
            info_future = executor.submit(get_info)
            availability_future = executor.submit(get_vm_availability)
            tunnels_future = executor.submit(get_account_tunnels)

            try:
                info = info_future.result()
                info["uptime"] = format_seconds(info.get("uptime", 0))
                memory = float(info.get("memory", 1) or 1)
                storage = float(info.get("storage_capacity", 1) or 1)
                info["memory_util"] = f"{(float(info.get('memory_used', 0)) / memory) * 100:.2f}%"
                info["storage_util"] = f"{(float(info.get('storage_used', 0)) / storage) * 100:.2f}%"
                info["memory_used"] = format_bytes(info.get("memory_used", 0))
                info["memory"] = format_bytes(info.get("memory", 0))
                info["storage_used"] = format_bytes(info.get("storage_used", 0))
                info["storage_capacity"] = format_bytes(info.get("storage_capacity", 0))
            except Exception as error:
                info = {"error": str(error)}

            try:
                availability = availability_future.result()
                if availability.status_code == 503:
                    vm_status = "not available ❌"
                    vms = []
                else:
                    vm_status = "available ✅"
                    try:
                        response = requests.get(
                            f"http://{machine.hostport}/api/vms/list",
                            headers=headers,
                            timeout=settings.DEFAULT_TIMEOUT,
                        )
                        response.raise_for_status()
                        vms = response.json()
                    except Exception as error:
                        vms = {"error": str(error)}
            except Exception as error:
                vm_status = {"error": str(error)}
                vms = []

            try:
                account_tunnels = tunnels_future.result()
            except CredentialEncryptionError as error:
                account_tunnels = {"error": str(error)}
            except Exception as error:
                account_tunnels = {"error": str(error)}
    except Exception as error:
        info = {"error": str(error)}
        vm_status = {"error": str(error)}
        vms = []
        account_tunnels = {"error": str(error)}

    sessions = list(ProxySession.objects.filter(
        machine=machine,
        proxy_url=f"http://{machine.hostport}/api/shell",
        claimed=True,
    ))

    context = {
        "machine": machine,
        "info": info,
        "vm_status": vm_status,
        "vms": vms,
        "sessions": sessions,
        "account_tunnels": account_tunnels,
    }
    return JsonResponse({
        "status": render_to_string("partials/machine_status.html", context, request=request),
        "info": render_to_string("partials/machine_info.html", context, request=request),
        "vms": render_to_string("partials/machine_vms.html", context, request=request),
        "sessions": render_to_string("partials/machine_sessions.html", context, request=request),
        "account_tunnels": render_to_string(
            "partials/machine_account_tunnels.html", context, request=request
        ),
    })

@login_required
def machine_delete(request, machine_name):
    try:
        machine = Machine.objects.get(name=machine_name)
        machine.delete()
        machines = Machine.objects.all()
    except Machine.DoesNotExist:
        return HttpResponse("Machine not found", status=404)
    return redirect('index')

# util funcs
def format_bytes(bytes):
    if bytes == 0:
        return "0 Bytes"
    size_name = ("Bytes", "KB", "MB", "GB", "TB")
    i = int(math.floor(math.log(bytes, 1024)))
    p = math.pow(1024, i)
    s = round(bytes / p, 2)
    return f"{s} {size_name[i]}"

def format_seconds(seconds):
    # x days, y hours, z minutes, w seconds
    # x hours, y minutes, z seconds
    # x minutes, y seconds
    # x seconds
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if days > 0:
        return f"{days} days, {hours} hours, {minutes} minutes, {seconds} seconds"
    elif hours > 0:
        return f"{hours} hours, {minutes} minutes, {seconds} seconds"
    elif minutes > 0:
        return f"{minutes} minutes, {seconds} seconds"
    else:
        return f"{seconds} seconds"
