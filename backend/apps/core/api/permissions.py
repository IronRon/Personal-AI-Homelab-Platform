from rest_framework.permissions import BasePermission

from apps.core.owner_auth import is_owner


class IsOwner(BasePermission):
    def has_permission(self, request, view):
        return is_owner(request.user)
