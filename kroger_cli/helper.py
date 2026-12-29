import json
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CENT = Decimal('0.01')

stores = {
    1: {
        'label': 'Kroger',
        'domain': 'kroger.com'
    },
    2: {
        'label': 'Ralphs',
        'domain': 'ralphs.com'
    },
    3: {
        'label': 'Baker’s',
        'domain': 'bakersplus.com'
    },
    4: {
        'label': 'City Market',
        'domain': 'citymarket.com'
    },
    5: {
        'label': 'Dillons',
        'domain': 'dillons.com'
    },
    6: {
        'label': 'Food 4 Less',
        'domain': 'food4less.com'
    },
    7: {
        'label': 'Fred Meyer',
        'domain': 'fredmeyer.com'
    },
    8: {
        'label': 'Fry’s',
        'domain': 'frysfood.com'
    },
    9: {
        'label': 'Smith’s Food and Drug',
        'domain': 'smithsfoodanddrug.com'
    },
    10: {
        'label': 'King Soopers',
        'domain': 'kingsoopers.com'
    },
    11: {
        'label': 'Mariano’s Fresh Market',
        'domain': 'marianos.com'
    },
    12: {
        'label': 'QFC (Quality Food Centers)',
        'domain': 'qfc.com'
    },
    13: {
        'label': 'Metro Market',
        'domain': 'metromarket.net'
    },
    14: {
        'label': 'Pick ’n Save',
        'domain': 'picknsave.com'
    }
}

survey_mandatory_fields = ['first_name', 'last_name', 'email_address', 'loyalty_card_number', 'mobile_phone',
                           'address_line1', 'city', 'state', 'zip', 'age']
survey_field_labels = {'first_name': 'First Name', 'last_name': 'Last Name', 'email_address': 'Email Address',
                       'loyalty_card_number': 'Loyalty Card Number', 'mobile_phone': 'Mobile Phone',
                       'address_line1': 'Address Line 1', 'city': 'City', 'state': 'State (2 letters abbreviation)',
                       'zip': 'Zip Code', 'age': 'Age'}

survey_states_mapping = {'AL': 1, 'AK': 2, 'AZ': 3, 'AR': 4, 'CA': 5, 'CO': 6, 'CT': 7, 'DE': 8, 'DC': 9, 'FL': 10,
                         'GA': 11, 'HI': 12, 'ID': 13, 'IL': 14, 'IN': 15, 'IA': 16, 'KS': 17, 'KY': 18, 'LA': 19,
                         'ME': 20, 'MD': 21, 'MA': 22, 'MI': 23, 'MN': 24, 'MS': 25, 'MO': 26, 'MT': 27, 'NE': 28,
                         'NV': 29, 'NH': 30, 'NJ': 31, 'NM': 32, 'NY': 33, 'NC': 34, 'ND': 35, 'OH': 36, 'OK': 37,
                         'OR': 38, 'PA': 39, 'PR': 40, 'RI': 41, 'SC': 42, 'SD': 43, 'TN': 44, 'TX': 45, 'UT': 46,
                         'VT': 47, 'VA': 48, 'WA': 49, 'WV': 50, 'WI': 51, 'WY': 52}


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


def map_account_info(config, account_info):
    for field, path in _PROFILE_FIELDS.items():
        value = account_info
        for part in path:
            value = value.get(part) if isinstance(value, dict) else None
        if value:
            config['profile'][field] = str(value)
    return config


def get_survey_injection_js(config):
    profile = config['profile']

    def js_str(field):
        # json.dumps yields a safely quoted JS string literal (no injection via quotes).
        return json.dumps(profile.get(field, '') or '')

    loyalty_card_number = js_str('loyalty_card_number')
    first_name = js_str('first_name')
    last_name = js_str('last_name')
    address_line1 = js_str('address_line1')
    address_line2 = js_str('address_line2')
    city = js_str('city')
    zip = js_str('zip')
    mobile_phone = js_str('mobile_phone')
    email_address = js_str('email_address')
    state_value = json.dumps(str(survey_states_mapping.get(str(profile.get('state', '')).upper(), '')))
    age = int(profile.get('age', 0) or 0)

    js = f"""
        () => {{
            items = document.getElementsByClassName('simpleInput');
            if (items.length == 2) {{
                items[1].checked = true;
            }}
            if (items.length != 0) {{
                for (let i=0; i < items.length; i++) {{
                    item = items[i]
                    item.style.display = "";
                    if (item.value == 4 || item.value == 9) {{
                        item.checked = true;
                    }}
                }}
            }}
            if (items.length == 11) {{
                items[2].checked = true;
            }}
            age = document.getElementById('R002004');
            if (age) {{
                age.value = {age};
            }}
            gender = document.getElementById('R002003');
            if (gender) {{
                gender.value = 9;
            }}
            adults1 = document.getElementById('R002017');
            if (adults1) {{
                adults1.value = 9;
            }}
            adults2 = document.getElementById('R002018');
            if (adults2) {{
                adults2.value = 9;
            }}
            education = document.getElementById('R002005');
            if (education) {{
                education.value = 99;
            }}
            income = document.getElementById('R002006');
            if (income) {{
                income.value = 99;
            }}
            employee = document.getElementById('R003002.2');
            if (employee) {{
                employee.checked = true;
            }}
            sweepstake = document.getElementById('R003003.1');
            if (sweepstake) {{
                sweepstake.checked = true;
            }}
            card = document.getElementById('R003005.1');
            if (card) {{
                card.checked = true;
            }}
            card_number = document.getElementById('R003006');
            if (card_number) {{
                card_number.value = {loyalty_card_number};
            }}

            first_name = document.getElementById('S003014');
            if (first_name) {{
                first_name.value = {first_name};
            }}
            last_name = document.getElementById('S003015');
            if (last_name) {{
                last_name.value = {last_name};
            }}
            address_line1 = document.getElementById('S003016');
            if (address_line1) {{
                address_line1.value = {address_line1};
            }}
            address_line2 = document.getElementById('S003017');
            if (address_line2) {{
                address_line2.value = {address_line2};
            }}
            city = document.getElementById('S003018');
            if (city) {{
                city.value = {city};
            }}
            zip = document.getElementById('S003020');
            if (zip) {{
                zip.value = {zip};
            }}
            mobile_phone = document.getElementById('S003021');
            if (mobile_phone) {{
                mobile_phone.value = {mobile_phone};
            }}
            email_address = document.getElementById('S003022');
            if (email_address) {{
                email_address.value = {email_address};
            }}
            email_address2 = document.getElementById('S003023');
            if (email_address2) {{
                email_address2.value = {email_address};
            }}
            state = document.getElementById('S003019');
            if (state) {{
                state.value = {state_value};
            }}

            return '';
        }}
    """

    return js
