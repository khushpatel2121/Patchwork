from discounts import parse_discount
from pricing import final_price


def test_no_code():
    assert final_price(50.0) == 50.0


def test_parse_discount():
    assert parse_discount("10%") == 0.10


def test_ten_percent():
    assert final_price(200.0, "10%") == 180.0


def test_twenty_five_percent():
    assert final_price(80.0, "25%") == 60.0
