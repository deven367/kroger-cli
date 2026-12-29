import datetime

from kroger_cli.coupons import Coupon, CouponCatalog
from kroger_cli.diet import DietConfig
from kroger_cli.planner import coupon_is_active, plan_shopping_list

TODAY = datetime.date(2026, 12, 29)


def catalog():
    return CouponCatalog([
        Coupon("milk", "Save $1.00 on Kroger Milk", savings_cents=100, savings_label="$1.00"),
        Coupon("milk-wdd", "Weekly Digital Deal: Milk", offer_type="weekly_digital_deal", savings_cents=50,
               is_clipped=True),
        Coupon("bread", "FREE Bread", offer_type="free_item"),
        Coupon("cheesebacon", "Cheese and Bacon Dip", savings_cents=200),
        Coupon("cheese", "Save $0.75 on Cheddar Cheese", savings_cents=75),
        Coupon("old", "Save $3 on Coffee", savings_cents=300, expiration_date="2026-12-01"),
        Coupon("cb", "$1 Cash Back on Granola", offer_type="cash_back", savings_cents=100),
        Coupon("fuel", "4X Fuel Points on Gift Cards", offer_type="fuel_points"),
    ])


def plan(items, **kwargs):
    kwargs.setdefault("diet_config", DietConfig())
    kwargs.setdefault("today", TODAY)
    return plan_shopping_list(items, catalog=kwargs.pop("catalog", catalog()), **kwargs)


def route(p, item):
    return next(i for i in p.items if i.item == item)


def test_routes_diet_blocking_and_coupon_matching():
    p = plan(["milk", "bacon", "chicken soup", "cheese", "bananas", "gift cards", "coffee", "granola"])
    assert route(p, "bacon").route == "blocked_diet"
    assert route(p, "chicken soup").route == "blocked_diet"
    milk = route(p, "milk")
    assert milk.route == "in_store"
    assert [m.coupon_id for m in milk.matches] == ["milk-wdd", "milk"]  # WDD outranks the plain coupon
    assert milk.clipped_coupon_ids == ["milk-wdd"] and milk.unclipped_coupon_ids == ["milk"]
    assert milk.coupons_to_clip == []  # the better WDD is already clipped
    cheese = route(p, "cheese")
    assert [m.coupon_id for m in cheese.matches] == ["cheese"]  # diet-denied coupon never matched
    assert route(p, "gift cards").route == "in_store"  # fuel multiplier
    assert route(p, "bananas").route == "doordash_credit_candidate"
    assert route(p, "coffee").route == "doordash_credit_candidate"  # only coupon expired
    assert route(p, "granola").route == "in_store"  # Cash Back offer counts as a Kroger deal
    assert route(p, "cheese").coupons_to_clip == ["cheese"]
    assert p.unclipped_matching_coupon_ids == ["cheese", "fuel", "cb"]


def test_review_items_need_include_review():
    assert route(plan(["tomato soup"]), "tomato soup").route == "blocked_diet"
    assert "--include-review" in route(plan(["tomato soup"]), "tomato soup").reason
    assert route(plan(["tomato soup"], include_review=True), "tomato soup").route == "doordash_credit_candidate"


def test_no_credit_routes_everything_allowed_in_store():
    p = plan(["bananas", "bread", "bacon"], credit_available=False)
    assert [i.route for i in p.items] == ["in_store", "in_store", "blocked_diet"]
    assert "no DoorDash credit" in route(p, "bananas").reason
    assert not p.by_route("doordash_credit_candidate")


def test_clipped_ids_from_history_and_cashback_toggle():
    p = plan(["bread", "granola"], clipped_ids=["bread"], include_cashback=False)
    assert route(p, "bread").clipped_coupon_ids == ["bread"]
    assert route(p, "granola").route == "doordash_credit_candidate"
    assert p.unclipped_matching_coupon_ids == []


def test_to_dict_counts_guidance_and_dedup():
    p = plan(["Milk", "milk ", "", "bananas", "bacon", "bread"], dashpass_min_cents=1500)
    data = p.to_dict()
    assert [i["item"] for i in data["items"]] == ["Milk", "bananas", "bacon", "bread"]
    assert data["counts"] == {"in_store": 2, "doordash_credit_candidate": 1, "blocked_diet": 1, "total": 4,
                              "unclipped_matching_coupons": 1}
    assert data["routes"]["doordash_credit_candidate"] == ["bananas"]
    assert data["unclipped_matching_coupon_ids"] == ["bread"]
    assert data["items"][0]["best_coupon"]["coupon_id"] == "milk-wdd"
    assert data["items"][0]["coupons_to_clip"] == [] and data["items"][0]["unclipped_coupon_ids"] == ["milk"]
    assert data["items"][0]["best_coupon"]["deal"] == "Weekly Digital Deal"
    guidance = " ".join(data["guidance"])
    assert "kroger clip-coupons --ids bread" in guidance and "$15.00" in guidance and "dd-cli" in guidance


def test_user_deny_list_and_empty_catalog():
    p = plan(["oat milk", "bananas"], catalog=CouponCatalog(), diet_config=DietConfig(deny=("banana",)))
    assert route(p, "bananas").route == "blocked_diet"
    assert route(p, "oat milk").route == "doordash_credit_candidate"


def test_coupon_is_active():
    assert coupon_is_active(Coupon("a", "x", expiration_date="2026-12-29T23:59:00"), TODAY)
    assert not coupon_is_active(Coupon("a", "x", expiration_date="2026-12-28"), TODAY)
    assert coupon_is_active(Coupon("a", "x", expiration_date="Dec 1"), TODAY)
    assert coupon_is_active(Coupon("a", "x"), TODAY)


def test_clip_command_respects_free_slots_and_carries_options():
    mixed = CouponCatalog([
        Coupon("m1", "Save $1 on Milk", savings_cents=100),
        Coupon("g1", "$1 Cash Back on Granola", offer_type="cash_back", savings_cents=100),
        Coupon("s1", "Save $1 on Tomato Soup", savings_cents=100),
    ], clipped_count=10, clip_cap=150)
    prefix = ["kroger", "--domain", "ralphs.com", "clip-coupons", "--diet-file", "/tmp/my diet.toml"]
    p = plan(["milk", "granola", "tomato soup"], catalog=mixed, include_review=True, clip_command=prefix)
    assert p.clip_coupon_ids == ["m1", "g1", "s1"] and p.remaining_slots == 140
    assert p.clip_command == ("kroger --domain ralphs.com clip-coupons --diet-file '/tmp/my diet.toml' "
                              "--include-review --include-cashback --ids m1,g1,s1")
    assert p.clip_command in " ".join(p.guidance)

    plain = plan(["milk"], catalog=mixed)
    assert plain.clip_command == "kroger clip-coupons --ids m1"  # no flags it does not need

    mixed.clipped_count = 149  # one free slot: only the first coupon is actionable
    one = plan(["milk", "granola"], catalog=mixed, include_cashback=False)
    assert one.clip_coupon_ids == ["m1"] and one.unclipped_matching_coupon_ids == ["m1"]
    two = plan(["milk", "granola"], catalog=mixed)
    assert two.clip_coupon_ids == ["m1"] and "only 1 clip slot(s) free" in " ".join(two.guidance)

    mixed.clipped_count = 150  # full account: nothing actionable, no command
    full = plan(["milk"], catalog=mixed)
    assert full.remaining_slots == 0 and full.clip_coupon_ids == [] and full.clip_command is None
    assert "clip limit is full" in " ".join(full.guidance) and full.to_dict()["clip_command"] is None
