"""Verify exact cycle-bootstrap multiset weights against ordered draws."""
import collections
import itertools
import math


def test_multiset_probability():
    cycles = 4
    outcomes = collections.Counter(tuple(sorted(draw)) for draw in itertools.product(range(cycles), repeat=cycles))
    for draw, count in outcomes.items():
        frequencies = collections.Counter(draw).values()
        multiplicity = math.factorial(cycles) // math.prod(math.factorial(n) for n in frequencies)
        assert count == multiplicity
    assert sum(outcomes.values()) == cycles ** cycles
    assert outcomes[(0, 0, 0, 0)] / cycles ** cycles == 1 / 256
    assert outcomes[(0, 1, 2, 3)] / cycles ** cycles == 24 / 256
    print("PASS: 35 weighted multisets reproduce 256 ordered bootstrap draws")


if __name__ == "__main__":
    test_multiset_probability()
