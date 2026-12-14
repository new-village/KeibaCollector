"""Only JRA IDs can be sent to entry, result and odds."""

import re

JRA = re.compile(r"[0-9]{16}")
SYNTHETIC = re.compile(r"[0-9]{8}X[A-Z2-7]{7}")
READ_PATTERN = rf"^(?:{JRA.pattern}|{SYNTHETIC.pattern})$"


def is_synthetic(rid: str) -> bool:
    return SYNTHETIC.fullmatch(rid) is not None
