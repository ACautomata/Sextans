from django.urls import include, path

urlpatterns = [
    path("", include("adapter.web.urls")),
]
