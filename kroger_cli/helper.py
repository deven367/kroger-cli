import datetime
import html
import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from urllib.parse import urlencode

CENT = Decimal('0.01')

STORES = (
    ('Kroger', 'kroger.com'), ('Ralphs', 'ralphs.com'), ('Baker’s', 'bakersplus.com'),
    ('City Market', 'citymarket.com'), ('Dillons', 'dillons.com'), ('Food 4 Less', 'food4less.com'),
    ('Fred Meyer', 'fredmeyer.com'), ('Fry’s', 'frysfood.com'), ('Smith’s Food and Drug', 'smithsfoodanddrug.com'),
    ('King Soopers', 'kingsoopers.com'), ('Mariano’s Fresh Market', 'marianos.com'),
    ('QFC (Quality Food Centers)', 'qfc.com'), ('Metro Market', 'metromarket.net'), ('Pick ’n Save', 'picknsave.com'),
)
stores = {i: {'label': label, 'domain': domain} for i, (label, domain) in enumerate(STORES, 1)}


def first_value(item, keys):
    """First value under ``keys`` that is not ``None``/empty (shared payload-field lookup)."""
    for key in keys:
        value = item.get(key)
        if value not in (None, '', [], {}):
            return value
    return None


def _to_decimal(value):
    """Decimal for numeric-looking values; ``None`` for missing/garbage."""
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def _money(value):
    return float(value.quantize(CENT, rounding=ROUND_HALF_UP))


def process_purchases_summary(purchases):
    """Aggregate receipts per year; ``None`` when there is nothing usable.

    Receipts are sorted by ``transactionTime`` (entries without a usable one are
    skipped), sums use :class:`~decimal.Decimal`, and the returned totals are
    floats rounded to cents.
    """
    dated = []
    for purchase in purchases or []:
        if not isinstance(purchase, dict):
            continue
        when = purchase.get('transactionTime')
        if isinstance(when, str) and len(when) >= 4 and when[:4].isdigit():
            dated.append(purchase)
    if not dated:
        return None
    dated.sort(key=lambda p: p['transactionTime'])

    def bucket():
        return {'total': Decimal('0'), 'total_savings': Decimal('0'), 'store_visits': 0}

    years = {}
    total = bucket()
    for purchase in dated:
        year = years.setdefault(int(purchase['transactionTime'][:4]), bucket())
        amount = _to_decimal(purchase.get('total'))
        if amount is not None:
            for agg in (year, total):
                agg['total'] += amount
                agg['store_visits'] += 1
        savings = _to_decimal(purchase.get('totalSavings'))
        if savings is not None:
            for agg in (year, total):
                agg['total_savings'] += savings

    def finish(agg):
        return {'total': _money(agg['total']), 'total_savings': _money(agg['total_savings']),
                'store_visits': agg['store_visits']}

    return {
        'years': {key: finish(years[key]) for key in sorted(years)},
        'total': finish(total),
        'first_purchase': dated[0],
        'last_purchase': dated[-1],
    }


_PROFILE_FIELDS = {
    'first_name': ('firstName',),
    'last_name': ('lastName',),
    'email_address': ('emailAddress',),
    'loyalty_card_number': ('loyaltyCardNumber',),
    'mobile_phone': ('mobilePhoneNumber',),
    'address_line1': ('address', 'addressLine1'),
    'address_line2': ('address', 'addressLine2'),
    'city': ('address', 'city'),
    'state': ('address', 'stateCode'),
    'zip': ('address', 'zip'),
}


def map_account_info(config, account_info, section="profile"):
    """Replace the profile fields with ``account_info``'s: fields it lacks are removed, never kept stale."""
    if not config.has_section(section):
        config.add_section(section)
    for field, path in _PROFILE_FIELDS.items():
        value = account_info
        for part in path:
            value = value.get(part) if isinstance(value, dict) else None
        if value:
            config[section][field] = str(value)
        else:
            config.remove_option(section, field)
    return config


SURVEY_BASE_URL = 'https://www.krogerstoresfeedback.com/Index.aspx'
_ENTRY_ID_RE = re.compile(r'Entry\s*ID\s*:?\s*([A-Za-z0-9]+(?:\s*-\s*[A-Za-z0-9]+)+)', re.I)
_DATE_RE = re.compile(r'\bDate\s*:?\s*(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})(?!\d)', re.I)
_TIME_RE = re.compile(r'\bTime\s*:?\s*(\d{1,2}):(\d{2})(?::\d{2})?\s*([AaPp])\.?\s*[Mm]\b\.?', re.I)
# "Delivery Date: ...", "Pickup Time: ..." and similar timestamps are not the purchase time.
_OTHER_LABEL_RE = re.compile(r'\b(?:deliver\w*|pick\s*-?\s*up|order\w*|ship\w*|due|expir\w*|print\w*|estimated|'
                             r'scheduled|arriv\w*|return\w*)\s*$', re.I)
RECEIPT_WINDOW = 400  # characters around the Entry ID that belong to the same receipt block


def _receipt_field(name, matches, entry, key):
    """The single value of one receipt field; prefer matches near the Entry ID, reject ambiguity."""
    if not matches:
        return None
    near = [m for m in matches if entry is not None and abs(m.start() - entry.start()) <= RECEIPT_WINDOW]
    for pool in (matches, near):
        values = {key(m) for m in pool}
        if len(values) == 1:
            return pool[0]
    raise ValueError(f'ambiguous receipt {name}: ' + ', '.join(sorted({m.group(0) for m in matches})))


def parse_receipt_feedback_info(content):
    """Parse the survey Entry ID, date and time printed on one receipt page.

    Accepts HTML or text. Times may use 1- or 2-digit hours (``9:05am``,
    ``09:05 AM``, ``12:30pm``) and dates 2- or 4-digit years. Labelled
    timestamps such as ``Delivery Date``/``Pickup Time`` (and a time printed
    right after such a date) are ignored; if several different dates, times or
    Entry IDs remain, the one block nearest the Entry ID must be unambiguous.
    Returns ``{entry_id, receipt_date (YYYY-MM-DD), receipt_time (HH:MM AM), survey_url}``
    where ``survey_url`` is the pre-filled krogerstoresfeedback.com link.
    Raises :class:`ValueError` when something is missing, malformed or ambiguous.
    """
    text = html.unescape(re.sub(r'<[^>]+>', ' ', content or ''))
    text = ' '.join(text.split())
    entries = list(_ENTRY_ID_RE.finditer(text))
    if len({re.sub(r'\s', '', m.group(1)).upper() for m in entries}) > 1:
        raise ValueError('ambiguous receipt Entry ID: more than one receipt on the page')
    entry = entries[0] if entries else None

    def labelled(m):
        return bool(_OTHER_LABEL_RE.search(text[max(0, m.start() - 30):m.start()]))

    all_dates = list(_DATE_RE.finditer(text))
    skip_after = [m.end() for m in all_dates if labelled(m)]
    dates = [m for m in all_dates if not labelled(m)]
    times = [m for m in _TIME_RE.finditer(text)
             if not labelled(m) and not any(0 <= m.start() - end <= 40 for end in skip_after)]
    date = _receipt_field('date', dates, entry, lambda m: (int(m[1]), int(m[2]), int(m[3]) % 100))
    time = _receipt_field('time', times, entry, lambda m: (int(m[1]), int(m[2]), m[3].upper()))
    missing = [name for name, m in (('Entry ID', entry), ('Date', date), ('Time', time)) if not m]
    if missing:
        raise ValueError('receipt is missing ' + ', '.join(missing))

    parts = [p.strip() for p in entry.group(1).split('-')]
    if len(parts) != 6:
        raise ValueError(f'unexpected Entry ID format: {entry.group(1)}')
    month, day, year = int(date.group(1)), int(date.group(2)), date.group(3)
    try:
        visit = datetime.date(int(year) + (2000 if len(year) == 2 else 0), month, day)
    except ValueError as exc:
        raise ValueError(f'invalid receipt date: {date.group(0)}') from exc
    hour, minute, meridian = int(time.group(1)), int(time.group(2)), time.group(3).upper() + 'M'
    if not (1 <= hour <= 12 and 0 <= minute <= 59):
        raise ValueError(f'invalid receipt time: {time.group(0)}')

    params = {f'CN{i}': part for i, part in enumerate(parts, 1)}
    params.update({
        'Index_VisitDateDatePicker': visit.strftime('%m/%d/%Y'),
        'InputHour': f'{hour:02d}',
        'InputMeridian': meridian,
        'InputMinute': f'{minute:02d}',
    })
    return {
        'entry_id': '-'.join(parts),
        'receipt_date': visit.isoformat(),
        'receipt_time': f'{hour:02d}:{minute:02d} {meridian}',
        'survey_url': f'{SURVEY_BASE_URL}?{urlencode(params)}',
    }
