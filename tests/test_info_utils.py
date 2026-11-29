import pytest

import datasets.config
from datasets.exceptions import NonMatchingSplitsSizesError
from datasets.splits import SplitInfo
from datasets.utils.info_utils import is_small_dataset, verify_splits


@pytest.mark.parametrize("dataset_size", [None, 400 * 2**20, 600 * 2**20])
@pytest.mark.parametrize("input_in_memory_max_size", ["default", 0, 100 * 2**20, 900 * 2**20])
def test_is_small_dataset(dataset_size, input_in_memory_max_size, monkeypatch):
    if input_in_memory_max_size != "default":
        monkeypatch.setattr(datasets.config, "IN_MEMORY_MAX_SIZE", input_in_memory_max_size)
    in_memory_max_size = datasets.config.IN_MEMORY_MAX_SIZE
    if input_in_memory_max_size == "default":
        assert in_memory_max_size == 0
    else:
        assert in_memory_max_size == input_in_memory_max_size
    if dataset_size and in_memory_max_size:
        expected = dataset_size < in_memory_max_size
    else:
        expected = False
    result = is_small_dataset(dataset_size)
    assert result == expected


def test_verify_splits_checks_num_bytes_when_known():
    expected_splits = {"train": SplitInfo("train", num_bytes=100, num_examples=1)}
    recorded_splits = {"train": SplitInfo("train", num_bytes=50, num_examples=1)}

    with pytest.raises(NonMatchingSplitsSizesError):
        verify_splits(expected_splits, recorded_splits)


def test_verify_splits_skips_unknown_num_bytes():
    expected_splits = {"train": SplitInfo("train", num_examples=1)}
    recorded_splits = {"train": SplitInfo("train", num_bytes=50, num_examples=1)}

    verify_splits(expected_splits, recorded_splits)
