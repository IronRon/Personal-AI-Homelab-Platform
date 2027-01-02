from django.conf import settings
from django.http import HttpResponsePermanentRedirect, JsonResponse
from django.urls import Resolver404, resolve
from django.utils.http import escape_leading_slashes
from django.views.decorators.cache import never_cache
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from apps.core.monitoring import database_status, ollama_cache, system_cache

from .exceptions import ERRORS

API_VERSION = 'v1'


def not_found(request):
    if settings.APPEND_SLASH and request.method in ('GET', 'HEAD') and not request.path_info.endswith('/'):
        try:
            match = resolve(request.path_info + '/', urlconf=getattr(request, 'urlconf', None))
        except Resolver404:
            match = None
        if match and match.func is not not_found and getattr(match.func, 'should_append_slash', True):
            return HttpResponsePermanentRedirect(escape_leading_slashes(
                request.get_full_path(force_append_slash=True),
            ))
    code, message = ERRORS[404]
    return JsonResponse({'error': {'code': code, 'message': message, 'fields': {}}}, status=404)


@never_cache
@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def health(request):
    return Response({'data': {'status': 'ok', 'api_version': API_VERSION}})


@never_cache
@api_view(['GET'])
def readiness(request):
    database = database_status()
    ready = database['state'] == 'available'
    return Response(
        {
            'data': {
                'status': 'ready' if ready else 'not_ready',
                'dependencies': {'database': database},
            },
        },
        status=200 if ready else 503,
    )


@never_cache
@api_view(['GET'])
def version(request):
    return Response({'data': {'api_version': API_VERSION}})


@never_cache
@api_view(['GET'])
def system_monitoring(request):
    return Response({'data': system_cache.get()})


@never_cache
@api_view(['GET'])
def system_ollama(request):
    return Response({'data': ollama_cache.get()})
