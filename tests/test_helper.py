import configparser
import json
from urllib.parse import parse_qs, urlparse

import pytest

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


@pytest.mark.parametrize("time_text, hour, minute, meridian", [
    ("9:05am", "09", "05", "AM"),
    ("09:05 AM", "09", "05", "AM"),
    ("12:30pm", "12", "30", "PM"),
    ("1:07 p.m.", "01", "07", "PM"),
    ("11:59:12 PM", "11", "59", "PM"),
])
def test_parse_receipt_feedback_info_hours(time_text, hour, minute, meridian):
    info = helper.parse_receipt_feedback_info(
        f"<div>Entry ID: 1234-5678-9012-3456-7890-12 Date: 12/05/26 Time: {time_text} Store 1</div>")
    query = parse_qs(urlparse(info["survey_url"]).query)
    assert query["InputHour"] == [hour] and query["InputMinute"] == [minute] and query["InputMeridian"] == [meridian]
    assert info["receipt_time"] == f"{hour}:{minute} {meridian}"


def test_parse_receipt_feedback_info_url_and_years():
    content = ("<p>Entry ID:</p> <b>1234-5678-9012-3456-7890-12</b><br>Date: 1/5/2027<br>Time: 9:05&nbsp;AM")
    info = helper.parse_receipt_feedback_info(content)
    assert info["entry_id"] == "1234-5678-9012-3456-7890-12"
    assert info["receipt_date"] == "2027-01-05"
    url = urlparse(info["survey_url"])
    assert (url.scheme, url.netloc, url.path) == ("https", "www.krogerstoresfeedback.com", "/Index.aspx")
    assert "Index_VisitDateDatePicker=01%2F05%2F2027" in url.query  # slashes are URL-encoded
    query = parse_qs(url.query)
    assert [query[f"CN{i}"][0] for i in range(1, 7)] == ["1234", "5678", "9012", "3456", "7890", "12"]
    assert helper.parse_receipt_feedback_info(content.replace("1/5/2027", "01/05/27"))["receipt_date"] == "2027-01-05"


@pytest.mark.parametrize("content, match", [
    ("Date: 12/05/26 Time: 9:05am", "Entry ID"),
    ("Entry ID: 1-2-3-4-5-6 Time: 9:05am", "Date"),
    ("Entry ID: 1-2-3-4-5-6 Date: 12/05/26", "Time"),
    ("Entry ID: 1-2-3 Date: 12/05/26 Time: 9:05am", "Entry ID format"),
    ("Entry ID: 1-2-3-4-5-6 Date: 13/40/26 Time: 9:05am", "invalid receipt date"),
    ("Entry ID: 1-2-3-4-5-6 Date: 12/05/26 Time: 13:05pm", "invalid receipt time"),
])
def test_parse_receipt_feedback_info_errors(content, match):
    with pytest.raises(ValueError, match=match):
        helper.parse_receipt_feedback_info(content)


def test_survey_auto_submission_is_gone():
    assert not hasattr(helper, "get_survey_injection_js")
    assert not hasattr(helper, "survey_mandatory_fields")


def test_map_account_info_drops_fields_missing_from_a_second_profile():
    config = configparser.RawConfigParser()
    config.add_section("profile")
    helper.map_account_info(config, {"firstName": "Ann", "address": {"city": "Springfield"}, "mobilePhoneNumber": "1"})
    helper.map_account_info(config, {"firstName": "Bo"})  # another account: no address, no phone
    assert dict(config["profile"]) == {"first_name": "Bo"}


RECEIPT = "Entry ID: 1111-2222-3333-4444-5555-66 Date: 12/05/26 Time: 9:05am"


@pytest.mark.parametrize("content", [
    f"Delivery Date: 12/09/26 Time: 3:00pm <hr> {RECEIPT}",  # delivery timestamp printed first
    f"Pickup Time: 6:30pm Order Date: 12/04/26 {RECEIPT}",
    f"{RECEIPT} Estimated Delivery Date: 12/09/26",
])
def test_receipt_parsing_ignores_unrelated_timestamps(content):
    info = helper.parse_receipt_feedback_info(content)
    assert (info["receipt_date"], info["receipt_time"]) == ("2026-12-05", "09:05 AM")


def test_receipt_parsing_prefers_the_receipt_block_and_rejects_ambiguity():
    far = " filler" * 200  # an unlabelled timestamp far from the Entry ID belongs to another block
    near = helper.parse_receipt_feedback_info(f"Date: 11/01/26 Time: 1:00pm {far} {RECEIPT}")
    assert near["receipt_date"] == "2026-12-05" and near["receipt_time"] == "09:05 AM"
    with pytest.raises(ValueError, match="ambiguous receipt date"):
        helper.parse_receipt_feedback_info(f"Date: 11/01/26 {RECEIPT}")
    with pytest.raises(ValueError, match="ambiguous receipt Entry ID"):
        helper.parse_receipt_feedback_info(f"{RECEIPT} Entry ID: 9999-2222-3333-4444-5555-66")
    with pytest.raises(ValueError, match="missing Time"):
        helper.parse_receipt_feedback_info("Entry ID: 1111-2222-3333-4444-5555-66 Date: 12/05/26 "
                                           "Delivery Time: 3:00pm")
