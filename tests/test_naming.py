# Copyright 2026 The HuggingFace Datasets Authors and the TensorFlow Datasets Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import glob

from datasets.naming import filepattern_for_dataset_split, filenames_for_dataset_split


def test_filepattern_matches_generated_shards(tmp_path):
    filenames = filenames_for_dataset_split(
        str(tmp_path), "ToyDataset", "train", "arrow", shard_lengths=[2, 3]
    )
    for filename in filenames:
        with open(filename, "w"):
            pass

    pattern = filepattern_for_dataset_split("ToyDataset", "train", str(tmp_path), "arrow")
    matched = {path.split("/")[-1].split("\\")[-1] for path in glob.glob(pattern)}
    assert matched == {path.split("/")[-1].split("\\")[-1] for path in filenames}


def test_filepattern_matches_single_file(tmp_path):
    filenames = filenames_for_dataset_split(
        str(tmp_path), "ToyDataset", "train", "arrow", shard_lengths=[5]
    )
    for filename in filenames:
        with open(filename, "w"):
            pass

    pattern = filepattern_for_dataset_split("ToyDataset", "train", str(tmp_path), "arrow")
    assert len(glob.glob(pattern)) == 1


def test_filepattern_does_not_match_neighbouring_split(tmp_path):
    for name in [
        "toy_dataset-train-00000-of-00002.arrow",
        "toy_dataset-training-00000-of-00002.arrow",
    ]:
        with open(tmp_path / name, "w"):
            pass

    pattern = filepattern_for_dataset_split("ToyDataset", "train", str(tmp_path), "arrow")
    matched = {path.split("/")[-1].split("\\")[-1] for path in glob.glob(pattern)}
    assert matched == {"toy_dataset-train-00000-of-00002.arrow"}


def test_filepattern_keeps_working_without_filetype_suffix(tmp_path):
    filename = filenames_for_dataset_split(str(tmp_path), "ToyDataset", "train")[0]
    with open(filename, "w"):
        pass

    pattern = filepattern_for_dataset_split("ToyDataset", "train", str(tmp_path))
    assert pattern.endswith("*")
    assert len(glob.glob(pattern)) == 1


def test_filepattern_supports_multi_part_extensions(tmp_path):
    filenames = filenames_for_dataset_split(
        str(tmp_path), "ToyDataset", "train", "json", shard_lengths=[2, 3]
    )
    filenames = [filename + ".gz" for filename in filenames]
    for filename in filenames:
        with open(filename, "w"):
            pass

    pattern = filepattern_for_dataset_split("ToyDataset", "train", str(tmp_path), "json")
    assert len(glob.glob(pattern)) == 2
