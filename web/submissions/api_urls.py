"""Machine-facing submission endpoints, beside the roster and ratings feeds."""

from django.urls import path

from submissions import views

app_name = "submissions_api"

urlpatterns = [
    path("submissions/", views.submit, name="submit"),
    path("submissions/<int:pk>/", views.status, name="status"),
]
