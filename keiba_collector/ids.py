"""Only JRA IDs can be sent to entry, result and odds."""

import re

JRA = re.compile(r"[0-9]{16}")
SYNTHETIC = re.compile(r"[0-9]{8}X[A-Z2-7]{7}")
READ_PATTERN = rf"^(?:{JRA.pattern}|{SYNTHETIC.pattern})$"


def is_synthetic(rid: str) -> bool:
    return SYNTHETIC.fullmatch(rid) is not None


# Only exact IDs verified against JRA notices. A parse failure is not evidence.
CANCELLED = frozenset(
    {
        # https://www.jra.go.jp/news/202602/020708.html — Tokyo 8R–12R
        "2026020705010308",
        "2026020705010309",
        "2026020705010310",
        "2026020705010311",
        "2026020705010312",
        # https://www.jra.go.jp/news/202602/020809.html — Kokura 4R
        "2026020810010604",
    }
)
