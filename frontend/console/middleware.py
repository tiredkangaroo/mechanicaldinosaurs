# class SubdomainMiddleware:
#     def __init__(self, get_response):
#         self.get_response = get_response

#     def __call__(self, request):
#         host = request.get_host().split(':')[0]  # remove port
#         host_parts = host.split('.')

#         request.vm_name = None
#         request.machine_name = None

#         # get subdomain from host
#         if 'localhost' in host:
#             # 'wildcard', 'vms', 'localhost'
#             if len(host_parts) >= 4 and host_parts[-3] == 'vms':
#                 request.vm_name = host_parts[0]
#                 request.machine_name = host_parts[-2]
#         else:
#             # 'name', 'vms', 'machine' 'mechanicaldinosaurs', 'net'
#             if len(host_parts) >= 5 and host_parts[-4] == 'vms':
#                 request.vm_name = host_parts[0]
#                 request.machine_name = host_parts[-3]

#         return self.get_response(request)

from .models import AuditLog
from django.contrib.auth.models import User
from django.urls import resolve, Resolver404
import json

# this is basically just a request logger :sob:
class AuditLoggerMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response 

    def __call__(self, request):
        # Do not log headers or request bodies: they can contain session
        # cookies, passwords, API tokens, and other credentials.
        try:
            route = resolve(request.path_info).route
        except Resolver404:
            route = "<unmatched>"
        detail = json.dumps({"method": request.method, "route": route})
        u = request.user
        if not isinstance(u, User):
            u = None
        ipaddr = request.META.get('HTTP_X_FORWARDED_FOR', '').split(',')[0].strip() or request.META.get('REMOTE_ADDR')
        new_log = AuditLog(action=f"{request.method} {route}", detail=detail, ipaddr=ipaddr, user=u)
        new_log.save()
        return self.get_response(request)
