from importlib.util import find_spec

from django.urls import path

from . import views

app_name = "lessons"

urlpatterns = [
    path("import-json/", views.import_json, name="import_json"),
    path("lessons/", views.lesson_list, name="lesson_list"),
    path("lessons/<int:lesson_id>/", views.lesson_detail, name="lesson_detail"),
    path("imports/", views.import_log_list, name="import_log_list"),
]

# Some deployments install this integration alongside the core apps.
if find_spec("lessons.voicechange_views") is not None:
    from . import voicechange_views

    urlpatterns += [
        path("voicechange/", voicechange_views.voicechange_console, name="voicechange_console"),
        path("voicechange/api/health", voicechange_views.voicechange_health, name="voicechange_health"),
        path("voicechange/api/profiles", voicechange_views.voicechange_profiles, name="voicechange_profiles"),
        path("voicechange/api/jobs", voicechange_views.voicechange_jobs, name="voicechange_jobs"),
        path("voicechange/api/tts", voicechange_views.voicechange_tts, name="voicechange_tts"),
        path("voicechange/api/jobs/<str:job_id>", voicechange_views.voicechange_job_status, name="voicechange_job_status"),
        path("voicechange/api/jobs/<str:job_id>/audio", voicechange_views.voicechange_job_audio, name="voicechange_job_audio"),
    ]
