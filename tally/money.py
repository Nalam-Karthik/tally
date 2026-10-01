"""Money as integer minor units. Floats never touch an amount."""

from decimal import Decimal, InvalidOperation

# ISO 4217 minor-unit exponents for currencies we accept; anything else is rejected rather
# than guessed, because guessing the exponent silently scales an amount by 10x or 100x.
CURRENCY_EXPONENT = {"INR": 2, "USD": 2, "EUR": 2, "GBP": 2, "SGD": 2, "AED": 2, "JPY": 0, "KWD": 3}


class MoneyError(ValueError):
    pass


def exponent(currency: str) -> int:
    try:
        return CURRENCY_EXPONENT[currency]
    except KeyError:
        raise MoneyError(f"unsupported currency {currency!r}") from None


def to_minor(amount: str | Decimal, currency: str) -> int:
    """'1234.50' INR -> 123450. Rejects sub-minor-unit precision instead of rounding it away."""
    try:
        value = Decimal(str(amount).strip())
    except InvalidOperation:
        raise MoneyError(f"not a decimal amount: {amount!r}") from None
    if not value.is_finite():
        raise MoneyError(f"not a finite amount: {amount!r}")
    scaled = value.scaleb(exponent(currency))
    if scaled != scaled.to_integral_value():
        raise MoneyError(f"{amount} has more precision than {currency} allows")
    return int(scaled)


def to_decimal(minor: int, currency: str) -> Decimal:
    return Decimal(minor).scaleb(-exponent(currency))
