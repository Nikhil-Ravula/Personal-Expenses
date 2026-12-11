from django.urls import path
from . import views, api_views

urlpatterns = [
    path('', views.dashboard_view, name='dashboard'),
    path('expenses/', views.expenses_list_view, name='expenses'),
    path('expenses/add/', views.expense_create_view, name='expense_add'),
    path('expenses/<int:pk>/edit/', views.expense_edit_view, name='expense_edit'),
    path('expenses/<int:pk>/delete/', views.expense_delete_view, name='expense_delete'),
    path('export/pdf/', views.export_pdf_view, name='export_pdf'),
    path('profile/', views.profile_view, name='profile'),
    path('telegram/', views.telegram_redirect_view, name='telegram_redirect'),
    path('telegram/webhook/', views.telegram_webhook_view, name='telegram_webhook'),
    path('budget/set/', views.set_budget_view, name='set_budget'),
    path('categories/', views.categories_view, name='categories'),
    path('categories/create/', views.category_create_view, name='category_create'),
    path('categories/<int:pk>/delete/', views.category_delete_view, name='category_delete'),
    path('register/', views.register_view, name='register'),
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),

    # Mobile / Flutter REST API Endpoints
    path('api/health/', api_views.api_health_view, name='api_health'),
    path('api/auth/login/', api_views.api_login_view, name='api_login'),
    path('api/auth/register/', api_views.api_register_view, name='api_register'),
    path('api/auth/me/', api_views.api_me_view, name='api_me'),
    path('api/telegram-link/', api_views.api_telegram_link_view, name='api_telegram_link'),
    path('api/dashboard/', api_views.api_dashboard_view, name='api_dashboard'),
    path('api/expenses/', api_views.api_expenses_view, name='api_expenses'),
    path('api/expenses/<int:pk>/', api_views.api_expense_detail_view, name='api_expense_detail'),
    path('api/categories/', api_views.api_categories_view, name='api_categories'),
    path('api/categories/<int:pk>/', api_views.api_category_detail_view, name='api_category_detail'),
    path('api/budget/', api_views.api_budget_view, name='api_budget'),
    path('api/export/pdf/', api_views.api_export_pdf_view, name='api_export_pdf'),
]
