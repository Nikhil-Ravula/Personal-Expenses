import calendar
from datetime import date
from decimal import Decimal
from django.db.models import Sum, Count
from django.utils import timezone

from tracker.models import Expense, Category
from tracker.services.budget_service import get_budget_status
from tracker.services.filter_parser import parse_filter_args, apply_expense_filters


VALID_EXPENSE_SORTS = (
    'date', '-date', 'amount', '-amount', 'type', '-type',
    'category__name', '-category__name'
)


def get_previous_month_year(ref_date=None):
    """Returns (prev_month, prev_year) immediately before ref_date's month."""
    now = ref_date or timezone.localdate()
    if now.month == 1:
        return 12, now.year - 1
    return now.month - 1, now.year


def get_dashboard_analytics(user, target_date=None):
    """
    Computes current-month dashboard KPIs, category distribution,
    6-month spending trend, and recent expenses for a user.
    """
    today = target_date or timezone.localdate()
    month = today.month
    year = today.year

    status = get_budget_status(user, month=month, year=year)

    category_qs = list(
        Expense.objects.filter(user=user, date__year=year, date__month=month)
        .values('category__name')
        .annotate(total=Sum('amount'), count=Count('id'))
        .order_by('-total')
    )
    top_category = category_qs[0]['category__name'] if category_qs else "None"

    trend = []
    for i in range(5, -1, -1):
        m = month - i
        y = year
        while m <= 0:
            m += 12
            y -= 1
        month_sum = (
            Expense.objects.filter(user=user, date__year=y, date__month=m)
            .aggregate(total=Sum('amount'))['total'] or Decimal('0.00')
        )
        trend.append({
            'label': date(y, m, 1).strftime("%b '%y"),
            'month': m,
            'year': y,
            'total': float(month_sum),
        })

    recent_expenses = list(
        Expense.objects.filter(user=user)
        .select_related('category')
        .order_by('-date', '-created_at')[:6]
    )

    transaction_count = Expense.objects.filter(
        user=user, date__year=year, date__month=month
    ).count()

    _, days_in_month = calendar.monthrange(year, month)
    days_left = max(days_in_month - today.day + 1, 1)
    daily_avg_spent = round(status['total_spent'] / max(today.day, 1), 2)
    daily_safe_spend = (
        round(status['remaining'] / days_left, 2)
        if status['has_budget'] and status['remaining'] > 0
        else Decimal('0.00')
    )

    return {
        'status': status,
        'category_rows': category_qs,
        'top_category': top_category,
        'trend': trend,
        'recent_expenses': recent_expenses,
        'transaction_count': transaction_count,
        'current_month_name': today.strftime("%B %Y"),
        'month': month,
        'year': year,
        'days_in_month': days_in_month,
        'day_of_month': today.day,
        'days_left': days_left,
        'daily_avg_spent': daily_avg_spent,
        'daily_safe_spend': daily_safe_spend,
    }


def filter_and_sort_expenses(
    user,
    query: str = '',
    category_id=None,
    sort_by: str = '-date',
    month=None,
    year=None,
    all_time: bool = False,
    default_to_current_month: bool = False,
):
    """
    Filters and sorts user's expenses using natural-language queries or explicit
    month/year/category parameters. Returns (queryset, filter_label).
    """
    qs = Expense.objects.filter(user=user).select_related('category')
    filter_label = "All Expenses"
    clean_query = (query or '').strip()

    if clean_query:
        filter_dict = parse_filter_args(
            clean_query, user=user, default_to_current_month=default_to_current_month
        )
        if (
            not all_time
            and month is not None
            and not filter_dict.get('date')
            and not filter_dict.get('month')
            and not filter_dict.get('is_all_time')
        ):
            now = timezone.localdate()
            target_month = int(month)
            target_year = int(year) if year is not None else now.year
            filter_dict['month'] = target_month
            filter_dict['year'] = target_year
            month_label = f"{calendar.month_name[target_month]} {target_year}"
            cat_name = filter_dict.get('category_name')
            filter_label = f"{month_label} • Category: {cat_name}" if cat_name else month_label
        else:
            filter_label = filter_dict.get('label', clean_query)
        qs = apply_expense_filters(qs, filter_dict)
    elif all_time:
        filter_label = "All time"
    elif month is not None:
        now = timezone.localdate()
        target_year = int(year) if year is not None else now.year
        target_month = int(month)
        qs = qs.filter(date__year=target_year, date__month=target_month)
        filter_label = f"{calendar.month_name[target_month]} {target_year}"
    elif year is not None:
        target_year = int(year)
        qs = qs.filter(date__year=target_year)
        filter_label = f"Year {target_year}"
    elif default_to_current_month:
        filter_dict = parse_filter_args('', user=user, default_to_current_month=True)
        qs = apply_expense_filters(qs, filter_dict)
        filter_label = filter_dict.get('label', filter_label)

    if category_id:
        qs = qs.filter(category_id=category_id)
        cat = Category.objects.filter(id=category_id, user=user).first()
        if cat:
            filter_label += f" • {cat.name}"

    if sort_by in VALID_EXPENSE_SORTS:
        qs = qs.order_by(sort_by, '-created_at')
    else:
        qs = qs.order_by('-date', '-created_at')

    return qs, filter_label
