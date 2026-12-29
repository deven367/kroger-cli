import configparser
import json

from kroger_cli import helper


def test_purchases_summary_sorted_null_and_decimal():
    purchases = [
        {"transactionTime": "2021-03-01T10:00:00", "total": 0.1, "totalSavings": 0.2},
        {"transactionTime": "2020-01-05T09:00:00", "total": 10.005, "totalSavings": None},
        {"transactionTime": "2021-01-01T08:00:00", "total": 0.2, "totalSavings": 0.1},
        {"transactionTime": "2020-06-01T09:00:00", "total": None},
        {"transactionTime": "2020-07-01T09:00:00"},
        {"transactionTime": None, "total": 99},
        {"total": 50},
        {"transactionTime": "2021-05-01T08:00:00", "total": "garbage", "totalSavings": "1.5"},
    ]
    data = helper.process_purchases_summary(purchases)
    assert data["first_purchase"]["transactionTime"].startswith("2020-01-05")
    assert data["last_purchase"]["transactionTime"].startswith("2021-05-01")
    assert list(data["years"]) == [2020, 2021]
    assert data["years"][2020] == {"total": 10.01, "total_savings": 0.0, "store_visits": 1}
    # 0.1 + 0.2 must be exactly 0.3 (float addition gives 0.30000000000000004)
    assert data["years"][2021] == {"total": 0.3, "total_savings": 1.8, "store_visits": 2}
    assert data["total"] == {"total": 10.31, "total_savings": 1.8, "store_visits": 3}
    json.dumps({str(k): v for k, v in data["years"].items()})


def test_purchases_summary_empty():
    assert helper.process_purchases_summary([]) is None
    assert helper.process_purchases_summary(None) is None
    assert helper.process_purchases_summary([{"total": 1}]) is None


def test_map_account_info_handles_missing_fields():
    config = configparser.RawConfigParser()
    config.add_section("profile")
    helper.map_account_info(config, {"firstName": "Ann", "address": None, "loyaltyCardNumber": 123})
    assert config["profile"]["first_name"] == "Ann"
    assert config["profile"]["loyalty_card_number"] == "123"
    assert "city" not in config["profile"]


def test_survey_js_escapes_quotes():
    config = configparser.RawConfigParser()
    config.add_section("profile")
    for field in helper.survey_mandatory_fields:
        config["profile"][field] = "x"
    config["profile"]["last_name"] = "O'Brien\"; alert(1); //"
    config["profile"]["state"] = "in"
    config["profile"]["age"] = "30"
    js = helper.get_survey_injection_js(config)
    assert json.dumps("O'Brien\"; alert(1); //") in js
    assert "'O'Brien" not in js
    assert 'state.value = "15"' in js
    assert "age.value = 30;" in js
