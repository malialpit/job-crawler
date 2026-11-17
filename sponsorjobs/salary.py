"""Salary extraction from free text and comparison with the regional floor."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .config import Settings
from .sources.base import Salary

_CURRENCY = {
    "€": "EUR", "eur": "EUR", "euro": "EUR", "euros": "EUR",
    "$": "USD", "usd": "USD", "us$": "USD",
    "£": "GBP", "gbp": "GBP",
    "aed": "AED", "dhs": "AED", "dh": "AED", "dirham": "AED", "dirhams": "AED",
    "chf": "CHF",
}
_CUR = r"(?:€|\$|£|EUR|eur|euros?|Euros?|USD|usd|US\$|GBP|gbp|AED|aed|Dhs?|dirhams?|CHF)"
# 70.000 | 70,000 | 70 000 | 4.357,50 | 70k | 70K | 4357
_NUM = r"\d{1,3}(?:[.,\s]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?\s?[kK]\b|\d{3,6}(?:[.,]\d{1,2})?"
_SEP = r"\s*(?:-|–|—|to|and|bis|tot|en|till|until|up to)\s*"
_AMOUNT = re.compile(
    rf"(?P<c1>{_CUR})?\s?(?P<n1>{_NUM})\s?(?P<c2>{_CUR})?"
    rf"(?:{_SEP}(?P<c3>{_CUR})?\s?(?P<n2>{_NUM})\s?(?P<c4>{_CUR})?)?",
)
_PERIODS = (
    ("hour", re.compile(r"\b(per hour|an hour|/\s?h(?:ou)?r\b|hourly|per uur|pro stunde)", re.I)),
    ("month", re.compile(
        r"\b(per month|a month|/\s?mo(?:nth)?\b|monthly|p\.?\s?m\.?\b|per maand|maandelijks"
        r"|pro monat|monatlich|bruto per maand)", re.I)),
    ("year", re.compile(
        r"\b(per year|a year|/\s?y(?:ea)?r\b|yearly|annual(?:ly)?|per annum|p\.?\s?a\.?\b"
        r"|per jaar|jaarlijks|pro jahr|jährlich|jahresgehalt|jaarsalaris)", re.I)),
)
_CONTEXT = re.compile(
    r"salary|salaris|gehalt|compensation|remuneration|pay range|pay scale|base pay|gross"
    r"|bruto|brutto|package|ote\b|earn|wage|vergütung|beloning|range", re.I)
# Money that is not pay: company figures near the amount, perks right before it.
_NOT_SALARY = re.compile(
    r"billion|million|\bbn\b|\bmn\b|funding|revenue|valuation|turnover|raised|series [a-f]"
    r"|per day|a day|daily|day rate", re.I)
_PERK_BEFORE = re.compile(
    r"(allowance|budget|bonus|voucher|stipend|reimbursement|subsidy|discount|grant)"
    r"(\s+(of|up to|worth|is))?[\s:]*$", re.I)
# "70 - 90k": the first number borrows the k.
_K_RANGE = re.compile(
    rf"(?<![\d.,])(\d{{2,3}})(\s*(?:-|–|—|to)\s*(?:{_CUR})?\s?\d{{2,3}}\s?[kK]\b)")
MONTHS = 12


@dataclass(frozen=True)
class FloorCheck:
    ok: bool
    detail: str
    stated: bool


def _number(raw: str) -> float | None:
    text = raw.strip()
    multiplier = 1.0
    if text[-1] in "kK":
        multiplier = 1000.0
        text = text[:-1].strip()
    text = text.replace(" ", "")
    if "," in text and "." in text:
        # The last separator is the decimal mark.
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text or "." in text:
        sep = "," if "," in text else "."
        head, _, tail = text.rpartition(sep)
        if len(tail) == 3 and multiplier == 1.0:
            text = text.replace(sep, "")              # thousands separator
        else:
            text = head.replace(sep, "") + "." + tail  # decimal mark
    try:
        return float(text) * multiplier
    except ValueError:
        return None


def _period(window: str) -> str | None:
    best: tuple[int, str] | None = None
    for name, pattern in _PERIODS:
        match = pattern.search(window)
        if match and (best is None or match.start() < best[0]):
            best = (match.start(), name)
    return best[1] if best else None


def _guess_period(amount: float) -> str:
    if amount < 500:
        return "hour"
    if amount < 20000:
        return "month"
    return "year"


def extract_salary(text: str | None) -> Salary | None:
    """The first believable pay figure in a job description, or None.

    A figure counts only when it carries a currency and sits next to a pay word or a
    period ("per month"), so funding rounds and perk budgets are not mistaken for pay.
    """
    if not text:
        return None
    text = _K_RANGE.sub(r"\1k\2", text)
    for match in _AMOUNT.finditer(text):
        currency_raw = (match.group("c1") or match.group("c2") or match.group("c3")
                        or match.group("c4"))
        if not currency_raw:
            continue
        low = _number(match.group("n1"))
        high = _number(match.group("n2")) if match.group("n2") else None
        if low is None:
            continue
        if high is not None and high < low:
            high = None
        before = text[max(0, match.start() - 90): match.start()]
        after = text[match.end(): match.end() + 60]
        if _NOT_SALARY.search(before[-40:]) or _NOT_SALARY.search(after[:25]):
            continue
        if _PERK_BEFORE.search(before[-40:]):
            continue
        period = _period(after) or _period(before[-40:])
        if not period and not _CONTEXT.search(before + after[:25]):
            continue
        top = high or low
        period = period or _guess_period(top)
        if period == "hour" and not 5 <= top <= 500:
            continue
        if period == "month" and not 800 <= top <= 60000:
            continue
        if period == "year" and top < 10000:
            continue
        currency = _CURRENCY.get(currency_raw.lower(), currency_raw.upper())
        raw = re.sub(r"\s+", " ", (before[-30:] + match.group(0) + after[:30]).strip())
        return Salary(minimum=low, maximum=high, currency=currency, period=period, raw=raw)
    return None


def monthly(salary: Salary, amount: float, region: str, settings: Settings) -> float | None:
    """Gross per month. Dutch annual figures include holiday allowance; divide it out."""
    if salary.period == "month":
        return amount
    if salary.period == "year":
        divisor = settings.nl_annual_to_monthly_divisor if region == "NL" else MONTHS
        return amount / divisor
    return None


def yearly(salary: Salary, amount: float) -> float | None:
    if salary.period == "year":
        return amount
    if salary.period == "month":
        return amount * MONTHS
    return None


def _money(amount: float, currency: str | None) -> str:
    return f"{currency or ''} {amount:,.0f}".strip()


def check_floor(salary: Salary | None, region: str, settings: Settings) -> FloorCheck:
    """Scoring check 4: salary present and at or above the regional floor."""
    floor = settings.salary_floor.get(region)
    stated = bool(salary and salary.known)
    if floor is None:
        note = f"; posting states {salary.raw}" if stated and salary.raw else ""
        return FloorCheck(True, f"no salary floor set for {region}{note}", stated)
    floor_text = f"{_money(floor.amount, floor.currency)} per {floor.period}"
    if not stated:
        if region == "NL":
            return FloorCheck(False, f"salary not stated; the NL floor is {floor_text} "
                              "and cannot be verified", False)
        return FloorCheck(True, f"salary not stated; only an NL posting loses the point "
                          f"for that (floor {floor_text} unverified)", False)

    assert salary is not None
    if salary.currency and salary.currency != floor.currency:
        return FloorCheck(False, f"salary stated in {salary.currency} ({salary.raw}); "
                          f"cannot be compared with the {floor.currency} floor", True)
    top = salary.maximum if salary.maximum is not None else salary.minimum
    bottom = salary.minimum if salary.minimum is not None else salary.maximum
    assert top is not None and bottom is not None
    convert = (lambda a: monthly(salary, a, region, settings)) if floor.period == "month" \
        else (lambda a: yearly(salary, a))
    top_c, bottom_c = convert(top), convert(bottom)
    if top_c is None or bottom_c is None:
        return FloorCheck(False, f"salary stated per {salary.period} ({salary.raw}); cannot "
                          f"be converted to a {floor.period}ly figure", True)
    cur = floor.currency
    if bottom_c == top_c:
        shown = f"{_money(top_c, cur)} per {floor.period}"
    else:
        shown = f"{_money(bottom_c, cur)} to {_money(top_c, cur)} per {floor.period}"
    converted = "" if salary.period == floor.period else f" (from a per-{salary.period} figure)"
    if bottom_c >= floor.amount:
        return FloorCheck(True, f"{shown}{converted} clears the floor of {floor_text}", True)
    if top_c >= floor.amount:
        return FloorCheck(True, f"{shown}{converted}: top of the range clears the floor of "
                          f"{floor_text}, the bottom does not", True)
    return FloorCheck(False, f"{shown}{converted} is below the floor of {floor_text}", True)
