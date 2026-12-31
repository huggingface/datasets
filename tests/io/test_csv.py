import csv
import io
import os
from datetime import timedelta

import fsspec
import pyarrow as pa
import pytest

from datasets import Dataset, DatasetDict, Features, NamedSplit, Value
from datasets.exceptions import DatasetGenerationError
from datasets.io.csv import CsvDatasetReader, CsvDatasetWriter

from ..utils import assert_arrow_memory_doesnt_increase, assert_arrow_memory_increases


@pytest.mark.parametrize("num_proc", [None, 2])
@pytest.mark.parametrize("header", [True, False, ["prompt", "reward"]])
def test_dataset_to_csv_empty(num_proc, header):
    dataset = Dataset.from_dict(
        {"text": [], "label": []}, features=Features({"text": Value("string"), "label": Value("int64")})
    )
    with io.BytesIO() as buffer:
        written = dataset.to_csv(buffer, num_proc=num_proc, header=header)
        content = buffer.getvalue()
    assert written == len(content)
    expected_header = ["text", "label"] if header is True else header
    assert list(csv.reader(io.StringIO(content.decode("utf-8")))) == ([expected_header] if header else [])


def _check_csv_dataset(dataset, expected_features):
    assert isinstance(dataset, Dataset)
    assert dataset.num_rows == 4
    assert dataset.num_columns == 3
    assert dataset.column_names == ["col_1", "col_2", "col_3"]
    for feature, expected_dtype in expected_features.items():
        assert dataset.features[feature].dtype == expected_dtype


@pytest.mark.parametrize("keep_in_memory", [False, True])
def test_dataset_from_csv_keep_in_memory(keep_in_memory, csv_path, tmp_path):
    cache_dir = tmp_path / "cache"
    expected_features = {"col_1": "int64", "col_2": "int64", "col_3": "float64"}
    with assert_arrow_memory_increases() if keep_in_memory else assert_arrow_memory_doesnt_increase():
        dataset = CsvDatasetReader(csv_path, cache_dir=cache_dir, keep_in_memory=keep_in_memory).read()
    _check_csv_dataset(dataset, expected_features)


@pytest.mark.parametrize(
    "features",
    [
        None,
        {"col_1": "string", "col_2": "int64", "col_3": "float64"},
        {"col_1": "string", "col_2": "string", "col_3": "string"},
        {"col_1": "int32", "col_2": "int32", "col_3": "int32"},
        {"col_1": "float32", "col_2": "float32", "col_3": "float32"},
    ],
)
def test_dataset_from_csv_features(features, csv_path, tmp_path):
    cache_dir = tmp_path / "cache"
    # CSV file loses col_1 string dtype information: default now is "int64" instead of "string"
    default_expected_features = {"col_1": "int64", "col_2": "int64", "col_3": "float64"}
    expected_features = features.copy() if features else default_expected_features
    features = (
        Features({feature: Value(dtype) for feature, dtype in features.items()}) if features is not None else None
    )
    dataset = CsvDatasetReader(csv_path, features=features, cache_dir=cache_dir).read()
    _check_csv_dataset(dataset, expected_features)


def test_dataset_from_csv_duration_roundtrip(tmp_path):
    dataset = Dataset.from_dict(
        {
            "step": ["load", "wait", "finish"],
            "elapsed": [timedelta(microseconds=2345678), None, timedelta(milliseconds=-14)],
        }
    )
    path = tmp_path / "timings.csv"
    dataset.to_csv(path)

    result = Dataset.from_csv(str(path), features=dataset.features)

    assert result.features == dataset.features
    assert result.to_dict() == dataset.to_dict()


@pytest.mark.parametrize("unit, per_second", [("s", 1), ("ms", 1000), ("us", 10**6), ("ns", 10**9)])
@pytest.mark.parametrize("chunksize", [1, 10_000])
def test_dataset_from_csv_duration_ticks(tmp_path, unit, per_second, chunksize):
    path = tmp_path / "ticks.csv"
    path.write_text(
        'elapsed\n" \t+1000000000 "\n" -1000000000\t"\nNA\n0 days 00:00:01\n'
        '9223372036854775807\n""\n-9223372036854775808\n"  NaT\t"\n-1 days +23:59:59\n',
        encoding="utf-8",
    )
    features = Features({"elapsed": Value(f"duration[{unit}]")})
    result = Dataset.from_csv(str(path), features=features, chunksize=chunksize)
    assert result.data.column("elapsed").type == pa.duration(unit)
    assert result.data.column("elapsed").cast(pa.int64()).to_pylist() == [
        10**9,
        -(10**9),
        None,
        per_second,
        2**63 - 1,
        None,
        -(2**63),
        None,
        -per_second,
    ]


@pytest.mark.parametrize("unit", ["s", "ms", "us"])
def test_dataset_from_csv_long_duration_roundtrip(tmp_path, unit):
    features = Features({"elapsed": Value(f"duration[{unit}]")})
    original = Dataset.from_dict(
        {"elapsed": [timedelta(days=120000), None, timedelta(days=-120000, seconds=1)]}, features=features
    )
    path = tmp_path / "timings.csv"
    original.to_csv(path)
    result = Dataset.from_csv(str(path), features=features)
    assert result.data.column("elapsed").equals(original.data.column("elapsed"))


@pytest.mark.parametrize(
    "unit, text",
    [
        ("ns", "106751 days 23:47:16.854775808"),  # int64 max + 1, not NaT
        ("ns", "106751 days 23:47:16.854775809"),  # must not wrap to a negative value
        ("ns", "-106752 days +00:12:43.145224191"),  # int64 min - 1
        ("s", "9223372036854775808"),
        ("ms", "120000 days 00:00:00.000001"),  # not an exact millisecond
        ("us", "not a duration"),
        ("s", "P1DT2H"),  # not a writer spelling
        ("s", "1 day 2 hours"),
    ],
)
def test_dataset_from_csv_invalid_duration(tmp_path, unit, text):
    path = tmp_path / "invalid.csv"
    path.write_text(f"elapsed\n{text}\n", encoding="utf-8")
    with pytest.raises(DatasetGenerationError) as exc_info:
        Dataset.from_csv(str(path), features=Features({"elapsed": Value(f"duration[{unit}]")}))
    assert isinstance(exc_info.value.__cause__, (ValueError, OverflowError))


@pytest.mark.parametrize("split", [None, NamedSplit("train"), "train", "test"])
def test_dataset_from_csv_split(split, csv_path, tmp_path):
    cache_dir = tmp_path / "cache"
    expected_features = {"col_1": "int64", "col_2": "int64", "col_3": "float64"}
    dataset = CsvDatasetReader(csv_path, cache_dir=cache_dir, split=split).read()
    _check_csv_dataset(dataset, expected_features)
    assert dataset.split == split if split else "train"


@pytest.mark.parametrize("path_type", [str, list])
def test_dataset_from_csv_path_type(path_type, csv_path, tmp_path):
    if issubclass(path_type, str):
        path = csv_path
    elif issubclass(path_type, list):
        path = [csv_path]
    cache_dir = tmp_path / "cache"
    expected_features = {"col_1": "int64", "col_2": "int64", "col_3": "float64"}
    dataset = CsvDatasetReader(path, cache_dir=cache_dir).read()
    _check_csv_dataset(dataset, expected_features)


def _check_csv_datasetdict(dataset_dict, expected_features, splits=("train",)):
    assert isinstance(dataset_dict, DatasetDict)
    for split in splits:
        dataset = dataset_dict[split]
        assert dataset.num_rows == 4
        assert dataset.num_columns == 3
        assert dataset.column_names == ["col_1", "col_2", "col_3"]
        for feature, expected_dtype in expected_features.items():
            assert dataset.features[feature].dtype == expected_dtype


@pytest.mark.parametrize("keep_in_memory", [False, True])
def test_csv_datasetdict_reader_keep_in_memory(keep_in_memory, csv_path, tmp_path):
    cache_dir = tmp_path / "cache"
    expected_features = {"col_1": "int64", "col_2": "int64", "col_3": "float64"}
    with assert_arrow_memory_increases() if keep_in_memory else assert_arrow_memory_doesnt_increase():
        dataset = CsvDatasetReader({"train": csv_path}, cache_dir=cache_dir, keep_in_memory=keep_in_memory).read()
    _check_csv_datasetdict(dataset, expected_features)


@pytest.mark.parametrize(
    "features",
    [
        None,
        {"col_1": "string", "col_2": "int64", "col_3": "float64"},
        {"col_1": "string", "col_2": "string", "col_3": "string"},
        {"col_1": "int32", "col_2": "int32", "col_3": "int32"},
        {"col_1": "float32", "col_2": "float32", "col_3": "float32"},
    ],
)
def test_csv_datasetdict_reader_features(features, csv_path, tmp_path):
    cache_dir = tmp_path / "cache"
    # CSV file loses col_1 string dtype information: default now is "int64" instead of "string"
    default_expected_features = {"col_1": "int64", "col_2": "int64", "col_3": "float64"}
    expected_features = features.copy() if features else default_expected_features
    features = (
        Features({feature: Value(dtype) for feature, dtype in features.items()}) if features is not None else None
    )
    dataset = CsvDatasetReader({"train": csv_path}, features=features, cache_dir=cache_dir).read()
    _check_csv_datasetdict(dataset, expected_features)


@pytest.mark.parametrize("split", [None, NamedSplit("train"), "train", "test"])
def test_csv_datasetdict_reader_split(split, csv_path, tmp_path):
    if split:
        path = {split: csv_path}
    else:
        path = {"train": csv_path, "test": csv_path}
    cache_dir = tmp_path / "cache"
    expected_features = {"col_1": "int64", "col_2": "int64", "col_3": "float64"}
    dataset = CsvDatasetReader(path, cache_dir=cache_dir).read()
    _check_csv_datasetdict(dataset, expected_features, splits=list(path.keys()))
    assert all(dataset[split].split == split for split in path.keys())


def iter_csv_file(csv_path):
    with open(csv_path, encoding="utf-8") as csvfile:
        yield from csv.reader(csvfile)


def test_dataset_to_csv(csv_path, tmp_path):
    cache_dir = tmp_path / "cache"
    output_csv = os.path.join(cache_dir, "tmp.csv")
    dataset = CsvDatasetReader({"train": csv_path}, cache_dir=cache_dir).read()
    CsvDatasetWriter(dataset["train"], output_csv, num_proc=1).write()

    original_csv = iter_csv_file(csv_path)
    expected_csv = iter_csv_file(output_csv)

    for row1, row2 in zip(original_csv, expected_csv):
        assert row1 == row2


def test_dataset_to_csv_multiproc(csv_path, tmp_path):
    cache_dir = tmp_path / "cache"
    output_csv = os.path.join(cache_dir, "tmp.csv")
    dataset = CsvDatasetReader({"train": csv_path}, cache_dir=cache_dir).read()
    CsvDatasetWriter(dataset["train"], output_csv, num_proc=2).write()

    original_csv = iter_csv_file(csv_path)
    expected_csv = iter_csv_file(output_csv)

    for row1, row2 in zip(original_csv, expected_csv):
        assert row1 == row2


def test_dataset_to_csv_invalidproc(csv_path, tmp_path):
    cache_dir = tmp_path / "cache"
    output_csv = os.path.join(cache_dir, "tmp.csv")
    dataset = CsvDatasetReader({"train": csv_path}, cache_dir=cache_dir).read()
    with pytest.raises(ValueError):
        CsvDatasetWriter(dataset["train"], output_csv, num_proc=0)


def test_dataset_to_csv_fsspec(dataset, mockfs):
    dataset_path = "mock://my_dataset.csv"
    writer = CsvDatasetWriter(dataset, dataset_path, storage_options=mockfs.storage_options)
    assert writer.write() > 0
    assert mockfs.isfile(dataset_path)

    with fsspec.open(dataset_path, "rb", **mockfs.storage_options) as f:
        assert f.read()


@pytest.mark.parametrize(
    "dtype, big",
    [("int64", 9007199254740993), ("uint64", 9007199254740993), ("int32", 2147483647)],
)
def test_dataset_to_csv_preserves_nullable_int(dtype, big, tmp_path):
    # A nullable integer column must be written as integers, not float64-coerced values.
    # batch.to_pandas() defaults to integer_object_nulls=False, casting an integer column
    # that contains a null to float64 and losing precision beyond 2**53.
    dataset = Dataset.from_dict({"a": [big, None, 5]}, features=Features({"a": Value(dtype)}))
    output_csv = os.path.join(tmp_path, "out.csv")
    CsvDatasetWriter(dataset, output_csv, num_proc=1).write()
    with open(output_csv, newline="") as f:
        rows = list(csv.DictReader(f))
    assert [row["a"] for row in rows] == [str(big), "", "5"]
