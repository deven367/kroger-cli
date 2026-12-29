import pytest

from kroger_cli.coupons import (
    DEFAULT_CLIP_CAP,
    SCORE_SHOPPING_LIST,
    VALUE_BONUS_CAP,
    Coupon,
    CouponCatalog,
    coupons_from_dom,
    is_free_text,
    load_shopping_list,
    parse_coupons_payload,
    parse_ids,
    parse_savings,
    savings_snippet,
    score_coupon,
    select_coupons,
)
from kroger_cli.diet import DietConfig
from kroger_cli.errors import ConfigError

LACTO = DietConfig()


def coupon(cid, title, **kwargs):
    return Coupon(coupon_id=cid, title=title, **kwargs)


# ---------------------------------------------------------------- parsing


@pytest.mark.parametrize("text,cents", [
    ("Save $2.00", 200), ("$1.25 off 2", 125), ("50¢ OFF", 50), ("Save 75 cents", 75), ("$3", 300),
    ("FREE", None), ("4X Fuel Points", None), ("", None),
])
def test_parse_savings(text, cents):
    assert parse_savings(text) == cents


@pytest.mark.parametrize("text,label", [
    ("Save $2.00 on eggs", "$2.00"), ("50¢ OFF milk", "50¢ OFF"), ("Earn 4X Fuel Points", "4X Fuel Points"),
    ("FREE oat milk", "FREE"), ("Gluten free bread", ""),
])
def test_savings_snippet(text, label):
    assert savings_snippet(text) == label


def test_free_text_ignores_dietary_claims():
    assert is_free_text("FREE Simple Truth Bread")
    assert is_free_text("Buy 1 Get 1 Free")
    assert not is_free_text("Gluten-Free Bread")
    assert not is_free_text("Sugar free gum")
    assert not is_free_text("Cage free eggs")


@pytest.mark.parametrize("text", [
    "FREE Simple Truth Bread", "Free Item", "Free Friday Download", "Buy 1 Get 1 Free", "Buy 2, Get 1 FREE",
    "Buy 3 Kroger Yogurts, Get 2 Free", "Save 100% on Kroger Hummus", "FREE_ITEM",
])
def test_free_text_matches_genuine_promos(text):
    assert is_free_text(text)


@pytest.mark.parametrize("text", [
    "All Free Clear Laundry Detergent", "Tide Free & Clear", "Free & Clear Wipes", "Free Range Eggs",
    "Free-Range Chicken", "Cage Free", "Gluten Free", "Dairy Free", "Sugar Free", "Fat Free", "Hormone Free",
    "Save $1 on Gluten Free Bread", "Get a Gluten Free Pizza", "",
])
def test_free_text_ignores_product_descriptors(text):
    assert not is_free_text(text)


def test_descriptor_free_titles_are_not_free_items():
    catalog = parse_coupons_payload({"coupons": [
        {"id": "a", "title": "Save $1 on All Free Clear Detergent"},
        {"id": "b", "title": "Free Range Eggs", "description": "Save $0.50"},
        {"id": "c", "title": "Free Item: Kroger Bread"},
    ]})
    types = {c.coupon_id: c.offer_type for c in catalog.coupons}
    assert types == {"a": "digital_coupon", "b": "digital_coupon", "c": "free_item"}


KROGER_STYLE = {
    "data": {
        "clippedCount": 12,
        "clipLimit": 150,
        "coupons": [
            {"id": 1001, "brandName": "Simple Truth", "shortDescription": "Save $1.00 on Simple Truth Oat Milk",
             "requirementDescription": "Limit 1", "categories": [{"name": "Dairy"}], "expirationDate": "2027-01-31",
             "isClipped": False, "savings": 1.0},
            {"couponId": "1002", "title": "4X Fuel Points", "description": "on any gift card purchase",
             "type": "FuelPoints"},
            {"id": "1003", "displayTitle": "FREE Kroger Bread", "specialSavings": [{"name": "Free Friday Download"}]},
            {"id": "1004", "shortDescription": "Save 50¢ on Chobani Yogurt",
             "specialSavings": [{"name": "Weekly Digital Deal"}], "addedToCard": True},
            {"id": "1005", "shortDescription": "$0.75 off Cheerios", "isPersonalized": True},
            {"noIdHere": True, "title": "ignored"},
        ],
        "cashBack": [{"offerId": "cb-1", "title": "$1.00 Cash Back on Kind Bars", "value": "1.00"}],
    }
}


def test_parse_kroger_nested_payload():
    catalog = parse_coupons_payload(KROGER_STYLE)
    by_id = {c.coupon_id: c for c in catalog.coupons}
    assert set(by_id) == {"1001", "1002", "1003", "1004", "1005", "cb-1"}
    assert catalog.clipped_count == 12 and catalog.clip_cap == 150

    oat = by_id["1001"]
    assert oat.title == "Save $1.00 on Simple Truth Oat Milk" and oat.short_description == "Limit 1"
    assert oat.brand == "Simple Truth" and oat.categories == ["Dairy"] and oat.savings_cents == 100
    assert oat.offer_type == "digital_coupon" and oat.expiration_date == "2027-01-31" and oat.source == "api"
    assert by_id["1002"].offer_type == "fuel_points" and by_id["1002"].savings_label == "4X Fuel Points"
    assert by_id["1003"].offer_type == "free_item" and by_id["1003"].savings_label == "FREE"
    assert by_id["1004"].offer_type == "weekly_digital_deal" and by_id["1004"].is_clipped
    assert by_id["1004"].savings_cents == 50
    assert by_id["1005"].offer_type == "best_customer" and by_id["1005"].savings_cents == 75
    assert by_id["cb-1"].offer_type == "cash_back" and by_id["cb-1"].savings_cents == 100


def test_parse_other_shapes():
    bare = parse_coupons_payload([{"id": "a", "title": "Save $1"}, {"id": "b", "title": "Save $2"}])
    assert [c.coupon_id for c in bare.coupons] == ["a", "b"]

    keyed = parse_coupons_payload({"coupons": {"x1": {"title": "Save $1 on Milk", "clipped": "true"}}})
    assert keyed.coupons[0].coupon_id == "x1" and keyed.coupons[0].is_clipped

    single = parse_coupons_payload({"id": "s", "title": "Single coupon"})
    assert single.coupons[0].coupon_id == "s"

    cash = parse_coupons_payload({"offers": [{"id": "o1", "title": "Granola"}]}, cash_back=True)
    assert cash.coupons[0].offer_type == "cash_back"

    assert parse_coupons_payload({"unrelated": 1}).coupons == []
    assert parse_coupons_payload(None).coupons == []


def test_duplicates_merge_with_sticky_clipped_state():
    catalog = parse_coupons_payload({"coupons": [
        {"id": "d", "title": "Save $1 on Milk"},
        {"id": "d", "title": "Save $1 on Milk", "isClipped": True, "brandName": "Kroger"},
    ]})
    assert len(catalog.coupons) == 1
    assert catalog.coupons[0].is_clipped and catalog.coupons[0].brand == "Kroger"


def test_catalog_round_trip_and_merge():
    a = CouponCatalog([coupon("1", "Milk")], clipped_count=3)
    b = CouponCatalog([coupon("1", "Milk", is_clipped=True), coupon("2", "Bread", offer_type="cash_back")],
                      clip_cap=100)
    merged = a.merge(b)
    assert merged.clipped_count == 3 and merged.clip_cap == 100
    assert [c.coupon_id for c in merged.coupons] == ["1", "2"] and merged.coupons[0].is_clipped
    assert CouponCatalog.from_dict(merged.to_dict()).to_dict() == merged.to_dict()


def test_coupons_from_dom_rows():
    catalog = coupons_from_dom([
        {"id": "111", "title": "Save $1.00", "description": "on Oat Milk", "badge": "Weekly Digital Deal",
         "buttonText": "Clip"},
        {"id": "222", "title": "FREE Cookie", "buttonText": "Unclip"},
        {"id": "333", "title": "$2 back", "cashBack": True},
        {"id": "111", "title": "duplicate"},
        {"id": "", "title": "no id"},
    ])
    by_id = {c.coupon_id: c for c in catalog.coupons}
    assert set(by_id) == {"111", "222", "333"}
    assert by_id["111"].offer_type == "weekly_digital_deal" and by_id["111"].savings_cents == 100
    assert by_id["111"].source == "dom" and not by_id["111"].is_clipped
    assert by_id["222"].is_clipped and by_id["222"].offer_type == "free_item"
    assert by_id["333"].offer_type == "cash_back"


# ---------------------------------------------------------------- scoring


def test_score_priority_order():
    offers = {
        "fuel": coupon("1", "4X Fuel Points", offer_type="fuel_points"),
        "free": coupon("2", "FREE Bread", offer_type="free_item"),
        "list": coupon("3", "Save $0.50 on Bananas", savings_cents=50),
        "history": coupon("4", "Save $0.50 on Oat Milk", savings_cents=50),
        "wdd": coupon("5", "Save $0.50 on Rice", offer_type="weekly_digital_deal", savings_cents=50),
        "bc": coupon("6", "Save $0.50 on Pasta", offer_type="best_customer", savings_cents=50),
        "cb": coupon("7", "Save $0.50 on Chips", offer_type="cash_back", savings_cents=50),
        "plain": coupon("8", "Save $9.99 on Shampoo", savings_cents=999),
    }
    scores = {k: score_coupon(c, shopping_list=["banana"], history_terms=["oat milk"])[0] for k, c in offers.items()}
    order = sorted(scores, key=scores.get, reverse=True)
    assert order == ["fuel", "free", "list", "history", "wdd", "bc", "cb", "plain"]


def test_score_reasons_and_value_cap():
    score, reasons = score_coupon(coupon("1", "Save $20 on Greek Yogurt", savings_cents=2000),
                                  shopping_list=["  greek yogurts "])
    assert score == SCORE_SHOPPING_LIST + 200
    assert score_coupon(coupon("x", "Huge", savings_cents=10**6))[0] == VALUE_BONUS_CAP
    assert reasons == ["shopping list: greek yogurts", "saves $20.00"]
    assert score_coupon(coupon("2", "Nothing"))[0] == 0


def test_score_tiers_are_strict():
    free = coupon("free", "FREE Bread", offer_type="free_item")
    wdd_list = coupon("wdd", "Save $5 on Rice", offer_type="weekly_digital_deal", savings_cents=500)
    best = {"list": ["rice"], "history": ["rice"]}
    assert score_coupon(free)[0] > score_coupon(wdd_list, shopping_list=best["list"], history_terms=best["history"])[0]
    fuel = coupon("fuel", "4X Fuel Points", offer_type="fuel_points")
    free_everything = coupon("f2", "FREE Rice", offer_type="free_item", savings_cents=10**6)
    assert score_coupon(fuel)[0] > score_coupon(free_everything, shopping_list=["rice"], history_terms=["rice"])[0]
    listed = coupon("l", "Save $0.10 on Beans", savings_cents=10)
    history_wdd = coupon("h", "Save $9 on Beans", offer_type="weekly_digital_deal", savings_cents=900)
    assert score_coupon(listed, shopping_list=["beans"])[0] > score_coupon(history_wdd, history_terms=["beans"])[0]
    cash = coupon("cb", "Save $0.10 on Chips", offer_type="cash_back", savings_cents=10)
    rich = coupon("p", "Save $99 on Chips", savings_cents=9900)
    assert score_coupon(cash)[0] > score_coupon(rich)[0]


def test_wdd_on_list_does_not_beat_free_item_for_last_slot():
    catalog = CouponCatalog([
        coupon("wdd", "Save $3 on Kroger Rice", offer_type="weekly_digital_deal", savings_cents=300),
        coupon("free", "FREE Kroger Bread", offer_type="free_item"),
    ], clipped_count=149, clip_cap=150)
    plan = select_coupons(catalog, diet_config=LACTO, shopping_list=["rice"])
    assert plan.remaining_slots == 1
    assert ids(plan.selected) == ["free"] and ids(plan.skipped_cap) == ["wdd"]


# ---------------------------------------------------------------- selection


def make_catalog(**kwargs):
    return CouponCatalog([
        coupon("fuel", "4X Fuel Points on gift cards", offer_type="fuel_points"),
        coupon("milk", "Save $1 on Kroger Milk", savings_cents=100),
        coupon("bread", "Save $0.50 on Bread", savings_cents=50),
        coupon("bacon", "Save $2 on Thick Cut Bacon", savings_cents=200),
        coupon("soup", "Save $1 on Tomato Soup", savings_cents=100),
        coupon("cb", "$1 Cash Back on Granola", offer_type="cash_back", savings_cents=100),
        coupon("clipped", "Save $1 on Butter", savings_cents=100, is_clipped=True),
    ], **kwargs)


def ids(items):
    return [p.coupon.coupon_id for p in items]


def test_select_buckets_and_order():
    plan = select_coupons(make_catalog(), diet_config=LACTO)
    assert ids(plan.selected) == ["fuel", "milk", "bread"]
    assert ids(plan.skipped_diet) == ["bacon"]
    assert ids(plan.skipped_review) == ["soup"]
    assert ids(plan.skipped_cashback) == ["cb"]
    assert ids(plan.already_clipped_items) == ["clipped"]
    assert plan.already_clipped == 1 and plan.effective_cap == DEFAULT_CLIP_CAP
    assert plan.remaining_slots == DEFAULT_CLIP_CAP - 1
    assert plan.selected[0].verdict.status == "allow" and plan.selected[0].reasons[0].startswith("fuel")


def test_select_include_review_cashback_and_config_flag():
    plan = select_coupons(make_catalog(), diet_config=LACTO, include_review=True, include_cashback=True)
    assert set(ids(plan.selected)) == {"fuel", "milk", "bread", "soup", "cb"}
    plan = select_coupons(make_catalog(), diet_config=DietConfig(include_review=True))
    assert "soup" in ids(plan.selected) and plan.include_review


def test_cap_math_uses_discovered_counts():
    plan = select_coupons(make_catalog(clipped_count=148, clip_cap=150), diet_config=LACTO)
    assert plan.already_clipped == 148 and plan.remaining_slots == 2
    assert ids(plan.selected) == ["fuel", "milk"] and ids(plan.skipped_cap) == ["bread"]

    full = select_coupons(make_catalog(clipped_count=200), diet_config=LACTO)
    assert full.remaining_slots == 0 and full.selected == [] and len(full.skipped_cap) == 3


def test_user_cap_only_lowers_discovered_cap():
    assert select_coupons(make_catalog(), diet_config=LACTO, cap=2).effective_cap == 2
    assert select_coupons(make_catalog(clip_cap=100), diet_config=LACTO, cap=500).effective_cap == 100
    assert select_coupons(make_catalog(clip_cap=100), diet_config=LACTO, cap=10).effective_cap == 10
    plan = select_coupons(make_catalog(), diet_config=LACTO, cap=2)
    assert plan.remaining_slots == 1 and ids(plan.selected) == ["fuel"]
    # Without a discovered cap, --cap still can't raise the default 150.
    assert select_coupons(make_catalog(), diet_config=LACTO, cap=200).effective_cap == DEFAULT_CLIP_CAP == 150
    assert select_coupons(make_catalog(clip_cap=0), diet_config=LACTO, cap=200).effective_cap == 150


def test_limit_and_ids():
    plan = select_coupons(make_catalog(), diet_config=LACTO, limit=1)
    assert ids(plan.selected) == ["fuel"] and ids(plan.skipped_limit) == ["milk", "bread"]

    plan = select_coupons(make_catalog(), diet_config=LACTO, ids=["bread", "cb", "bacon", "nope", "bread"])
    assert ids(plan.selected) == ["cb", "bread"]  # explicitly requested Cash Back is allowed
    assert ids(plan.skipped_diet) == ["bacon"] and plan.missing_ids == ["nope"]
    assert plan.counts()["missing_ids"] == 1


def test_shopping_list_and_history_boost():
    plan = select_coupons(make_catalog(), diet_config=LACTO, shopping_list=["bread"], history_terms=["milk"])
    assert ids(plan.selected) == ["fuel", "bread", "milk"]
    assert "shopping list: bread" in plan.selected[1].reasons
    assert "bought before: milk" in plan.selected[2].reasons


def test_skipped_samples():
    plan = select_coupons(make_catalog(), diet_config=LACTO)
    samples = plan.skipped_samples()
    assert samples["skipped_diet"][0]["coupon_id"] == "bacon"
    assert samples["skipped_diet"][0]["diet"] == "deny"
    assert "skipped_cap" not in samples


def test_load_shopping_list_and_parse_ids(tmp_path):
    path = tmp_path / "list.txt"
    path.write_text("milk\n\n# comment\n greek yogurt  # inline\n")
    assert load_shopping_list(path) == ["milk", "greek yogurt"]
    with pytest.raises(ConfigError):
        load_shopping_list(tmp_path / "missing.txt")
    assert parse_ids(" a, b,,c ") == ["a", "b", "c"]
    assert parse_ids(None) is None


def test_duplicate_ids_keep_dietary_evidence():
    payload = {"coupons": [
        {"id": "1", "title": "Party Tray", "departments": ["Bakery"]},
        {"id": "1", "title": "Party Tray", "departments": [{"name": "Meat"}], "categories": ["Deli"]},
    ]}
    coupon = parse_coupons_payload(payload).coupons[0]
    assert coupon.departments == ["Bakery", "Meat"] and coupon.categories == ["Deli"]
    merged = CouponCatalog([Coupon("2", "Tray", departments=["Bakery"])]).merge(
        CouponCatalog([Coupon("2", "Tray", departments=["Seafood"])]))
    assert merged.coupons[0].departments == ["Bakery", "Seafood"]
    plan = select_coupons(CouponCatalog([coupon]), diet_config=DietConfig())
    assert [p.coupon.coupon_id for p in plan.skipped_diet] == ["1"]
