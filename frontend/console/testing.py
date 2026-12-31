"""Helpers for the tests."""

from django.contrib.auth.models import User

from .models import UserAccess
from .permissions import PERMISSIONS


def user_with(permissions, username="someone", password=None, **fields):
    """A user, who isn't a superuser, with exactly these permissions."""
    user = User.objects.create_user(username=username, password=password, **fields)
    UserAccess.objects.create(user=user, permissions=list(permissions))
    return user


def full_user(username="someone", password=None, **fields):
    """A user with every permission, but not a superuser."""
    return user_with(PERMISSIONS, username, password, **fields)
