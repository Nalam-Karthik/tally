from datetime import timedelta

import pytest

from tally.domain import business_days_between
from tally.money import MoneyError, to_decimal, to_minor
from tests.factories import MON


def test_converts_to_minor_units_per_currency_exponent():
    assert to_minor("1234.50", "INR") == 123450
    assert to_minor("1200", "JPY") == 1200
    assert to_minor("1.234", "KWD") == 1234


def test_rejects_precision_finer_than_the_currency_allows_instead_of_rounding():
    with pytest.raises(MoneyError, match="precision"):
        to_minor("10.005", "INR")


@pytest.mark.parametrize("bad", ["abc", "NaN", "Infinity", ""])
def test_rejects_non_amounts(bad):
    with pytest.raises(MoneyError):
        to_minor(bad, "INR")


def test_rejects_unknown_currency_rather_than_guessing_exponent():
    with pytest.raises(MoneyError, match="unsupported"):
        to_minor("1", "XYZ")


def test_round_trips_to_decimal():
    assert str(to_decimal(123450, "INR")) == "1234.50"


def test_business_days_skip_weekends():
    friday = MON + timedelta(days=4)
    assert business_days_between(friday, friday + timedelta(days=3)) == 1  # Fri -> Mon
    assert business_days_between(MON, MON + timedelta(days=14)) == 10
    assert business_days_between(MON + timedelta(days=7), MON) == 5  # order does not matter
