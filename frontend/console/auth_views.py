from django.shortcuts import render, HttpResponse, redirect, reverse
from django.http import StreamingHttpResponse
from .models import Machine
import requests, math, uuid, socket
from dateutil import parser 
from django.contrib.auth.decorators import login_required
from django.contrib.auth import authenticate, login, logout
from os import environ, path
from kubernetes import client, config
from kubernetes.client.rest import ApiException
from django.conf import settings
import resend
from django.views.decorators.clickjacking import xframe_options_exempt
from django.utils.http import url_has_allowed_host_and_scheme
from . import audit

def login_view(request):
    if request.user.is_authenticated:
        return redirect('index')
    if request.method == 'POST':
        username = request.POST.get('username')
        password = request.POST.get('password')
        user = authenticate(request, username=username, password=password)
        if user is not None and user.is_active:
            login(request, user)
            audit.annotate(request, actor=user)
            next_url = request.POST.get('next')
            if next_url and url_has_allowed_host_and_scheme(
                next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
            ):
                return redirect(next_url)
            else:
                return redirect('index')
        else:
            audit.annotate(
                request,
                outcome="failure",
                action="auth.login_failed",
                actor=(username or "")[:150],
                description=f"Failed sign-in attempt for {username or '(blank username)'}",
            )
            return render(request, 'login.html', {'error': 'invalid username/password or deactivated account'})
    return render(request, 'login.html')

def logout_view(request):
    if request.user.is_authenticated:
        audit.annotate(request, actor=request.user)
    logout(request)
    return redirect('login')
