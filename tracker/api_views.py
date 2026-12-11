import calendar
import hashlib
import hmac
import json
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from functools import wraps

from django.conf import settings
from django.contrib.auth import authenticate
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db.models import Sum, Count, Q
from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from tracker.models import Budget, Category, Expense, TelegramLink
from tracker.services.analytics_service import (
    get_dashboard_analytics,
    get_previous_month_year,
    filter_and_sort_expenses,
)
from tracker.services.budget_service import (
    check_budget_thresholds_after_expense,
    get_all_time_budget_status,
    get_budget_status,
)
from tracker.services.pdf_generator import generate_expense_pdf


API_TOKEN_SALT = 'smart-tracker-mobile-api-v1'
API_TOKEN_MAX_AGE = 60 * 60 * 24 * 30  # 30 days


# --------------------------------------------------------------------------
# Authentication & Serialization Helpers
# --------------------------------------------------------------------------

def _password_fingerprint(user: User) -> str:
    return hashlib.sha256(user.password.encode('utf-8')).hexdigest()[:16]


def generate_api_token(user: User) -> str:
    payload = {'uid': user.pk, 'pw': _password_fingerprint(user)}
    return signing.dumps(payload, salt=API_TOKEN_SALT)


def get_user_from_token(token: str):
    if not token:
        return None
    try:
        payload = signing.loads(token, salt=API_TOKEN_SALT, max_age=API_TOKEN_MAX_AGE)
    except signing.BadSignature:
        return None

    user_id = payload.get('uid')
    pw_fp = payload.get('pw', '')
    if not user_id:
        return None

    user = User.objects.filter(pk=user_id, is_active=True).first()
    if not user:
        return None

    if not hmac.compare_digest(_password_fingerprint(user), str(pw_fp)):
        return None
    return user


def _extract_bearer_token(request) -> str:
    auth_header = request.META.get('HTTP_AUTHORIZATION', '').strip()
    if auth_header.lower().startswith('bearer '):
        return auth_header[7:].strip()
    return ''


def _json_error(message: str, status: int = 400) -> JsonResponse:
    return JsonResponse({'error': message}, status=status)


def api_auth_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        token = _extract_bearer_token(request)
        user = get_user_from_token(token)
        if not user:
            return _json_error("Authentication required or token expired.", status=401)
        request.api_user = user
        return view_func(request, *args, **kwargs)
    return wrapper


def _parse_json_body(request):
    if not request.body:
        return {}
    try:
        data = json.loads(request.body.decode('utf-8'))
        return data if isinstance(data, dict) else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _strip_html(text: str) -> str:
    return re.sub(r'<[^>]+>', '', text or '').strip()


def _serialize_user(user: User) -> dict:
    return {
        'id': user.pk,
        'username': user.username,
        'email': user.email or '',
    }


def _serialize_telegram_link(user: User) -> dict:
    link, _ = TelegramLink.objects.get_or_create(user=user)
    if not link.is_linked and not link.link_code:
        link.generate_code()

    bot_username = getattr(settings, 'TELEGRAM_BOT_USERNAME', 'samrt_personal_tracker_bot')
    telegram_url = (
        f"https://t.me/{bot_username}?start={link.link_code}"
        if link.link_code and not link.is_linked
        else f"https://t.me/{bot_username}"
    )
    return {
        'is_linked': link.is_linked,
        'link_code': link.link_code or '',
        'linked_at': link.linked_at.isoformat() if link.linked_at else None,
        'bot_username': bot_username,
        'telegram_url': telegram_url,
    }


def _serialize_expense(exp: Expense) -> dict:
    return {
        'id': exp.pk,
        'category_id': exp.category_id,
        'category_name': exp.category.name if exp.category_id else 'Uncategorized',
        'type': exp.type,
        'amount': float(exp.amount),
        'amount_str': f"{exp.amount:.2f}",
        'date': exp.date.isoformat(),
        'created_via': exp.created_via,
        'created_at': exp.created_at.isoformat() if exp.created_at else None,
    }


def _serialize_budget_status(status: dict) -> dict:
    m = status['month']
    y = status['year']
    return {
        'has_budget': status['has_budget'],
        'budget_amount': float(status['budget_amount']),
        'total_spent': float(status['total_spent']),
        'remaining': float(status['remaining']),
        'percent_spent': status['percent_spent'],
        'is_over': status['is_over'],
        'month': m,
        'year': y,
        'month_name': date(y, m, 1).strftime('%B %Y'),
    }


def _parse_int_param(value, min_val=None, max_val=None):
    if value is None or str(value).strip() == '':
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if min_val is not None and parsed < min_val:
        return None
    if max_val is not None and parsed > max_val:
        return None
    return parsed


def _parse_expense_payload(user: User, data: dict, existing: Expense = None):
    """
    Validates expense create/update payload.
    Returns (cleaned_dict, error_message).
    """
    exp_type = data.get('type') if 'type' in data else (existing.type if existing else '')
    exp_type = str(exp_type or '').strip()
    if not exp_type:
        return None, "Item description ('type') is required."
    if len(exp_type) > 200:
        return None, "Description cannot exceed 200 characters."

    if 'amount' in data:
        try:
            amount_val = Decimal(str(data['amount']).replace(',', '').strip())
        except (InvalidOperation, ValueError, TypeError):
            return None, "Invalid expense amount."
    elif existing is not None:
        amount_val = existing.amount
    else:
        return None, "Expense amount is required."

    if amount_val <= Decimal('0.00'):
        return None, "Amount must be greater than zero."

    if 'date' in data and data['date'] is not None and str(data['date']).strip() != '':
        try:
            date_val = date.fromisoformat(str(data['date']).strip())
        except ValueError:
            return None, "Invalid date format. Expected YYYY-MM-DD."
    elif existing is not None:
        date_val = existing.date
    else:
        date_val = timezone.localdate()

    new_cat_name = str(data.get('new_category') or '').strip()
    category = None
    if new_cat_name:
        if len(new_cat_name) > 100:
            return None, "Category name cannot exceed 100 characters."
        category, _ = Category.objects.get_or_create(
            user=user, name=new_cat_name.capitalize()
        )
    elif 'category_id' in data and data['category_id'] is not None:
        cat_id = _parse_int_param(data['category_id'], min_val=1)
        category = Category.objects.filter(pk=cat_id, user=user).first() if cat_id else None
        if not category:
            return None, "Selected category not found."
    elif 'category_name' in data and str(data['category_name'] or '').strip():
        cname = str(data['category_name']).strip().capitalize()
        category, _ = Category.objects.get_or_create(user=user, name=cname)
    elif existing is not None:
        category = existing.category
    else:
        category = Category.objects.filter(user=user).first()
        if not category:
            category = Category.objects.create(user=user, name='General')

    return {
        'type': exp_type,
        'amount': amount_val,
        'date': date_val,
        'category': category,
    }, None


# --------------------------------------------------------------------------
# Health & Auth Endpoints
# --------------------------------------------------------------------------

@csrf_exempt
def api_health_view(request):
    if request.method != 'GET':
        return _json_error("Method not allowed.", status=405)
    return JsonResponse({
        'status': 'ok',
        'app': 'Smart Expense Tracker',
        'version': '1.0',
    })


@csrf_exempt
def api_login_view(request):
    if request.method != 'POST':
        return _json_error("Method not allowed.", status=405)

    data = _parse_json_body(request)
    if data is None:
        return _json_error("Invalid JSON payload.")

    username = str(data.get('username') or '').strip()
    password = str(data.get('password') or '')
    if not username or not password:
        return _json_error("Username and password are required.")

    user = authenticate(request, username=username, password=password)
    if not user:
        return _json_error("Invalid username or password.", status=401)
    if not user.is_active:
        return _json_error("Account is disabled.", status=403)

    return JsonResponse({
        'token': generate_api_token(user),
        'user': _serialize_user(user),
    })


@csrf_exempt
def api_register_view(request):
    if request.method != 'POST':
        return _json_error("Method not allowed.", status=405)

    data = _parse_json_body(request)
    if data is None:
        return _json_error("Invalid JSON payload.")

    username = str(data.get('username') or '').strip()
    email = str(data.get('email') or '').strip()
    password = str(data.get('password') or '')
    confirm_password = data.get('confirm_password')

    if not username:
        return _json_error("Username is required.")
    if len(username) > 150:
        return _json_error("Username is too long.")
    if User.objects.filter(username=username).exists():
        return _json_error("That username is already taken.")

    if email:
        try:
            validate_email(email)
        except ValidationError:
            return _json_error("Please enter a valid email address.")

    if not password:
        return _json_error("Password is required.")
    if confirm_password is not None and password != str(confirm_password):
        return _json_error("Passwords do not match.")

    temp_user = User(username=username, email=email)
    try:
        validate_password(password, user=temp_user)
    except ValidationError as exc:
        return _json_error(" ".join(exc.messages))

    user = User.objects.create_user(username=username, email=email, password=password)
    return JsonResponse({
        'token': generate_api_token(user),
        'user': _serialize_user(user),
    }, status=201)


@csrf_exempt
@api_auth_required
def api_me_view(request):
    if request.method != 'GET':
        return _json_error("Method not allowed.", status=405)

    user = request.api_user
    now = timezone.localdate()
    return JsonResponse({
        'user': _serialize_user(user),
        'telegram_link': _serialize_telegram_link(user),
        'current_month_name': now.strftime('%B %Y'),
    })


@csrf_exempt
@api_auth_required
def api_telegram_link_view(request):
    user = request.api_user
    if request.method == 'GET':
        return JsonResponse({'telegram_link': _serialize_telegram_link(user)})

    if request.method != 'POST':
        return _json_error("Method not allowed.", status=405)

    data = _parse_json_body(request)
    if data is None:
        return _json_error("Invalid JSON payload.")

    action = str(data.get('action') or 'generate').strip().lower()
    link, _ = TelegramLink.objects.get_or_create(user=user)
    if action == 'generate':
        link.generate_code()
    elif action == 'unlink':
        link.chat_id = None
        link.linked_at = None
        link.save(update_fields=['chat_id', 'linked_at'])
    else:
        return _json_error("Unsupported action. Use 'generate' or 'unlink'.")

    return JsonResponse({'telegram_link': _serialize_telegram_link(user)})


# --------------------------------------------------------------------------
# Dashboard Endpoint
# --------------------------------------------------------------------------

@csrf_exempt
@api_auth_required
def api_dashboard_view(request):
    if request.method != 'GET':
        return _json_error("Method not allowed.", status=405)

    user = request.api_user
    today = timezone.localdate()
    month = _parse_int_param(request.GET.get('month'), min_val=1, max_val=12) or today.month
    year = _parse_int_param(request.GET.get('year'), min_val=2000, max_val=2100) or today.year

    if month == today.month and year == today.year:
        target_date = today
    else:
        _, last_day = calendar.monthrange(year, month)
        target_date = date(year, month, last_day)

    analytics = get_dashboard_analytics(user, target_date=target_date)
    status = analytics['status']
    total_spent = float(status['total_spent'])

    breakdown = []
    for row in analytics['category_rows']:
        row_total = float(row['total'] or 0)
        pct = round((row_total / total_spent) * 100, 1) if total_spent > 0 else 0.0
        breakdown.append({
            'name': row['category__name'],
            'total': row_total,
            'count': row['count'],
            'percent': pct,
        })

    return JsonResponse({
        'current_month_name': analytics['current_month_name'],
        'month': analytics['month'],
        'year': analytics['year'],
        'budget': _serialize_budget_status(status),
        'transaction_count': analytics['transaction_count'],
        'top_category': analytics['top_category'],
        'days_in_month': analytics['days_in_month'],
        'day_of_month': analytics['day_of_month'],
        'days_left': analytics['days_left'],
        'daily_avg_spent': float(analytics['daily_avg_spent']),
        'daily_safe_spend': float(analytics['daily_safe_spend']),
        'category_breakdown': breakdown,
        'monthly_trend': analytics['trend'],
        'recent_expenses': [_serialize_expense(e) for e in analytics['recent_expenses']],
    })


# --------------------------------------------------------------------------
# Expenses Endpoints
# --------------------------------------------------------------------------

def _extract_filter_params(request, default_current_default: bool = False):
    query = request.GET.get('q', '').strip()
    category_id = _parse_int_param(request.GET.get('category_id') or request.GET.get('category'), min_val=1)
    sort_by = request.GET.get('sort', '-date').strip()
    month = _parse_int_param(request.GET.get('month'), min_val=1, max_val=12)
    year = _parse_int_param(request.GET.get('year'), min_val=2000, max_val=2100)
    all_param = request.GET.get('all', '').strip().lower()
    all_time = all_param in ('true', '1', 'yes')
    default_current_raw = request.GET.get('default_current', '').strip().lower()
    if default_current_raw in ('true', '1', 'yes'):
        default_to_current_month = True
    elif default_current_raw in ('false', '0', 'no'):
        default_to_current_month = False
    else:
        default_to_current_month = default_current_default

    return {
        'query': query,
        'category_id': category_id,
        'sort_by': sort_by,
        'month': month,
        'year': year,
        'all_time': all_time,
        'default_to_current_month': default_to_current_month,
    }


@csrf_exempt
@api_auth_required
def api_expenses_view(request):
    user = request.api_user

    if request.method == 'GET':
        params = _extract_filter_params(request, default_current_default=False)
        qs, filter_label = filter_and_sort_expenses(user=user, **params)

        filtered_total = qs.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        filtered_count = qs.count()

        page_num = _parse_int_param(request.GET.get('page'), min_val=1) or 1
        page_size = _parse_int_param(request.GET.get('page_size'), min_val=1, max_val=100) or 25

        paginator = Paginator(qs, page_size)
        page_obj = paginator.get_page(page_num)

        return JsonResponse({
            'results': [_serialize_expense(e) for e in page_obj.object_list],
            'filtered_total': float(filtered_total),
            'filtered_count': filtered_count,
            'filter_label': filter_label,
            'page': page_obj.number,
            'total_pages': paginator.num_pages,
            'has_next': page_obj.has_next(),
            'has_previous': page_obj.has_previous(),
        })

    if request.method == 'POST':
        data = _parse_json_body(request)
        if data is None:
            return _json_error("Invalid JSON payload.")

        cleaned, err = _parse_expense_payload(user, data)
        if err:
            return _json_error(err)

        expense = Expense.objects.create(
            user=user,
            category=cleaned['category'],
            type=cleaned['type'],
            amount=cleaned['amount'],
            date=cleaned['date'],
            created_via='web',
        )
        alerts = [_strip_html(a) for a in check_budget_thresholds_after_expense(user, expense.date)]
        return JsonResponse({
            'expense': _serialize_expense(expense),
            'alerts': alerts,
        }, status=201)

    return _json_error("Method not allowed.", status=405)


@csrf_exempt
@api_auth_required
def api_expense_detail_view(request, pk: int):
    user = request.api_user
    expense = Expense.objects.filter(pk=pk, user=user).select_related('category').first()
    if not expense:
        return _json_error("Expense not found.", status=404)

    if request.method == 'GET':
        return JsonResponse({'expense': _serialize_expense(expense)})

    if request.method in ('PUT', 'PATCH'):
        data = _parse_json_body(request)
        if data is None:
            return _json_error("Invalid JSON payload.")

        cleaned, err = _parse_expense_payload(user, data, existing=expense)
        if err:
            return _json_error(err)

        expense.category = cleaned['category']
        expense.type = cleaned['type']
        expense.amount = cleaned['amount']
        expense.date = cleaned['date']
        expense.save()

        alerts = [_strip_html(a) for a in check_budget_thresholds_after_expense(user, expense.date)]
        return JsonResponse({
            'expense': _serialize_expense(expense),
            'alerts': alerts,
        })

    if request.method == 'DELETE':
        expense.delete()
        return JsonResponse({'deleted': True, 'id': pk})

    return _json_error("Method not allowed.", status=405)


# --------------------------------------------------------------------------
# Categories Endpoints
# --------------------------------------------------------------------------

@csrf_exempt
@api_auth_required
def api_categories_view(request):
    user = request.api_user

    if request.method == 'GET':
        all_param = request.GET.get('all', '').strip().lower()
        is_all_time = all_param in ('true', '1', 'yes')
        month = _parse_int_param(request.GET.get('month'), min_val=1, max_val=12)
        year = _parse_int_param(request.GET.get('year'), min_val=2000, max_val=2100)

        now = timezone.localdate()
        scope_filter = Q()
        scope_label = "All Time"
        if not is_all_time and (month is not None or request.GET.get('current', '').lower() in ('true', '1')):
            target_month = month or now.month
            target_year = year or now.year
            scope_filter = Q(expenses__date__year=target_year, expenses__date__month=target_month)
            scope_label = date(target_year, target_month, 1).strftime('%B %Y')

        categories = (
            Category.objects.filter(user=user)
            .annotate(
                expense_count=Count('expenses', filter=scope_filter),
                total_spent=Sum('expenses__amount', filter=scope_filter),
                all_time_count=Count('expenses'),
                all_time_total=Sum('expenses__amount'),
            )
            .order_by('name')
        )

        results = []
        for cat in categories:
            results.append({
                'id': cat.pk,
                'name': cat.name,
                'expense_count': cat.expense_count or 0,
                'total_spent': float(cat.total_spent or Decimal('0.00')),
                'all_time_count': cat.all_time_count or 0,
                'all_time_total': float(cat.all_time_total or Decimal('0.00')),
                'can_delete': (cat.all_time_count or 0) == 0,
            })

        return JsonResponse({
            'scope_label': scope_label,
            'is_all_time': scope_label == "All Time",
            'categories': results,
        })

    if request.method == 'POST':
        data = _parse_json_body(request)
        if data is None:
            return _json_error("Invalid JSON payload.")

        raw_name = str(data.get('name') or '').strip()
        if not raw_name:
            return _json_error("Category name is required.")
        if len(raw_name) > 100:
            return _json_error("Category name cannot exceed 100 characters.")

        cat_clean = raw_name.capitalize()
        cat, created = Category.objects.get_or_create(user=user, name=cat_clean)
        all_time_count = cat.expenses.count()
        all_time_total = cat.expenses.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

        return JsonResponse({
            'created': created,
            'category': {
                'id': cat.pk,
                'name': cat.name,
                'expense_count': all_time_count,
                'total_spent': float(all_time_total),
                'all_time_count': all_time_count,
                'all_time_total': float(all_time_total),
                'can_delete': all_time_count == 0,
            },
        }, status=201 if created else 200)

    return _json_error("Method not allowed.", status=405)


@csrf_exempt
@api_auth_required
def api_category_detail_view(request, pk: int):
    if request.method != 'DELETE':
        return _json_error("Method not allowed.", status=405)

    user = request.api_user
    category = Category.objects.filter(pk=pk, user=user).first()
    if not category:
        return _json_error("Category not found.", status=404)

    expense_count = category.expenses.count()
    if expense_count > 0:
        return _json_error(
            f"Cannot delete '{category.name}' because it contains {expense_count} expense(s)."
        )

    cat_name = category.name
    category.delete()
    return JsonResponse({'deleted': True, 'id': pk, 'name': cat_name})


# --------------------------------------------------------------------------
# Budget Endpoints
# --------------------------------------------------------------------------

@csrf_exempt
@api_auth_required
def api_budget_view(request):
    user = request.api_user
    now = timezone.localdate()

    if request.method == 'GET':
        month = _parse_int_param(request.GET.get('month'), min_val=1, max_val=12) or now.month
        year = _parse_int_param(request.GET.get('year'), min_val=2000, max_val=2100) or now.year

        selected_status = _serialize_budget_status(get_budget_status(user, month=month, year=year))
        current_status = _serialize_budget_status(get_budget_status(user, month=now.month, year=now.year))

        prev_m, prev_y = get_previous_month_year(now)
        prev_raw = get_budget_status(user, month=prev_m, year=prev_y)
        prev_status = _serialize_budget_status(prev_raw)
        prev_status['can_rollover'] = prev_raw['has_budget'] and prev_raw['remaining'] > Decimal('0.00')

        all_time_raw = get_all_time_budget_status(user)
        all_time_data = {
            'total_spent': float(all_time_raw['total_spent']),
            'total_count': all_time_raw['total_count'],
            'first_date': all_time_raw['first_date'].isoformat() if all_time_raw['first_date'] else None,
            'last_date': all_time_raw['last_date'].isoformat() if all_time_raw['last_date'] else None,
            'total_budget': float(all_time_raw['total_budget']),
            'has_budget': all_time_raw['has_budget'],
            'remaining': float(all_time_raw['remaining']),
            'percent_spent': all_time_raw['percent_spent'],
            'is_over': all_time_raw['is_over'],
        }

        budgets_qs = Budget.objects.filter(user=user).order_by('-year', '-month')[:12]
        history = [
            _serialize_budget_status(get_budget_status(user, month=b.month, year=b.year))
            for b in budgets_qs
        ]

        return JsonResponse({
            'selected': selected_status,
            'current': current_status,
            'previous': prev_status,
            'all_time': all_time_data,
            'history': history,
        })

    if request.method == 'POST':
        data = _parse_json_body(request)
        if data is None:
            return _json_error("Invalid JSON payload.")

        action = str(data.get('action') or 'set').strip().lower()
        target_month = _parse_int_param(data.get('month'), min_val=1, max_val=12) or now.month
        target_year = _parse_int_param(data.get('year'), min_val=2000, max_val=2100) or now.year

        if action == 'rollover':
            prev_m, prev_y = get_previous_month_year(now)
            from_month = _parse_int_param(data.get('from_month'), min_val=1, max_val=12) or prev_m
            from_year = _parse_int_param(data.get('from_year'), min_val=2000, max_val=2100) or prev_y

            prev_status = get_budget_status(user, month=from_month, year=from_year)
            remaining_amt = prev_status['remaining']
            if not prev_status['has_budget'] or remaining_amt <= Decimal('0.00'):
                return _json_error(
                    f"No remaining budget from {calendar.month_name[from_month]} {from_year} to add."
                )

            budget, _ = Budget.objects.get_or_create(
                user=user,
                month=target_month,
                year=target_year,
                defaults={'amount': Decimal('0.00')},
            )
            budget.amount += remaining_amt
            budget.notified_80 = False
            budget.notified_100 = False
            budget.save()

            updated = _serialize_budget_status(get_budget_status(user, month=target_month, year=target_year))
            return JsonResponse({
                'budget': updated,
                'rolled_over_amount': float(remaining_amt),
                'from_month_name': f"{calendar.month_name[from_month]} {from_year}",
                'message': (
                    f"Added Rs. {remaining_amt:,.2f} from {calendar.month_name[from_month]} "
                    f"to {calendar.month_name[target_month]} {target_year}."
                ),
            })

        if action not in ('set', 'add', 'remove'):
            return _json_error("Invalid action. Use 'set', 'add', 'remove', or 'rollover'.")

        try:
            amt = Decimal(str(data.get('amount', '')).replace(',', '').strip())
        except (InvalidOperation, ValueError, TypeError):
            return _json_error("Invalid budget amount.")

        if amt < Decimal('0.00'):
            return _json_error("Amount cannot be negative.")
        if action in ('add', 'remove') and amt <= Decimal('0.00'):
            return _json_error("Adjustment amount must be greater than zero.")

        budget, _ = Budget.objects.get_or_create(
            user=user,
            month=target_month,
            year=target_year,
            defaults={'amount': Decimal('0.00')},
        )
        if action == 'set':
            budget.amount = amt
        elif action == 'add':
            budget.amount += amt
        elif action == 'remove':
            budget.amount = max(Decimal('0.00'), budget.amount - amt)

        budget.notified_80 = False
        budget.notified_100 = False
        budget.save()

        return JsonResponse({
            'budget': _serialize_budget_status(
                get_budget_status(user, month=target_month, year=target_year)
            ),
        })

    return _json_error("Method not allowed.", status=405)


# --------------------------------------------------------------------------
# PDF Export Endpoint
# --------------------------------------------------------------------------

@csrf_exempt
@api_auth_required
def api_export_pdf_view(request):
    if request.method != 'GET':
        return _json_error("Method not allowed.", status=405)

    user = request.api_user
    params = _extract_filter_params(request, default_current_default=False)
    params['sort_by'] = '-date'
    qs, filter_label = filter_and_sort_expenses(user=user, **params)

    pdf_bytes, filename = generate_expense_pdf(
        expenses_qs=qs,
        title="Expense Report",
        filter_label=filter_label,
        user=user,
    )

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response
