import numpy as np

from datasets.utils.stratify import approximate_mode


def test_approximate_mode_breaks_exact_remainder_ties():
    # These three quotas are 2/3, 8/3, and 2/3. Floating-point rounding makes
    # the middle remainder appear smaller and excludes it from the tie-break.
    counts = np.array([2, 8, 2])

    allocation = approximate_mode(counts, 4, np.random.default_rng(0))

    np.testing.assert_array_equal(allocation, [0, 3, 1])
