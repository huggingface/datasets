import glob
from pathlib import Path

from datasets.naming import filenames_for_dataset_split, filepattern_for_dataset_split


def test_filepattern_for_dataset_split_matches_sharded_filenames_with_suffix(tmp_path):
    filenames = filenames_for_dataset_split(
        tmp_path,
        "ToyDataset",
        "train",
        filetype_suffix="arrow",
        shard_lengths=[2, 3],
    )
    neighboring_split_filenames = filenames_for_dataset_split(
        tmp_path,
        "ToyDataset",
        "training",
        filetype_suffix="arrow",
        shard_lengths=[1, 1],
    )
    for filename in filenames + neighboring_split_filenames:
        Path(filename).touch()

    pattern = filepattern_for_dataset_split("ToyDataset", "train", tmp_path, "arrow")

    assert sorted(glob.glob(pattern)) == sorted(filenames)
