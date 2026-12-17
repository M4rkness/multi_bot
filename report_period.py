"""Включительные диапазоны календарных месяцев для отчётов."""
import calendar
from datetime import date


def parse_month(value):
    try:
        month, year = map(int, value.strip().split("."))
        if not 1900 <= year <= 9999:
            raise ValueError
        return date(year, month, 1)
    except (ValueError, TypeError):
        raise ValueError("Введите месяц в формате ММ.ГГГГ, например 01.2026") from None


def month_range(first, last):
    start, end = parse_month(first), parse_month(last)
    count = (end.year - start.year) * 12 + end.month - start.month + 1
    if not 1 <= count <= 12:
        raise ValueError("Период должен составлять от 1 до 12 месяцев; конец не раньше начала.")
    return start.isoformat(), end.replace(day=calendar.monthrange(end.year, end.month)[1]).isoformat()
