from django.shortcuts import render, HttpResponse, redirect, reverse
from django.http import JsonResponse
from django.template.loader import render_to_string
from django.views.decorators.cache import never_cache
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_GET, require_POST
from .models import Machine
from .deployment_sync import deployment_for_service, service_for_deployment
import requests
from . import k3
from urllib.parse import urlparse
from django.conf import settings
from .cloudflare_credentials import get_cloudflare_credentials
from .credential_crypto import CredentialEncryptionError
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
from django.utils.http import url_has_allowed_host_and_scheme
from . import audit
from .ops import NotFound, OperationError
import ipaddress
import re

PUBLIC_ROUTE_PROTOCOLS = {"http", "https", "tcp", "ssh", "rdp", "smb"}

@login_required
def tunnels(request):
    return render(request, "tunnels.html", {
        "data_url": reverse("tunnels_data"),
        "public_route_options_url": reverse("tunnels_public_route_options"),
        "public_route_create_url": reverse("create_machine_public_route"),
        "public_route_delete_url": reverse("delete_machine_public_route"),
    })


@login_required
@never_cache
def tunnels_data(request):
    try:
        context = _network_data_context(request)
        context["not_found"] = _highlight_not_found(request.GET, context)
    except Exception as error:
        context = {
            "machine_exposed_port_services": {},
            "machine_tunnels": {},
            "errors": [str(error)],
            "cloudflare_configured": True,
        }
    return JsonResponse({
        "content": render_to_string(
            "partials/network_content.html", context, request=request
        )
    })


def _is_highlighted(params, machine_name, port, details):
    """Whether a link to the page was for this port.

    Links have either ``machine`` and ``port``, or the name of a deployment or process in
    ``highlight``, with the deployment's ``namespace`` if it's known.
    """
    if params.get("port"):
        return machine_name == params.get("machine") and str(port) == params["port"]
    if not params.get("highlight"):
        return False
    if params.get("namespace") and params["namespace"] != details["k3_namespace"]:
        return False
    name = details["k3_deployment_name"] if details["k3_service_name"] else details["name"]
    return name == params["highlight"]


def _highlight_not_found(params, context):
    """What to say if a link to the page was for something that isn't on it."""
    machines = context["machine_exposed_port_services"]
    if not machines or any(d["highlight"] for ports in machines.values() for d in ports.values()):
        return ""
    if params.get("port"):
        return f"Port {params['port']} on {params.get('machine')} isn't listed right now."
    if params.get("highlight"):
        return f"{params['highlight']} isn't exposed on any port right now."
    return ""


def _fetch_tunnel_ingress_rules(account_id, api_token):
    """The ingress rules of every tunnel in the account, by tunnel ID."""
    tunnel_ids = []
    try:
        resp = requests.get(f"https://api.cloudflare.com/client/v4/accounts/{account_id}/cfd_tunnel", headers={
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json"
        }, timeout=settings.DEFAULT_TIMEOUT)
        data = resp.json()
        if resp.status_code != 200:
            raise RuntimeError(f"error fetching tunnels: {data.get('errors', ['Unknown error'])}")
        if not data.get("success"):
            raise RuntimeError(f"error fetching tunnels: {data.get('errors', ['Unknown error'])}")
        tunnel_ids = [tunnel["id"] for tunnel in data.get("result", [])]
    except Exception as e:
        raise RuntimeError(f"error fetching tunnels: {str(e)}")

    def fetch_tunnel_ingress(tunnel_id):
        resp = requests.get(f"https://api.cloudflare.com/client/v4/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations", headers={
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json"
        }, timeout=settings.DEFAULT_TIMEOUT)
        data = resp.json()
        match resp.status_code:
            case 200:
                result = data.get("result", {})
                config = result.get("config", {})
                return tunnel_id, config.get("ingress", [])
            case 404:
                # configuration not found (not configured yet)
                return tunnel_id, []
            case _:
                raise RuntimeError(f"error fetching tunnel configuration for {tunnel_id}: {data.get('errors', ['Unknown error'])}")

    tunnel_ingress = {} # tunnel id -> list of ingress rules
    if tunnel_ids:
        with ThreadPoolExecutor(max_workers=min(12, len(tunnel_ids))) as executor:
            futures = {
                executor.submit(fetch_tunnel_ingress, tunnel_id): tunnel_id
                for tunnel_id in tunnel_ids
            }
            for future in as_completed(futures):
                tunnel_id, ingress = future.result()
                tunnel_ingress[tunnel_id] = ingress
    return tunnel_ingress


def tunnel_routes():
    """Where each public hostname's requests go, for the engine to name them in the network log."""
    cloudflare = get_cloudflare_credentials()
    account_id, api_token = cloudflare.get("account_id"), cloudflare.get("api_token")
    if not account_id or not api_token:
        return []
    machines = {}  # tunnel id -> names of the machines that run it
    for machine in Machine.objects.all():
        for tunnel in machine.cf_tunnels or []:
            machines.setdefault(tunnel.get("id"), []).append(machine.name)
    return [
        {"machines": machines.get(tunnel_id, []), "hostname": rule.get("hostname") or "", "service": rule.get("service") or ""}
        for tunnel_id, rules in _fetch_tunnel_ingress_rules(account_id, api_token).items()
        for rule in rules or []
    ]


def _network_data_context(request):
    # this should connect the externally routed tunnel to the internal service (k3s deployment)

    params = request.GET if request is not None else {}

    try:
        cloudflare = get_cloudflare_credentials()
    except CredentialEncryptionError as error:
        return {
            "machine_exposed_port_services": {},
            "machine_tunnels": {},
            "errors": [str(error)],
            "cloudflare_configured": False,
        }

    account_id = cloudflare.get("account_id")
    api_token = cloudflare.get("api_token")
    if not account_id or not api_token:
        return {
            "machine_exposed_port_services": {},
            "machine_tunnels": {},
            "errors": [],
            "cloudflare_configured": False,
        }

    tunnel_ingress = _fetch_tunnel_ingress_rules(account_id, api_token)

    machines = list(Machine.objects.all())
    machine_tunnels = {} # machine name -> list of tunnel ids
    errors = []
    for machine in machines:
        if not machine.cf_tunnels:
            continue
        machine_tunnels[machine.name] = [tunnel.get("id") for tunnel in machine.cf_tunnels]
    
    # now we've got all the tunnels and their ingress rules, and we know which machines have which tunnels
    # which means we can associate the ingress rules with the machines

    machine_tunnel_ingress = {} # machine name -> tunnel/configured ingress rule pairs
    for machine_name, tunnel_ids in machine_tunnels.items():
        for tunnel_id in tunnel_ids:
            ingress_rules = tunnel_ingress.get(tunnel_id, [])
            if machine_name not in machine_tunnel_ingress:
                machine_tunnel_ingress[machine_name] = []
            machine_tunnel_ingress[machine_name].extend(
                {"tunnel_id": tunnel_id, "ingress_rule": ingress_rule}
                for ingress_rule in ingress_rules
            )

    k3_host = None
    deployments = []
    k3_services = []
    if machines:
        k3.configure()
        k3_host = urlparse(k3.kube_core_api.api_client.configuration.host).hostname
        if any(machine.hostport.split(":")[0] == k3_host for machine in machines):
            deployments = k3.kube_app_api.list_deployment_for_all_namespaces(
                watch=False
            ).items
            k3_services = k3.kube_core_api.list_service_for_all_namespaces(
                watch=False
            ).items

    def fetch_machine_ports(machine):
        try:
            resp = requests.get(f"http://{machine.hostport}/api/ports-services", headers={"Authorization": f"Bearer {machine.secret_key}"}, timeout=settings.DEFAULT_TIMEOUT)
        except requests.RequestException:
            return machine, {}

        if resp.status_code != 200:
            raise RuntimeError(
                f"error fetching ports-services for machine {machine.name}: {resp.text}"
            )
        return machine, {
            int(port): {
                "name": service,
                "k3_deployment_name": None,
                "k3_namespace": None,
                "k3_service_name": None,
                "ingress_rule": None,
                "ingress_rules": [],
            }
            for port, service in resp.json().items()
        }

    machine_ports = {}
    if machines:
        with ThreadPoolExecutor(max_workers=min(12, len(machines))) as executor:
            futures = {
                executor.submit(fetch_machine_ports, machine): machine
                for machine in machines
            }
            for future in as_completed(futures):
                machine, ports = future.result()
                machine_ports[machine.pk] = ports

    machine_exposed_port_services = {}
    for machine in machines:
        port_service_map = machine_ports.get(machine.pk, {})
        

        # see if this machine is the k3 machine (and also let these ports override)
        machine_host, _ = machine.hostport.split(":")
        k3_host = urlparse(k3.kube_core_api.api_client.configuration.host).hostname
        if machine_host == k3_host: # this is the k3 control node
            for svc in k3_services:
                for svc_port in svc.spec.ports:
                    deployment = deployment_for_service(svc, deployments)
                    k3_deployment_name = deployment.metadata.name if deployment else None
                    
                    obj = {
                        "name": svc.metadata.name,
                        "k3_deployment_name": k3_deployment_name,
                        "k3_namespace": svc.metadata.namespace,
                        "k3_service_name": svc.metadata.name,
                        "ingress_rule": None, # filled in later
                        "ingress_rules": [],
                        "ingress_type": None, # also filled in later
                    }
                    # there's a node port and the port from service spec which are different but both are valid ways to access the service
                    # note: research why that is later and what the difference is
                    if svc_port.node_port:
                        port_service_map[svc_port.node_port] = obj
                    if svc_port.port:
                        port_service_map[svc_port.port] = obj
        else:
            pass

        # fill in ingress rule for all services if they exist
        ingress_rules = machine_tunnel_ingress.get(machine.name, [])
        for tunnel_route in ingress_rules:
            ingress_rule = tunnel_route["ingress_rule"]
            service = ingress_rule.get("service")
            service_parse = urlparse(service)
            
            port = service_parse.port
            if port in port_service_map:
                details = port_service_map[port]
                route = {
                    "ingress_rule": ingress_rule,
                    "ingress_type": service_parse.scheme,
                    "tunnel_id": tunnel_route["tunnel_id"],
                }
                routes = details.setdefault("ingress_rules", [])
                if route not in routes:
                    routes.append(route)
                details["ingress_rule"] = ingress_rule
                details["ingress_type"] = service_parse.scheme # http, https, tcp, etc.
            elif port is not None:
                port_service_map[port] = {
                    "name": None,
                    "k3_deployment_name": None,
                    "k3_namespace": None,
                    "k3_service_name": None,
                    "ingress_rule": ingress_rule,
                    "ingress_rules": [{
                        "ingress_rule": ingress_rule,
                        "ingress_type": service_parse.scheme,
                        "tunnel_id": tunnel_route["tunnel_id"],
                    }],
                    "ingress_type": service_parse.scheme,
                }
        
        machine_exposed_port_services[machine.name] = port_service_map
    

    # print(f"machine_exposed_port_services: {machine_exposed_port_services}")

    # sort each machine's port_service_map by port number
    for machine_name, port_service_map in machine_exposed_port_services.items():
        for port, details in port_service_map.items():
            details["highlight"] = _is_highlighted(params, machine_name, port, details)
        machine_exposed_port_services[machine_name] = dict(sorted(port_service_map.items(), key=lambda item: item[0]))

    return {
        "machine_exposed_port_services": machine_exposed_port_services,
        "machine_tunnels": machine_tunnels,
        "errors": errors,
        "cloudflare_configured": True,
    }


def public_routes_for_deployment(request, namespace, deployment_name):
    """Return Cloudflare tunnel routes associated with a deployment's Services."""
    try:
        context = _network_data_context(request)
    except Exception:
        return {}, "unavailable"

    if not context.get("cloudflare_configured"):
        return {}, "not_configured"
    if context.get("errors"):
        return {}, "unavailable"

    routes_by_port = {}
    for machine_name, port_services in context.get(
        "machine_exposed_port_services", {}
    ).items():
        for port, details in port_services.items():
            if (
                details.get("k3_namespace") != namespace
                or details.get("k3_deployment_name") != deployment_name
            ):
                continue

            ingress_routes = details.get("ingress_rules") or [{
                "ingress_rule": details.get("ingress_rule"),
                "ingress_type": details.get("ingress_type"),
            }]
            for ingress_route in ingress_routes:
                ingress_rule = ingress_route.get("ingress_rule")
                if not ingress_rule:
                    continue

                routes_by_port.setdefault(port, []).append({
                    "hostname": ingress_rule.get("hostname"),
                    "type": ingress_route.get("ingress_type"),
                    "machine_name": machine_name,
                    "tunnel_id": ingress_route.get("tunnel_id"),
                    "path": ingress_rule.get("path"),
                    "service_url": ingress_rule.get("service"),
                    "service_port": port,
                })

    return routes_by_port, "available"


def _cloudflare_headers(api_token):
    return {
        "Authorization": f"Bearer {api_token}",
        "Content-Type": "application/json",
    }


def _cloudflare_api_request(method, url, headers, *, params=None, body=None, allow_404=False):
    response = requests.request(
        method,
        url,
        headers=headers,
        params=params,
        json=body,
        timeout=settings.DEFAULT_TIMEOUT,
    )
    if allow_404 and response.status_code == 404:
        return None

    try:
        data = response.json()
    except ValueError:
        data = {}
    if not response.ok or not data.get("success"):
        errors = data.get("errors") or []
        message = errors[0].get("message") if errors and isinstance(errors[0], dict) else None
        raise RuntimeError(message or f"Cloudflare API returned HTTP {response.status_code}")
    return data


def _cloudflare_list_all(url, headers, params=None):
    results = []
    page = 1
    per_page = 50
    while page <= 100:
        page_params = {**(params or {}), "page": page, "per_page": per_page}
        data = _cloudflare_api_request("GET", url, headers, params=page_params)
        current_results = data.get("result") or []
        results.extend(current_results)
        result_info = data.get("result_info") or {}
        total_pages = result_info.get("total_pages")
        if total_pages is not None:
            if page >= total_pages:
                break
        elif len(current_results) < per_page:
            break
        page += 1
    if page > 100:
        raise RuntimeError("Cloudflare returned too many pages of results.")
    return results


def _cloudflare_tunnels_and_zones(cloudflare):
    account_id = cloudflare.get("account_id")
    api_token = cloudflare.get("api_token")
    if not account_id or not api_token:
        raise RuntimeError("Cloudflare is not configured.")

    headers = _cloudflare_headers(api_token)
    base_url = "https://api.cloudflare.com/client/v4"
    tunnels = _cloudflare_list_all(
        f"{base_url}/accounts/{account_id}/cfd_tunnel", headers
    )
    zones = _cloudflare_list_all(
        f"{base_url}/zones",
        headers,
        {"account.id": account_id},
    )
    return headers, base_url, tunnels, zones


def public_route_options(machine_name=None):
    """Account zones and the machine-linked tunnels a route can be created on."""
    try:
        cloudflare = get_cloudflare_credentials()
        _, _, tunnels, zones = _cloudflare_tunnels_and_zones(cloudflare)
        tunnel_by_id = {str(tunnel.get("id")): tunnel for tunnel in tunnels}

        machines = []
        for machine in Machine.objects.all().order_by("name"):
            if machine_name and machine.name != machine_name:
                continue
            associated_tunnels = []
            for association in machine.cf_tunnels or []:
                tunnel_id = str(association.get("id", ""))
                tunnel = tunnel_by_id.get(tunnel_id)
                if tunnel:
                    associated_tunnels.append({
                        "id": tunnel_id,
                        "name": tunnel.get("name") or association.get("name") or tunnel_id,
                    })
            if associated_tunnels:
                machines.append({
                    "name": machine.name,
                    "tunnels": associated_tunnels,
                })

        return {
            "machines": machines,
            "zones": [
                {"id": zone["id"], "name": zone["name"]}
                for zone in zones
                if zone.get("id") and zone.get("name")
            ],
        }
    except Exception as error:
        raise OperationError(str(error), status=503)


def _public_route_options_response(machine_name=None):
    try:
        return JsonResponse(public_route_options(machine_name))
    except OperationError as error:
        return JsonResponse({"error": error.message}, status=error.status)


@never_cache
@login_required
@require_GET
def deployment_public_route_options(request, namespace, deployment_name):
    """Return account-owned zones and registered machine tunnels for route creation."""
    return _public_route_options_response()


@never_cache
@login_required
@require_GET
def tunnels_public_route_options(request):
    """Return tunnel options for a registered machine on the network page."""
    machine_name = request.GET.get("machine_name", "").strip()
    if not machine_name or not Machine.objects.filter(name=machine_name).exists():
        return JsonResponse({"error": "Choose a registered machine."}, status=400)
    return _public_route_options_response(machine_name=machine_name)


def _public_route_path_regex(path_prefix):
    path_prefix = path_prefix.strip()
    if not path_prefix:
        return None
    if (
        not path_prefix.startswith("/")
        or len(path_prefix) > 200
        or any(character.isspace() for character in path_prefix)
        or "?" in path_prefix
        or "#" in path_prefix
    ):
        raise ValueError("Path must be a URL path prefix starting with /.")
    normalized = path_prefix.rstrip("/") or "/"
    if normalized == "/":
        return "^/.*$"
    escaped = re.sub(r"([\\.^$|?*+(){}\[\]])", r"\\\1", normalized)
    return f"^{escaped}(/.*)?$"


def _deployment_service_port(namespace, deployment_name, service_port):
    k3.configure()
    deployment = k3.kube_app_api.read_namespaced_deployment(
        name=deployment_name, namespace=namespace
    )
    services = k3.kube_core_api.list_namespaced_service(namespace=namespace).items
    service_name = service_for_deployment(deployment, services)
    service = next(
        (
            item for item in services
            if item.metadata.name == service_name
        ),
        None,
    )
    if not service or not service.spec:
        raise ValueError("This deployment has no associated Kubernetes Service.")

    try:
        requested_port = int(service_port)
    except (TypeError, ValueError):
        raise ValueError("Select a valid exposed port.")
    selected_port = next(
        (port for port in (service.spec.ports or []) if port.port == requested_port),
        None,
    )
    if not selected_port:
        raise ValueError("The selected port is not exposed by this deployment.")
    return service, selected_port


def _route_origin_for_port(namespace, deployment_name, service_port, protocol):
    if protocol not in PUBLIC_ROUTE_PROTOCOLS:
        raise ValueError("Choose a supported Cloudflare service protocol.")
    service, selected_port = _deployment_service_port(
        namespace, deployment_name, service_port
    )

    cluster_ip = service.spec.cluster_ip
    if not cluster_ip or cluster_ip == "None":
        raise ValueError("The deployment Service does not have a routable ClusterIP.")
    try:
        address = ipaddress.ip_address(cluster_ip)
        host = f"[{cluster_ip}]" if address.version == 6 else cluster_ip
    except ValueError:
        raise ValueError("The deployment Service has an invalid ClusterIP.")
    return f"{protocol}://{host}:{selected_port.port}"


def _check_hostname_is_free(ingress, hostname, path_regex):
    """Refuse a route that the tunnel already has. Returns where its others for the hostname are."""
    matching_indices = [
        index for index, existing in enumerate(ingress)
        if (existing.get("hostname") or "").lower() == hostname.lower()
    ]
    if any(
        ingress[index].get("path") == path_regex
        for index in matching_indices
    ):
        raise ValueError("A route for this hostname and path already exists on this tunnel.")
    if not path_regex and matching_indices:
        raise ValueError("This hostname already has a route on the selected tunnel.")
    return matching_indices


def _tunnel_dns_record(headers, dns_url, hostname, expected_target):
    """The hostname's DNS record if it already points to the tunnel, or None if there is none."""
    dns_data = _cloudflare_api_request(
        "GET", dns_url, headers, params={"name": hostname}
    )
    matching_dns = None
    for record in dns_data.get("result") or []:
        if record.get("name", "").lower() != hostname.lower():
            continue
        if (
            record.get("type") != "CNAME"
            or record.get("content", "").lower().rstrip(".") != expected_target.lower()
        ):
            raise ValueError(
                "A DNS record already exists for this hostname and points somewhere else."
            )
        matching_dns = record
    return matching_dns


def _create_cloudflare_public_route(
    *,
    headers,
    base_url,
    account_id,
    tunnel_id,
    zone_id,
    hostname,
    service_url,
    path_regex,
):
    config_url = (
        f"{base_url}/accounts/{account_id}/cfd_tunnel/{tunnel_id}/configurations"
    )
    old_data = _cloudflare_api_request(
        "GET", config_url, headers, allow_404=True
    )
    old_config = (
        copy.deepcopy((old_data.get("result") or {}).get("config") or {})
        if old_data
        else None
    )
    new_config = copy.deepcopy(old_config or {})
    ingress = new_config.get("ingress")
    ingress = copy.deepcopy(ingress) if isinstance(ingress, list) else []

    if not ingress or ingress[-1].get("hostname"):
        ingress.append({"service": "http_status:404"})

    rule = {
        "hostname": hostname,
        "service": service_url,
        "originRequest": {},
    }
    if path_regex:
        rule["path"] = path_regex

    matching_indices = _check_hostname_is_free(ingress, hostname, path_regex)

    catchall_index = len(ingress) - 1
    if path_regex and matching_indices:
        insert_at = matching_indices[0]
    elif matching_indices:
        insert_at = min(matching_indices[-1] + 1, catchall_index)
    else:
        insert_at = catchall_index
    ingress.insert(insert_at, rule)
    new_config["ingress"] = ingress

    dns_url = f"{base_url}/zones/{zone_id}/dns_records"
    expected_target = f"{tunnel_id}.cfargotunnel.com"
    matching_dns = _tunnel_dns_record(headers, dns_url, hostname, expected_target)

    _cloudflare_api_request(
        "PUT", config_url, headers, body={"config": new_config}
    )
    try:
        if matching_dns:
            if not matching_dns.get("proxied"):
                _cloudflare_api_request(
                    "PATCH",
                    f"{dns_url}/{matching_dns['id']}",
                    headers,
                    body={"proxied": True},
                )
        else:
            _cloudflare_api_request(
                "POST",
                dns_url,
                headers,
                body={
                    "type": "CNAME",
                    "name": hostname,
                    "content": expected_target,
                    "proxied": True,
                },
            )
    except Exception:
        # Avoid leaving an ingress active if its DNS record could not be created.
        if old_config is None:
            _cloudflare_api_request(
                "DELETE", config_url, headers, allow_404=True
            )
        else:
            _cloudflare_api_request(
                "PUT", config_url, headers, body={"config": old_config}
            )
        raise


def _text(data, key):
    value = data.get(key)
    return "" if value is None else str(value).strip()


def _validate_route_basics(subdomain, protocol, path_regex):
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", subdomain):
        raise ValueError("Enter a valid subdomain label.")
    if protocol not in PUBLIC_ROUTE_PROTOCOLS:
        raise ValueError("Choose a supported Cloudflare service protocol.")
    if path_regex and protocol not in {"http", "https"}:
        raise ValueError("Path matching is supported only for HTTP and HTTPS routes.")


def _machine_with_tunnel(machine_name, tunnel_id, message):
    machine = Machine.objects.filter(name=machine_name).first()
    if not machine or not any(
        str(association.get("id", "")) == tunnel_id
        for association in (machine.cf_tunnels or [])
    ):
        raise ValueError(message)
    return machine


def _zone_for_hostname(zones, hostname):
    zone = next(
        (
            item for item in sorted(zones, key=lambda item: len(item.get("name", "")), reverse=True)
            if hostname == item.get("name", "").lower()
            or hostname.endswith("." + item.get("name", "").lower())
        ),
        None,
    )
    if not zone:
        raise ValueError("The route hostname is not in a domain owned by this account.")
    return zone


def _as_operation_error(error):
    if isinstance(error, OperationError):
        return error
    if isinstance(error, ValueError):
        return OperationError(str(error), status=400)
    return OperationError(str(error), status=503)


def check_public_routes(routes):
    """Check routes for a deployment that doesn't exist yet. Returns their hostnames.

    Each is like ``data`` of add_deployment_public_route, without a service_port.
    """
    try:
        checked = []
        for data in routes:
            subdomain = _text(data, "subdomain").lower()
            path_regex = _public_route_path_regex(_text(data, "path"))
            _validate_route_basics(subdomain, _text(data, "protocol").lower(), path_regex)
            checked.append((data, subdomain, path_regex))

        cloudflare = get_cloudflare_credentials()
        headers, base_url, tunnels, zones = _cloudflare_tunnels_and_zones(cloudflare)
        hostnames, planned, ingress = [], {}, {}
        for data, subdomain, path_regex in checked:
            tunnel_id = _text(data, "tunnel_id")
            _machine_with_tunnel(
                _text(data, "machine_name"), tunnel_id, "Choose a tunnel associated with a registered machine.")
            if not any(str(item.get("id")) == tunnel_id for item in tunnels):
                raise ValueError("The selected tunnel is not available in this Cloudflare account.")
            zone = next((item for item in zones if item.get("id") == _text(data, "zone_id")), None)
            if not zone:
                raise ValueError("Choose a domain owned by this Cloudflare account.")
            hostname = f"{subdomain}.{zone['name']}".lower()
            try:
                others = planned.setdefault(hostname, {})
                if path_regex in others:
                    raise ValueError("This address is in the list twice.")
                if others and set(others.values()) != {tunnel_id}:
                    raise ValueError("Addresses with the same hostname have to use the same tunnel.")
                others[path_regex] = tunnel_id
                if tunnel_id not in ingress:
                    answer = _cloudflare_api_request(
                        "GET", f"{base_url}/accounts/{cloudflare['account_id']}/cfd_tunnel/{tunnel_id}/configurations",
                        headers, allow_404=True,
                    )
                    config = ((answer or {}).get("result") or {}).get("config") or {}
                    ingress[tunnel_id] = config.get("ingress") or []
                _check_hostname_is_free(ingress[tunnel_id], hostname, path_regex)
                _tunnel_dns_record(
                    headers, f"{base_url}/zones/{zone['id']}/dns_records", hostname, f"{tunnel_id}.cfargotunnel.com")
            except ValueError as error:
                raise ValueError(f"{hostname}: {error}")
            hostnames.append(hostname)
        return hostnames
    except Exception as error:
        raise _as_operation_error(error)


def deploy_route_options():
    """The tunnels and domains a new deployment's public addresses can use, best tunnel first."""
    try:
        cloudflare = get_cloudflare_credentials()
    except CredentialEncryptionError as error:
        raise OperationError(str(error), status=503)
    if not cloudflare.get("account_id") or not cloudflare.get("api_token"):
        return {"configured": False, "tunnels": [], "zones": []}
    options = public_route_options()
    k3.configure()
    k3_host = urlparse(k3.kube_core_api.api_client.configuration.host).hostname
    # only a machine in the cluster can reach a deployment's Service
    in_cluster = {
        machine.name for machine in Machine.objects.all()
        if urlparse(f"//{machine.hostport}").hostname == k3_host
    }
    tunnels = {}
    for machine in sorted(options["machines"], key=lambda machine: machine["name"] not in in_cluster):
        for tunnel in machine["tunnels"]:
            tunnels.setdefault(tunnel["id"], {**tunnel, "machine_name": machine["name"]})
    return {"configured": True, "tunnels": list(tunnels.values()), "zones": options["zones"]}


def add_deployment_public_route(namespace, deployment_name, data):
    """Route https://<subdomain>.<zone> through a machine tunnel to a deployment port.

    ``data``: machine_name, tunnel_id, zone_id, subdomain, protocol,
    service_port and optional path. Returns the new hostname.
    """
    try:
        machine_name = _text(data, "machine_name")
        tunnel_id = _text(data, "tunnel_id")
        zone_id = _text(data, "zone_id")
        subdomain = _text(data, "subdomain").lower()
        protocol = _text(data, "protocol").lower()
        path_regex = _public_route_path_regex(_text(data, "path"))
        _validate_route_basics(subdomain, protocol, path_regex)

        cloudflare = get_cloudflare_credentials()
        headers, base_url, tunnels, zones = _cloudflare_tunnels_and_zones(cloudflare)
        _machine_with_tunnel(machine_name, tunnel_id, "Choose a tunnel associated with a registered machine.")
        if not any(str(item.get("id")) == tunnel_id for item in tunnels):
            raise ValueError("The selected tunnel is not available in this Cloudflare account.")
        zone = next((item for item in zones if item.get("id") == zone_id), None)
        if not zone:
            raise ValueError("Choose a domain owned by this Cloudflare account.")

        hostname = f"{subdomain}.{zone['name']}".lower()
        service_url = _route_origin_for_port(namespace, deployment_name, _text(data, "service_port"), protocol)
        _create_cloudflare_public_route(
            headers=headers,
            base_url=base_url,
            account_id=cloudflare["account_id"],
            tunnel_id=tunnel_id,
            zone_id=zone_id,
            hostname=hostname,
            service_url=service_url,
            path_regex=path_regex,
        )
        return hostname
    except Exception as error:
        raise _as_operation_error(error)


@login_required
@require_POST
def create_deployment_public_route(request, namespace, deployment_name):
    redirect_url = reverse(
        "deployment_detail",
        kwargs={"namespace": namespace, "deployment_name": deployment_name},
    )
    try:
        hostname = add_deployment_public_route(namespace, deployment_name, request.POST)
        audit.annotate(request, context={"hostname": hostname})
        messages.success(request, f"Created public route https://{hostname}.")
    except OperationError as error:
        audit.annotate(request, error=error.message)
        messages.error(request, f"Could not create public route: {error.message}")

    return redirect(redirect_url)


def _network_route_origin(machine, port, details, tunnel_id, protocol):
    if protocol not in PUBLIC_ROUTE_PROTOCOLS:
        raise ValueError("Choose a supported Cloudflare service protocol.")

    if details.get("k3_service_name") and details.get("k3_namespace"):
        k3.configure()
        k3_host = urlparse(
            k3.kube_core_api.api_client.configuration.host
        ).hostname
        machine_host = urlparse(f"//{machine.hostport}").hostname
        if machine_host != k3_host:
            raise ValueError("This machine is not the Kubernetes service node.")
        service = k3.kube_core_api.read_namespaced_service(
            name=details["k3_service_name"],
            namespace=details["k3_namespace"],
        )
        selected_port = next(
            (
                item for item in (service.spec.ports or [])
                if item.port == port or item.node_port == port
            ),
            None,
        )
        if not selected_port:
            raise ValueError("The selected port is not part of this Kubernetes Service.")
        if selected_port.node_port == port and selected_port.port != port:
            return f"{protocol}://localhost:{port}"
        cluster_ip = service.spec.cluster_ip
        if not cluster_ip or cluster_ip == "None":
            raise ValueError("The Kubernetes Service does not have a routable ClusterIP.")
        try:
            address = ipaddress.ip_address(cluster_ip)
            host = f"[{cluster_ip}]" if address.version == 6 else cluster_ip
        except ValueError:
            raise ValueError("The Kubernetes Service has an invalid ClusterIP.")
        return f"{protocol}://{host}:{selected_port.port}"

    existing_route = next(
        (
            item for item in details.get("ingress_rules", [])
            if str(item.get("tunnel_id")) == tunnel_id
        ),
        None,
    )
    if existing_route:
        parsed = urlparse(existing_route["ingress_rule"].get("service", ""))
        try:
            origin_port = parsed.port
        except ValueError:
            origin_port = None
        if not parsed.hostname or not origin_port:
            raise ValueError("The existing route has no usable service destination.")
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        return f"{protocol}://{host}:{origin_port}"
    if details.get("name"):
        return f"{protocol}://localhost:{port}"
    raise ValueError("This port has no verified service destination.")


def add_machine_public_route(data, request=None):
    """Route a hostname through a machine tunnel to a port exposed on that machine.

    ``data``: machine_name, tunnel_id, zone_id, subdomain, protocol,
    service_port, optional path, and service_name/namespace when the port
    belongs to a Kubernetes Service. Returns the new hostname.
    """
    try:
        machine_name = _text(data, "machine_name")
        tunnel_id = _text(data, "tunnel_id")
        zone_id = _text(data, "zone_id")
        protocol = _text(data, "protocol").lower()
        subdomain = _text(data, "subdomain").lower()
        path_regex = _public_route_path_regex(_text(data, "path"))
        service_port = int(_text(data, "service_port"))
        service_name = _text(data, "service_name")
        namespace = _text(data, "namespace")
        _validate_route_basics(subdomain, protocol, path_regex)

        cloudflare = get_cloudflare_credentials()
        headers, base_url, tunnels, zones = _cloudflare_tunnels_and_zones(cloudflare)
        machine = _machine_with_tunnel(machine_name, tunnel_id, "Choose a tunnel associated with a registered machine.")
        if not any(str(item.get("id")) == tunnel_id for item in tunnels):
            raise ValueError("The selected tunnel is not available in this Cloudflare account.")
        zone = next((item for item in zones if item.get("id") == zone_id), None)
        if not zone:
            raise ValueError("Choose a domain owned by this Cloudflare account.")

        context = _network_data_context(request)
        machine_ports = context.get("machine_exposed_port_services", {}).get(machine_name, {})
        details = machine_ports.get(service_port)
        if not details:
            raise ValueError("This port is no longer exposed on the selected machine.")
        if (
            (details.get("k3_service_name") or "") != service_name
            or (details.get("k3_namespace") or "") != namespace
        ):
            raise ValueError("This port does not match the selected machine service.")
        service_url = _network_route_origin(machine, service_port, details, tunnel_id, protocol)
        hostname = f"{subdomain}.{zone['name']}".lower()
        _create_cloudflare_public_route(
            headers=headers,
            base_url=base_url,
            account_id=cloudflare["account_id"],
            tunnel_id=tunnel_id,
            zone_id=zone_id,
            hostname=hostname,
            service_url=service_url,
            path_regex=path_regex,
        )
        return hostname
    except Exception as error:
        raise _as_operation_error(error)


@login_required
@require_POST
def create_machine_public_route(request):
    try:
        hostname = add_machine_public_route(request.POST, request)
        audit.annotate(request, context={"hostname": hostname})
        messages.success(request, f"Created public route https://{hostname}.")
    except OperationError as error:
        audit.annotate(request, error=error.message)
        messages.error(request, f"Could not create public route: {error.message}")

    return redirect(reverse("tunnels"))


def _remove_cloudflare_public_route(
    headers, base_url, account_id, tunnel_id, zone_id, hostname, service_url, path
):
    config_url = (
        f"{base_url}/accounts/{account_id}/cfd_tunnel/"
        f"{tunnel_id}/configurations"
    )
    old_data = _cloudflare_api_request(
        "GET", config_url, headers, allow_404=True
    )
    old_config = (
        copy.deepcopy((old_data.get("result") or {}).get("config") or {})
        if old_data
        else None
    )
    if old_config is None:
        raise ValueError("The tunnel no longer has a route configuration.")

    ingress = copy.deepcopy(old_config.get("ingress") or [])
    route_index = next(
        (
            index for index, rule in enumerate(ingress)
            if (rule.get("hostname") or "").lower() == hostname
            and rule.get("service") == service_url
            and (rule.get("path") or None) == path
        ),
        None,
    )
    if route_index is None:
        raise ValueError("This public route no longer exists on the selected tunnel.")

    ingress.pop(route_index)
    new_config = copy.deepcopy(old_config)
    new_config["ingress"] = ingress
    _cloudflare_api_request(
        "PUT", config_url, headers, body={"config": new_config}
    )

    if any((rule.get("hostname") or "").lower() == hostname for rule in ingress):
        return

    try:
        dns_url = f"{base_url}/zones/{zone_id}/dns_records"
        dns_data = _cloudflare_api_request(
            "GET", dns_url, headers, params={"name": hostname}
        )
        expected_target = f"{tunnel_id}.cfargotunnel.com".lower()
        records_to_delete = [
            record for record in (dns_data.get("result") or [])
            if record.get("name", "").lower() == hostname
            and record.get("type") == "CNAME"
            and record.get("content", "").lower().rstrip(".") == expected_target
        ]
        for record in records_to_delete:
            _cloudflare_api_request(
                "DELETE",
                f"{dns_url}/{record['id']}",
                headers,
            )
    except Exception:
        _cloudflare_api_request(
            "PUT", config_url, headers, body={"config": old_config}
        )
        raise


def remove_deployment_public_route(namespace, deployment_name, data):
    """Remove a deployment's public route (and its DNS record if unused).

    ``data``: machine_name, tunnel_id, hostname, service_url, service_port
    and the route's path regex (if it has one).
    """
    try:
        machine_name = _text(data, "machine_name")
        tunnel_id = _text(data, "tunnel_id")
        hostname = _text(data, "hostname").lower()
        service_url = _text(data, "service_url")
        requested_path = _text(data, "path") or None
        service_port = _text(data, "service_port")

        _machine_with_tunnel(machine_name, tunnel_id, "The route is not associated with this machine and tunnel.")
        cloudflare = get_cloudflare_credentials()
        headers, base_url, tunnels, zones = _cloudflare_tunnels_and_zones(cloudflare)
        if not any(str(item.get("id")) == tunnel_id for item in tunnels):
            raise ValueError("The selected tunnel is not available in this Cloudflare account.")
        zone = _zone_for_hostname(zones, hostname)

        _, selected_port = _deployment_service_port(namespace, deployment_name, service_port)
        try:
            parsed_service = urlparse(service_url)
            service_origin_port = parsed_service.port
        except ValueError:
            raise ValueError("The route has an invalid origin service.")
        allowed_ports = {selected_port.port, selected_port.node_port}
        if (
            parsed_service.scheme not in PUBLIC_ROUTE_PROTOCOLS
            or not parsed_service.hostname
            or service_origin_port not in allowed_ports
        ):
            raise ValueError("The route does not match the selected deployment port.")

        _remove_cloudflare_public_route(
            headers, base_url, cloudflare["account_id"], tunnel_id, zone["id"],
            hostname, service_url, requested_path,
        )
        return hostname
    except Exception as error:
        raise _as_operation_error(error)


@login_required
@require_POST
def delete_deployment_public_route(request, namespace, deployment_name):
    redirect_url = reverse(
        "deployment_detail",
        kwargs={"namespace": namespace, "deployment_name": deployment_name},
    )
    try:
        hostname = remove_deployment_public_route(namespace, deployment_name, request.POST)
        messages.success(request, f"Removed public route for {hostname}.")
    except OperationError as error:
        audit.annotate(request, error=error.message)
        messages.error(request, f"Could not remove public route: {error.message}")

    return redirect(redirect_url)


def remove_machine_public_route(data, request=None):
    """Remove a public route shown on the network page for a machine port."""
    try:
        machine_name = _text(data, "machine_name")
        tunnel_id = _text(data, "tunnel_id")
        hostname = _text(data, "hostname").lower()
        service_url = _text(data, "service_url")
        requested_path = _text(data, "path") or None
        service_port = int(_text(data, "service_port"))

        _machine_with_tunnel(machine_name, tunnel_id, "The route is not associated with this machine and tunnel.")
        context = _network_data_context(request)
        port_details = (
            context.get("machine_exposed_port_services", {})
            .get(machine_name, {})
            .get(service_port)
        )
        route_is_visible = bool(port_details) and any(
            str(route.get("tunnel_id")) == tunnel_id
            and route.get("ingress_rule", {}).get("hostname", "").lower() == hostname
            and route.get("ingress_rule", {}).get("service") == service_url
            and (route.get("ingress_rule", {}).get("path") or None) == requested_path
            for route in port_details.get("ingress_rules", [])
        )
        if not route_is_visible:
            raise ValueError("This route is no longer associated with the selected machine port.")

        cloudflare = get_cloudflare_credentials()
        headers, base_url, tunnels, zones = _cloudflare_tunnels_and_zones(cloudflare)
        if not any(str(item.get("id")) == tunnel_id for item in tunnels):
            raise ValueError("The selected tunnel is not available in this Cloudflare account.")
        zone = _zone_for_hostname(zones, hostname)

        _remove_cloudflare_public_route(
            headers, base_url, cloudflare["account_id"], tunnel_id, zone["id"],
            hostname, service_url, requested_path,
        )
        return hostname
    except Exception as error:
        raise _as_operation_error(error)


@login_required
@require_POST
def delete_machine_public_route(request):
    try:
        hostname = remove_machine_public_route(request.POST, request)
        messages.success(request, f"Removed public route for {hostname}.")
    except OperationError as error:
        audit.annotate(request, error=error.message)
        messages.error(request, f"Could not remove public route: {error.message}")

    return redirect(reverse("tunnels"))


def link_tunnel(machine_name, tunnel_id, name=None):
    """Associate a Cloudflare tunnel with a machine (no-op if already linked)."""
    tunnel_id = (tunnel_id or "").strip()
    if not tunnel_id:
        raise OperationError("tunnel_id is required")
    try:
        machine = Machine.objects.get(name=machine_name)
    except Machine.DoesNotExist:
        raise NotFound(f"machine {machine_name} does not exist")
    tunnels = machine.cf_tunnels or []
    if not any(tunnel.get("id") == tunnel_id for tunnel in tunnels):
        tunnels.append({"id": tunnel_id, "name": name})
    machine.cf_tunnels = tunnels
    machine.save()
    return machine


def unlink_tunnel(machine_name, tunnel_id):
    try:
        machine = Machine.objects.get(name=machine_name)
    except Machine.DoesNotExist:
        raise NotFound(f"machine {machine_name} does not exist")
    tunnels = machine.cf_tunnels or []
    remaining = [tunnel for tunnel in tunnels if tunnel.get("id") != tunnel_id]
    if len(remaining) == len(tunnels):
        raise NotFound("That tunnel is not linked to this machine.")
    machine.cf_tunnels = remaining
    machine.save()
    return machine


def _back(request):
    referer = request.META.get("HTTP_REFERER")
    if referer and url_has_allowed_host_and_scheme(referer, allowed_hosts={request.get_host()}):
        return redirect(referer)
    return redirect(reverse("tunnels"))


@login_required
@require_POST
def add_tunnel(request, machine_name):
    try:
        link_tunnel(machine_name, request.POST.get("tunnel_id"), request.POST.get("name"))
    except OperationError as error:
        audit.annotate(request, error=error.message)
        return HttpResponse(error.message, status=error.status)
    return _back(request)


@login_required
@require_POST
def remove_tunnel(request, machine_name, tunnel_id):
    try:
        unlink_tunnel(machine_name, tunnel_id)
    except OperationError as error:
        audit.annotate(request, error=error.message)
        return HttpResponse(error.message, status=error.status)
    return _back(request)
