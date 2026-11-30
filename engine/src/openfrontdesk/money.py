"""Amounts of money as people write them.

The booking system gives whole units of the business's currency. Customers and models write
the same amount in more than one way, and a check that compares amounts needs one number.
"""

import re

_NUMBER = r"\d{1,3}(?:[.,]\d{3})+(?!\d)|\d+"
_AMOUNT = re.compile(
    rf"\$\s?(?P<marked>{_NUMBER})(?P<thousand>\s?k\b)?"
    rf"|\bclp\s?(?P<coded>{_NUMBER})"
    rf"|\b(?P<named>{_NUMBER})\s?(?:pesos|clp)\b",
    re.IGNORECASE,
)


def amounts(text: str) -> set[int]:
    """Every amount of money in a text. "$15.000", "$15,000", "$15k" and "15000 pesos" are all
    15000: a period or a comma followed by three digits separates thousands, whichever the
    writer used. Cents, where a currency has them, are dropped."""
    found = set()
    for match in _AMOUNT.finditer(text):
        digits = match["marked"] or match["coded"] or match["named"]
        found.add(int(re.sub(r"[.,]", "", digits)) * (1000 if match["thousand"] else 1))
    return found
