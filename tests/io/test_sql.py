import contextlib
import os
import sqlite3

import pytest

import datasets.config
from datasets import Dataset, Features, Value
from datasets.io.sql import SqlDatasetReader, SqlDatasetWriter

from ..utils import assert_arrow_memory_doesnt_increase, assert_arrow_memory_increases, require_sqlalchemy


STRING_FROM_PANDAS = "large_string" if datasets.config.PANDAS_VERSION.major >= 3 else "string"


def _check_sql_dataset(dataset, expected_features):
    assert isinstance(dataset, Dataset)
    assert dataset.num_rows == 4
    assert dataset.num_columns == 3
    assert dataset.column_names == ["col_1", "col_2", "col_3"]
    for feature, expected_dtype in expected_features.items():
        assert dataset.features[feature].dtype == expected_dtype


@require_sqlalchemy
@pytest.mark.parametrize("keep_in_memory", [False, True])
def test_dataset_from_sql_keep_in_memory(keep_in_memory, sqlite_path, tmp_path, set_sqlalchemy_silence_uber_warning):
    cache_dir = tmp_path / "cache"
    expected_features = {"col_1": STRING_FROM_PANDAS, "col_2": "int64", "col_3": "float64"}
    with assert_arrow_memory_increases() if keep_in_memory else assert_arrow_memory_doesnt_increase():
        dataset = SqlDatasetReader(
            "dataset", "sqlite:///" + sqlite_path, cache_dir=cache_dir, keep_in_memory=keep_in_memory
        ).read()
    _check_sql_dataset(dataset, expected_features)


@require_sqlalchemy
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
def test_dataset_from_sql_features(features, sqlite_path, tmp_path, set_sqlalchemy_silence_uber_warning):
    cache_dir = tmp_path / "cache"
    default_expected_features = {"col_1": STRING_FROM_PANDAS, "col_2": "int64", "col_3": "float64"}
    expected_features = features.copy() if features else default_expected_features
    features = (
        Features({feature: Value(dtype) for feature, dtype in features.items()}) if features is not None else None
    )
    dataset = SqlDatasetReader("dataset", "sqlite:///" + sqlite_path, features=features, cache_dir=cache_dir).read()
    _check_sql_dataset(dataset, expected_features)


def iter_sql_file(sqlite_path):
    with contextlib.closing(sqlite3.connect(sqlite_path)) as con:
        cur = con.cursor()
        cur.execute("SELECT * FROM dataset")
        for row in cur:
            yield row


@require_sqlalchemy
def test_dataset_to_sql(sqlite_path, tmp_path, set_sqlalchemy_silence_uber_warning):
    cache_dir = tmp_path / "cache"
    output_sqlite_path = os.path.join(cache_dir, "tmp.sql")
    dataset = SqlDatasetReader("dataset", "sqlite:///" + sqlite_path, cache_dir=cache_dir).read()
    SqlDatasetWriter(dataset, "dataset", "sqlite:///" + output_sqlite_path, num_proc=1).write()

    original_sql = iter_sql_file(sqlite_path)
    expected_sql = iter_sql_file(output_sqlite_path)

    for row1, row2 in zip(original_sql, expected_sql):
        assert row1 == row2


@require_sqlalchemy
def test_dataset_to_sql_multiproc(sqlite_path, tmp_path, set_sqlalchemy_silence_uber_warning):
    cache_dir = tmp_path / "cache"
    output_sqlite_path = os.path.join(cache_dir, "tmp.sql")
    dataset = SqlDatasetReader("dataset", "sqlite:///" + sqlite_path, cache_dir=cache_dir).read()
    SqlDatasetWriter(dataset, "dataset", "sqlite:///" + output_sqlite_path, num_proc=2).write()

    original_sql = iter_sql_file(sqlite_path)
    expected_sql = iter_sql_file(output_sqlite_path)

    for row1, row2 in zip(original_sql, expected_sql):
        assert row1 == row2


@require_sqlalchemy
def test_dataset_to_sql_invalidproc(sqlite_path, tmp_path, set_sqlalchemy_silence_uber_warning):
    cache_dir = tmp_path / "cache"
    output_sqlite_path = os.path.join(cache_dir, "tmp.sql")
    dataset = SqlDatasetReader("dataset", "sqlite:///" + sqlite_path, cache_dir=cache_dir).read()
    with pytest.raises(ValueError):
        SqlDatasetWriter(dataset, "dataset", "sqlite:///" + output_sqlite_path, num_proc=0).write()


@require_sqlalchemy
@pytest.mark.parametrize("num_proc", [None, 2])
def test_dataset_to_sql_empty_replace_clears_existing_rows(num_proc, set_sqlalchemy_silence_uber_warning):
    # An empty selection used to skip the offset loop, so if_exists="replace" never
    # reached pandas and the previous rows stayed. DataFrame.to_sql replaces the table.
    dataset = Dataset.from_dict({"event_id": [7]})
    empty = dataset.select([])
    with contextlib.closing(sqlite3.connect(":memory:")) as db, db:
        dataset.to_sql("events", db)
        assert db.execute("SELECT * FROM events").fetchall() == [(7,)]
        assert empty.to_sql("events", db, if_exists="replace", num_proc=num_proc) == 0
        assert db.execute("SELECT * FROM events").fetchall() == []
        assert [row[1] for row in db.execute("PRAGMA table_info(events)")] == ["event_id"]

    # A different existing schema distinguishes replace from deleting rows in place.
    with contextlib.closing(sqlite3.connect(":memory:")) as db, db:
        db.execute("CREATE TABLE events (old_id INTEGER)")
        db.execute("INSERT INTO events VALUES (7)")
        assert empty.to_sql("events", db, if_exists="replace", num_proc=num_proc) == 0
        assert db.execute("SELECT * FROM events").fetchall() == []
        assert [row[1] for row in db.execute("PRAGMA table_info(events)")] == ["event_id"]


@require_sqlalchemy
def test_dataset_to_sql_empty_replace_creates_missing_table(set_sqlalchemy_silence_uber_warning):
    # Same writer path with no indices mapping: replace still creates the empty table.
    empty = Dataset.from_dict({"event_id": []}, features=Features({"event_id": Value("int64")}))
    with contextlib.closing(sqlite3.connect(":memory:")) as db, db:
        assert empty.to_sql("events", db, if_exists="replace") == 0
        assert db.execute("SELECT * FROM events").fetchall() == []
        assert [row[1] for row in db.execute("PRAGMA table_info(events)")] == ["event_id"]


@require_sqlalchemy
@pytest.mark.parametrize("to_sql_kwargs", [{}, {"if_exists": "fail"}, {"if_exists": "append"}])
def test_dataset_to_sql_empty_without_replace_keeps_existing_rows(to_sql_kwargs, set_sqlalchemy_silence_uber_warning):
    # Only replace writes an empty frame. fail and append stay no-ops: pandas would raise
    # for "fail" when the table exists, and would create a missing table otherwise.
    dataset = Dataset.from_dict({"event_id": [7]})
    empty = dataset.select([])
    with contextlib.closing(sqlite3.connect(":memory:")) as db, db:
        dataset.to_sql("events", db)
        assert empty.to_sql("events", db, **to_sql_kwargs) == 0
        assert db.execute("SELECT * FROM events").fetchall() == [(7,)]

    with contextlib.closing(sqlite3.connect(":memory:")) as db, db:
        assert empty.to_sql("events", db, **to_sql_kwargs) == 0
        assert db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone() is None


@require_sqlalchemy
@pytest.mark.parametrize("dtype, big", [("int64", 9007199254740993), ("uint64", 9007199254740993)])
def test_dataset_to_sql_preserves_nullable_int(dtype, big, tmp_path, set_sqlalchemy_silence_uber_warning):
    # A nullable integer column must land in an INTEGER SQL column with its exact value.
    # batch.to_pandas() defaults to integer_object_nulls=False, casting an integer column
    # that contains a null to float64, so the value is stored as REAL and precision beyond
    # 2**53 is lost.
    dataset = Dataset.from_dict({"a": [big, None, 5]}, features=Features({"a": Value(dtype)}))
    output_sqlite_path = os.path.join(tmp_path, "tmp.sql")
    SqlDatasetWriter(dataset, "dataset", "sqlite:///" + output_sqlite_path, num_proc=1).write()
    with contextlib.closing(sqlite3.connect(output_sqlite_path)) as con:
        rows = con.execute("SELECT a, typeof(a) FROM dataset").fetchall()
    assert rows == [(big, "integer"), (None, "null"), (5, "integer")]
