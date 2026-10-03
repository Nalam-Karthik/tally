from dataclasses import dataclass
from datetime import date
from typing import Literal


@dataclass(frozen=True, slots=True)
class MatchConfig:
    as_of: date
    # How many business days a counterpart may lag before an unmatched item is a break
    # rather than "pending" (bank posting delay, T+1/T+2 gateway settlement).
    date_window_days: int = 3
    # Fuzzy stage: amounts may differ by the larger of these (bank charges on wires).
    fuzzy_amount_tolerance_minor: int = 0
    fuzzy_amount_tolerance_bps: int = 0
    fuzzy_threshold: float = 0.60
    assignment: Literal["optimal", "greedy"] = "optimal"
    # A pair is only auto-matched if no different assignment of its group comes within this
    # margin of the best total score; otherwise those pairs go to a reviewer. 0 disables it.
    ambiguity_margin: float = 0.03
    # Contracted gateway fee (MDR) in basis points of gross, plus a per-payment tolerance for
    # GST rounding. None disables the fee check.
    mdr_bps: int | None = 236
    fee_tolerance_minor: int = 100
