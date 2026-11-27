import hashlib

from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from kubernetes.client.rest import ApiException

from . import k3
from .api_key_permissions import RESTART_DEPLOYMENT_PERMISSION
from .models import APIKey


def _authenticate_api_key(request):
    authorization = request.headers.get("Authorization", "")
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer" or not token or " " in token:
        return None

    key_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    api_key = APIKey.objects.select_related("user").filter(
        key_hash=key_hash,
        revoked_at__isnull=True,
        user__is_active=True,
    ).first()
    if api_key:
        APIKey.objects.filter(pk=api_key.pk).update(last_used_at=timezone.now())
    return api_key


@csrf_exempt
@require_POST
def restart_deployment(request, namespace, deployment_name):
    api_key = _authenticate_api_key(request)
    if api_key is None:
        return JsonResponse(
            {"error": "A valid API key is required."},
            status=401,
            headers={"WWW-Authenticate": "Bearer"},
        )
    if RESTART_DEPLOYMENT_PERMISSION not in api_key.permissions:
        return JsonResponse({"error": "This API key lacks the required permission."}, status=403)

    try:
        k3.configure()
        restarted_at = timezone.now().isoformat().replace("+00:00", "Z")
        k3.kube_app_api.patch_namespaced_deployment(
            name=deployment_name,
            namespace=namespace,
            body={
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {
                                "kubectl.kubernetes.io/restartedAt": restarted_at,
                            }
                        }
                    }
                }
            },
        )
    except ApiException as error:
        if error.status == 404:
            return JsonResponse({"error": "Deployment not found."}, status=404)
        return JsonResponse({"error": "Could not restart deployment."}, status=503)
    except Exception:
        return JsonResponse({"error": "Could not restart deployment."}, status=503)

    return JsonResponse(
        {
            "status": "restarting",
            "namespace": namespace,
            "deployment": deployment_name,
        },
        status=202,
    )
