from discounts import parse_discount


def final_price(price: float, code: str | None = None) -> float:
    if code is None:
        return round(price, 2)
    discount = parse_discount(code)
    return round(price - price * discount / 100, 2)
