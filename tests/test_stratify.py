import numpy as np
import pytest

from datasets.utils.stratify import approximate_mode


def test_approximate_mode_breaks_ties_between_equal_remainders():
    # The shares are 2/3, 8/3 and 2/3, so every class has the same remainder and
    # the two extra draws go to any two of them.
    class_counts = np.array([2, 8, 2])
    results = {tuple(approximate_mode(class_counts, 4, np.random.default_rng(seed))) for seed in range(100)}
    assert results == {(1, 3, 0), (1, 2, 1), (0, 3, 1)}


@pytest.mark.parametrize("seed", range(20))
def test_approximate_mode_stays_within_one_of_each_share(seed):
    rng = np.random.default_rng(seed)
    class_counts = rng.integers(1, 50, size=rng.integers(2, 8))
    n_draws = int(rng.integers(1, class_counts.sum() + 1))

    result = approximate_mode(class_counts, n_draws, np.random.default_rng(seed))

    assert result.dtype == np.int64
    assert result.sum() == n_draws
    floors = n_draws * class_counts // class_counts.sum()
    assert np.all((result == floors) | (result == floors + 1))
    # A class only gets an extra draw if no class with a larger remainder went without.
    remainders = n_draws * class_counts % class_counts.sum()
    got_extra = result > floors
    if got_extra.any() and (~got_extra).any():
        assert remainders[got_extra].min() >= remainders[~got_extra].max()


def test_approximate_mode_exact_shares():
    result = approximate_mode(np.array([3, 6, 9]), 6, np.random.default_rng(0))
    assert result.tolist() == [1, 2, 3]
