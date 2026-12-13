"""Customer segments: the business rule, plain Python, tested without GCS."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Segment:
    name: str
    min_spent: float


# Highest first: a customer gets the first segment whose threshold it reaches.
SEGMENTS = (Segment("gold", 4_000_000), Segment("silver", 2_000_000), Segment("bronze", 0))


def segment_of(spent: float, segments: tuple[Segment, ...] = SEGMENTS) -> str:
    return next(s.name for s in segments if spent >= s.min_spent)


def segment_case(column: str, segments: tuple[Segment, ...] = SEGMENTS) -> str:
    """The same rule as a SQL CASE, so DuckDB applies it to every row in parallel."""
    whens = " ".join(f"WHEN {column} >= {s.min_spent} THEN '{s.name}'" for s in segments)
    return f"CASE {whens} END"
