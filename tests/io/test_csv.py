import bz2
import csv
import gzip
import io
import lzma
import os

import fsspec
import pytest

from datasets import Dataset, DatasetDict, Features, NamedSplit, Value
from datasets.io.csv import CsvDatasetReader, CsvDatasetWriter

from ..utils import assert_arrow_memory_doesnt_increase, assert_arrow_memory_increases


@pytest.mark.parametrize("num_proc", [None, 2])
@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("infer", [False, True])
@pytest.mark.parametrize(
    "compression, extension, decompress",
    [("gzip", "gz", gzip.decompress), ("bz2", "bz2", bz2.decompress), ("xz", "xz", lzma.decompress)],
)
def test_dataset_to_csv_compression(num_proc, empty, infer, compression, extension, decompress, tmp_path):
    dataset = Dataset.from_dict({"text": ["alpha", "beta", "gamma"]})
    if empty:
        dataset = dataset.select([])
    output_csv = tmp_path / f"out.csv.{extension}"
    kwargs = {} if infer else {"compression": compression}
    written = dataset.to_csv(output_csv, batch_size=1, num_proc=num_proc, lineterminator="\n", **kwargs)
    expected = b"text\n" if empty else b"text\nalpha\nbeta\ngamma\n"
    assert decompress(output_csv.read_bytes()) == expected
    assert written == len(expected)


def test_dataset_to_csv_compression_none(tmp_path):
    output_csv = tmp_path / "out.csv.gz"
    Dataset.from_dict({"text": ["alpha"]}).to_csv(output_csv, compression=None, lineterminator="\n")
    assert output_csv.read_bytes() == b"text\nalpha\n"


def test_dataset_to_csv_compression_fsspec(mockfs):
    output_csv = "mock://out.csv.gz"
    Dataset.from_dict({"text": ["alpha"]}).to_csv(
        output_csv, storage_options=mockfs.storage_options, lineterminator="\n"
    )
    with fsspec.open(output_csv, "rb", **mockfs.storage_options) as buffer:
        assert gzip.decompress(buffer.read()) == b"text\nalpha\n"


def test_dataset_to_csv_compression_buffer():
    with io.BytesIO() as buffer:
        with pytest.raises(NotImplementedError, match="not supported when writing to a buffer"):
            Dataset.from_dict({"text": ["alpha"]}).to_csv(buffer, compression="gzip")
        assert not buffer.closed
        assert buffer.getvalue() == b""


def test_dataset_to_csv_compression_unsupported(tmp_path):
    output_csv = tmp_path / "out.csv.zip"
    with pytest.raises(NotImplementedError, match="does not support zip compression"):
        Dataset.from_dict({"text": ["alpha"]}).to_csv(output_csv, compression="zip")
    assert not output_csv.exists()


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
