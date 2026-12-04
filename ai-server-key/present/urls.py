from django.urls import path

from portal import views

urlpatterns = [
    path("", views.home, name="home"),
    path("admin/", views.admin_page, name="admin"),
    path("admin/generate-key", views.generate_key, name="generate"),
    path("admin/resign", views.resign, name="resign"),
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("chat/", views.chat_page, name="chat"),
    path("ai/chat", views.ai_chat, name="ai_chat"),
]
