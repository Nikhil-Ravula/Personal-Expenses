import json
from decimal import Decimal
from datetime import date, timedelta
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, authenticate, logout
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.db.models import Sum, Count
from django.core.paginator import Paginator
from django.conf import settings
from django.views.decorators.csrf import csrf_exempt
import logging

logger = logging.getLogger(__name__)

from .models import Expense, Category, Budget, TelegramLink
from .forms import ExpenseForm, RegisterForm
from .services.analytics_service import get_dashboard_analytics, filter_and_sort_expenses
from .services.budget_service import check_budget_thresholds_after_expense
from .services.pdf_generator import generate_expense_pdf


@login_required
def dashboard_view(request):
    analytics = get_dashboard_analytics(request.user)
    cat_labels = [c['category__name'] for c in analytics['category_rows']]
    cat_data = [float(c['total']) for c in analytics['category_rows']]
    trend_labels = [t['label'] for t in analytics['trend']]
    trend_data = [t['total'] for t in analytics['trend']]

    context = {
        'status': analytics['status'],
        'cat_labels_json': json.dumps(cat_labels),
        'cat_data_json': json.dumps(cat_data),
        'trend_labels_json': json.dumps(trend_labels),
        'trend_data_json': json.dumps(trend_data),
        'top_category': analytics['top_category'],
        'recent_expenses': analytics['recent_expenses'],
        'transaction_count': analytics['transaction_count'],
        'current_month_name': analytics['current_month_name'],
        'days_in_month': analytics['days_in_month'],
        'day_of_month': analytics['day_of_month'],
        'days_left': analytics['days_left'],
        'daily_avg_spent': analytics['daily_avg_spent'],
        'daily_safe_spend': analytics['daily_safe_spend'],
    }
    return render(request, 'tracker/dashboard.html', context)


@login_required
def expenses_list_view(request):
    user = request.user
    query = request.GET.get('q', '').strip()
    category_id = request.GET.get('category')
    sort_by = request.GET.get('sort', '-date')

    qs, filter_label = filter_and_sort_expenses(
        user=user,
        query=query,
        category_id=category_id,
        sort_by=sort_by,
        default_to_current_month=False,
    )

    # Total of filtered results
    filtered_total = qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
    filtered_count = qs.count()

    # Pagination
    paginator = Paginator(qs, 15)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    categories = Category.objects.filter(user=user).order_by('name')

    context = {
        'page_obj': page_obj,
        'categories': categories,
        'query': query,
        'selected_category': int(category_id) if category_id and category_id.isdigit() else '',
        'sort_by': sort_by,
        'filtered_total': filtered_total,
        'filtered_count': filtered_count,
        'filter_label': filter_label,
    }
    return render(request, 'tracker/expenses.html', context)


@login_required
def expense_create_view(request):
    user = request.user
    if request.method == 'POST':
        form = ExpenseForm(request.POST, user=user)
        if form.is_valid():
            expense = form.save(commit=False)
            expense.user = user
            expense.created_via = 'web'

            # Handle new category creation on the fly
            new_cat_name = form.cleaned_data.get('new_category', '').strip()
            if new_cat_name:
                category, _ = Category.objects.get_or_create(
                    user=user,
                    name=new_cat_name.capitalize()
                )
                expense.category = category
            elif not expense.category_id:
                # Fallback to default Food or first category
                first_cat = Category.objects.filter(user=user).first()
                if not first_cat:
                    first_cat = Category.objects.create(user=user, name='General')
                expense.category = first_cat

            expense.save()
            messages.success(request, f"Expense '{expense.type}' of ₹{expense.amount} added successfully!")

            # Budget threshold check
            alerts = check_budget_thresholds_after_expense(user, expense.date)
            for alert in alerts:
                # Remove markdown formatting for web flash message
                clean_alert = alert.replace('*', '')
                messages.warning(request, clean_alert)

            return redirect('expenses')
    else:
        form = ExpenseForm(user=user, initial={'date': timezone.localdate()})

    context = {
        'form': form,
        'title': 'Add New Expense',
        'button_text': 'Add Expense',
    }
    return render(request, 'tracker/expense_form.html', context)


@login_required
def expense_edit_view(request, pk):
    user = request.user
    expense = get_object_or_404(Expense, pk=pk, user=user)

    if request.method == 'POST':
        form = ExpenseForm(request.POST, instance=expense, user=user)
        if form.is_valid():
            new_cat_name = form.cleaned_data.get('new_category', '').strip()
            if new_cat_name:
                category, _ = Category.objects.get_or_create(
                    user=user,
                    name=new_cat_name.capitalize()
                )
                expense.category = category
            form.save()
            messages.success(request, f"Expense '{expense.type}' updated successfully!")
            return redirect('expenses')
    else:
        form = ExpenseForm(instance=expense, user=user)

    context = {
        'form': form,
        'title': 'Edit Expense',
        'button_text': 'Save Changes',
        'is_edit': True,
        'expense': expense,
    }
    return render(request, 'tracker/expense_form.html', context)


@login_required
def expense_delete_view(request, pk):
    user = request.user
    expense = get_object_or_404(Expense, pk=pk, user=user)
    if request.method == 'POST':
        exp_title = expense.type
        expense.delete()
        messages.info(request, f"Expense '{exp_title}' was deleted.")
        return redirect('expenses')
    return redirect('expenses')


@login_required
def export_pdf_view(request):
    user = request.user
    query = request.GET.get('q', '').strip()
    category_id = request.GET.get('category')

    qs, filter_label = filter_and_sort_expenses(
        user=user,
        query=query,
        category_id=category_id,
        sort_by='-date',
        default_to_current_month=False,
    )

    pdf_bytes, filename = generate_expense_pdf(
        expenses_qs=qs,
        title="Expense Report",
        filter_label=filter_label,
        user=user
    )

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required
def telegram_redirect_view(request):
    user = request.user
    link, _ = TelegramLink.objects.get_or_create(user=user)
    bot_username = getattr(settings, 'TELEGRAM_BOT_USERNAME', 'samrt_personal_tracker_bot')

    if not link.is_linked:
        if not link.link_code:
            link.generate_code()
        url = f"https://t.me/{bot_username}?start={link.link_code}"
    else:
        url = f"https://t.me/{bot_username}"

    return redirect(url)


@login_required
def profile_view(request):
    user = request.user
    link, _ = TelegramLink.objects.get_or_create(user=user)
    bot_username = getattr(settings, 'TELEGRAM_BOT_USERNAME', 'samrt_personal_tracker_bot')

    # Automatically ensure link code is generated so direct Telegram deep-link is ready
    if not link.is_linked and not link.link_code:
        link.generate_code()

    if request.method == 'POST':
        if 'generate_code' in request.POST:
            code = link.generate_code()
            messages.success(request, f"New Telegram link code generated: {code}")
            return redirect('profile')
        elif 'unlink' in request.POST:
            link.chat_id = None
            link.linked_at = None
            link.save()
            messages.info(request, "Telegram account unlinked.")
            return redirect('profile')

    # Current month's budget
    now = timezone.localdate()
    current_budget = Budget.objects.filter(user=user, month=now.month, year=now.year).first()

    telegram_url = f"https://t.me/{bot_username}?start={link.link_code}" if link.link_code and not link.is_linked else f"https://t.me/{bot_username}"

    context = {
        'user': user,
        'link': link,
        'current_budget': current_budget,
        'current_month_name': now.strftime("%B %Y"),
        'bot_username': bot_username,
        'telegram_url': telegram_url,
    }
    return render(request, 'tracker/profile.html', context)


@login_required
def set_budget_view(request):
    if request.method == 'POST':
        user = request.user
        amount_str = request.POST.get('amount', '').strip()
        month_str = request.POST.get('month')
        year_str = request.POST.get('year')

        now = timezone.localdate()
        month = int(month_str) if month_str and month_str.isdigit() else now.month
        year = int(year_str) if year_str and year_str.isdigit() else now.year

        try:
            amount = Decimal(amount_str)
            if amount < 0:
                raise ValueError("Amount cannot be negative")

            budget, created = Budget.objects.update_or_create(
                user=user,
                month=month,
                year=year,
                defaults={
                    'amount': amount,
                    'notified_80': False,
                    'notified_100': False
                }
            )
            messages.success(request, f"Budget for {date(year, month, 1).strftime('%B %Y')} set to ₹{amount:,.2f}!")
        except Exception as e:
            messages.error(request, f"Invalid budget amount: {e}")

    return redirect(request.META.get('HTTP_REFERER', 'dashboard'))


def register_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard')

    if request.method == 'POST':
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save(commit=False)
            user.set_password(form.cleaned_data['password'])
            user.save()
            # Log in immediately
            login(request, user)
            messages.success(request, f"Welcome to Smart Tracker, {user.username}! Your account is ready.")
            return redirect('dashboard')
    else:
        form = RegisterForm()

    return render(request, 'tracker/register.html', {'form': form})


def login_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard')

    if request.method == 'POST':
        form = AuthenticationForm(request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            login(request, user)
            messages.success(request, f"Welcome back, {user.username}!")
            next_url = request.GET.get('next', 'dashboard')
            return redirect(next_url)
        else:
            messages.error(request, "Invalid username or password.")
    else:
        form = AuthenticationForm()

    return render(request, 'tracker/login.html', {'form': form})


def logout_view(request):
    logout(request)
    messages.info(request, "You have been logged out.")
    return redirect('login')


@login_required
def categories_view(request):
    user = request.user
    show_filter = request.GET.get('filter', 'all')  # 'all' or 'empty'

    categories = (
        Category.objects.filter(user=user)
        .annotate(
            expense_count=Count('expenses'),
            total_spent=Sum('expenses__amount')
        )
        .order_by('name')
    )

    total_categories = categories.count()
    empty_categories = [c for c in categories if c.expense_count == 0]
    active_categories = [c for c in categories if c.expense_count > 0]
    empty_count = len(empty_categories)
    active_count = len(active_categories)

    if show_filter == 'empty':
        displayed_categories = empty_categories
    else:
        displayed_categories = list(categories)

    context = {
        'categories': displayed_categories,
        'total_categories': total_categories,
        'empty_count': empty_count,
        'active_count': active_count,
        'current_filter': show_filter,
    }
    return render(request, 'tracker/categories.html', context)


@login_required
def category_create_view(request):
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        if not name:
            messages.error(request, "Please enter a category name.")
        else:
            cat_clean = name.capitalize()
            cat, created = Category.objects.get_or_create(user=request.user, name=cat_clean)
            if created:
                messages.success(request, f"Category '{cat.name}' created successfully!")
            else:
                messages.info(request, f"Category '{cat.name}' already exists.")
    return redirect('categories')


@login_required
def category_delete_view(request, pk):
    if request.method == 'POST':
        category = get_object_or_404(Category, pk=pk, user=request.user)
        expense_count = category.expenses.count()
        if expense_count > 0:
            messages.error(
                request,
                f"Cannot delete '{category.name}' because it contains {expense_count} expense(s). "
                "Only empty categories can be deleted to protect your expense records."
            )
        else:
            cat_name = category.name
            category.delete()
            messages.success(request, f"Empty category '{cat_name}' deleted successfully.")
    return redirect('categories')


@csrf_exempt
async def telegram_webhook_view(request):
    """
    Handle incoming Telegram Webhook updates.
    Allows the Telegram bot to run 24/7 automatically on PythonAnywhere
    without needing background tasks or polling commands.
    """
    if request.method == 'POST':
        try:
            data = json.loads(request.body.decode('utf-8'))
            from tracker.bot.runner import get_or_create_bot_app
            from telegram import Update

            app = await get_or_create_bot_app()
            if app:
                update = Update.de_json(data, app.bot)
                await app.process_update(update)
        except Exception as e:
            logger.error(f"[Telegram Webhook Error]: {e}")
        return HttpResponse("OK")

    return HttpResponse("Smart Expense Tracker Telegram Webhook Endpoint. Send POST updates here.")

