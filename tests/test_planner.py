import pytest

from kroger_cli.diet import DietConfig
from kroger_cli.errors import ConfigError
from kroger_cli.planner import load_shopping_list, plan_shopping_list


def test_list_file(tmp_path):
    path = tmp_path / "groceries.txt"
    with pytest.raises(ConfigError, match="Could not read"):
        load_shopping_list(path)
    path.write_text("# produce\n apples # gala\n\n  oat milk  \n")
    assert load_shopping_list(path) == ["apples", "oat milk"]


def test_dedup_before_lookup_and_routes():
    calls = []

    def lookup(item):
        calls.append(item)
        return {"on_sale": item == "Milk", "regular_cents": 299}

    plan = plan_shopping_list(["Milk", "milk ", "", "tomato soup", "bacon", "oat  milk"],
                              diet_config=DietConfig(), price_lookup=lookup, dashpass_min_cents=1500)
    assert calls == ["Milk", "oat milk"]
    data = plan.to_dict()
    assert data["counts"] == {"total": 4, "in_store": 1, "doordash_credit_candidate": 1, "blocked_diet": 2}
    assert data["routes"] == {"in_store": ["Milk"], "doordash_credit_candidate": ["oat milk"],
                              "blocked_diet": ["tomato soup", "bacon"]}
    assert "--include-review" in plan.items[1].reason
    assert "$15.00" in data["guidance"][0]


@pytest.mark.parametrize("flag", [True, False])
def test_review_override_and_no_credit(flag):
    config = DietConfig(include_review=not flag, deny=("apple",))
    plan = plan_shopping_list(["soup", "apples", "milk"], diet_config=config, include_review=flag,
                              credit_available=False)
    assert [i.route for i in plan.items] == ["in_store", "blocked_diet", "in_store"]
    assert plan.items[0].verdict.status == "review" and not plan.guidance
