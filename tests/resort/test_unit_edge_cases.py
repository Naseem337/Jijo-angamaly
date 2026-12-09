"""Edge cases for the unit rule: units come from the adults (packages.allocate), and the unit line wording
(packages.unit_line). Every case is checked against an independent rule, not against allocate's own output."""

import math

import pytest

from app.resort import packages
from app.resort.packages import PackageError

# (min adults per unit, max adults per unit): Tent 1-3, A-Frame 2-3, plus wider and single-value rules
PAIRS = [(1, 3), (2, 3), (1, 2), (2, 2), (1, 4), (3, 4), (2, 5), (1, 1)]
FREE = [0, 2, 100]  # no unit free, just enough, plenty free


def _expected_units(adults: int, hi: int) -> int:
    return math.ceil(adults / hi)


@pytest.mark.parametrize("adults", range(1, 41))
@pytest.mark.parametrize("lo,hi", PAIRS)
@pytest.mark.parametrize("free", FREE)
def test_allocate_matches_the_unit_rule(adults, lo, hi, free):
    k = _expected_units(adults, hi)
    fits_rule = k * lo <= adults  # every unit can reach its minimum
    if not fits_rule or k > free:
        with pytest.raises(PackageError):
            packages.allocate(adults, free, lo, hi)
        return
    split = packages.allocate(adults, free, lo, hi)
    assert len(split) == k, "units = ceil(adults / max)"
    assert sum(split) == adults, "every adult is placed, none extra"
    assert all(lo <= n <= hi for n in split), "each unit within its min and max"
    assert max(split) - min(split) <= 1, "spread as evenly as possible"
    assert split == sorted(split, reverse=True), "the larger units come first"


@pytest.mark.parametrize("name", ["Tent", "tent stay", "A-Frame", "A Frame", "Cottage"])
@pytest.mark.parametrize("units", range(0, 8))
def test_unit_line_wording(name, units):
    line = packages.unit_line(name, units)
    if name.lower().startswith("tent"):
        expected = f"{units} Tent" if units == 1 else f"{units} Tents"
    else:
        expected = f"{units} {name}"  # the owner's name is never pluralised
    assert line == expected
