from django.urls import path

from . import views

app_name = "assistant_api"
urlpatterns = [
    path("conversations/", views.conversations, name="conversations"),
    path("conversations/adopt/", views.adopt, name="adopt"),
    path("conversations/<uuid:conversation_id>/", views.retrieve, name="retrieve"),
    path("conversations/<uuid:conversation_id>/history/", views.history, name="history"),
    path("conversations/<uuid:conversation_id>/send/", views.send, name="send"),
    path("conversations/<uuid:conversation_id>/turns/by-request/<uuid:request_id>/",
         views.turn_status, name="turn-status"),
    path("conversations/<uuid:conversation_id>/interrupt/", views.interrupt, name="interrupt"),
    path("conversations/<uuid:conversation_id>/archive/", views.archive, name="archive"),
    path("conversations/<uuid:conversation_id>/unarchive/", views.unarchive, name="unarchive"),
    path("proposals/<uuid:proposal_id>/", views.inspect_proposal, name="proposal"),
    path("proposals/<uuid:proposal_id>/confirm/", views.confirm, name="confirm"),
    path("proposals/<uuid:proposal_id>/reject/", views.reject, name="reject"),
    path("profiles/", views.profiles, name="profiles"),
    path("tools/", views.tools, name="tools"),
]
