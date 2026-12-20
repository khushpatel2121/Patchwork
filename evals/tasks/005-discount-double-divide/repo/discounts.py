def parse_discount(code: str) -> float:
    """Turn a code like '10%' into a fraction: '10%' -> 0.10."""
    return float(code.rstrip("%")) / 100
