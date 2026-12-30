import asyncio
import gc
import json
import logging
import os
import pickle
import sys
import time
from copy import deepcopy
from dataclasses import dataclass
from itertools import chain, cycle, islice
from pathlib import Path
from threading import Event
from typing import ClassVar
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest
from huggingface_hub.hf_file_system import HfFileSystemResolvedRepositoryPath

from datasets import Dataset, config, load_dataset
from datasets.combine import concatenate_datasets, interleave_datasets
from datasets.dataset_dict import IterableDatasetDict
from datasets.distributed import split_dataset_by_node
from datasets.features import (
    Audio,
    ClassLabel,
    Features,
    Image,
    List,
    Value,
)
from datasets.formatting import Formatter, get_format_type_from_alias
from datasets.info import DatasetInfo
from datasets.iterable_dataset import (
    ArrowExamplesIterable,
    BufferShuffledExamplesIterable,
    CyclingMultiSourcesExamplesIterable,
    DataSourcesShufflingDisallowed,
    ExamplesIterable,
    FilteredExamplesIterable,
    FormattedExamplesIterable,
    FormattingConfig,
    HorizontallyConcatenatedMultiSourcesExamplesIterable,
    IterableColumn,
    IterableDataset,
    MappedExamplesIterable,
    RandomlyCyclingMultiSourcesExamplesIterable,
    RebatchedArrowExamplesIterable,
    RepeatExamplesIterable,
    SelectColumnsIterable,
    SkipExamplesIterable,
    StepExamplesIterable,
    TakeExamplesIterable,
    VerticallyConcatenatedMultiSourcesExamplesIterable,
    _BaseExamplesIterable,
    _batch_to_examples,
    _convert_to_arrow,
    _examples_to_batch,
)

from .utils import (
    assert_arrow_memory_doesnt_increase,
    push_parquet_shards_offline,
    require_dill_gt_0_3_2,
    require_jax,
    require_not_windows,
    require_numpy1_on_windows,
    require_polars,
    require_pyspark,
    require_tf,
    require_torch,
    require_torchdata_stateful_dataloader,
)


SAMPLE_DATASET_IDENTIFIER = "hf-internal-testing/dataset_with_data_files"

DEFAULT_N_EXAMPLES = 20
DEFAULT_BATCH_SIZE = 4
DEFAULT_FILEPATH = "file.txt"


def _normalize_batched_output(batch):
    def to_python(value):
        if isinstance(value, np.ndarray):
            return [to_python(item) for item in value.tolist()]
        if isinstance(value, list):
            return [to_python(item) for item in value]
        if isinstance(value, tuple):
            return [to_python(item) for item in value]
        return value

    if isinstance(batch, pa.Table):
        return {column: to_python(values) for column, values in batch.to_pydict().items()}
    if isinstance(batch, pd.DataFrame):
        return {column: to_python(batch[column].tolist()) for column in batch.columns}
    if config.POLARS_AVAILABLE and "polars" in sys.modules:
        import polars as pl

        if isinstance(batch, pl.DataFrame):
            return {column: to_python(values) for column, values in batch.to_dict(as_series=False).items()}
    return to_python(batch)


def generate_examples_fn(**kwargs):
    kwargs = kwargs.copy()
    n = kwargs.pop("n", DEFAULT_N_EXAMPLES)
    filepaths = kwargs.pop("filepaths", None)
    for filepath in filepaths or [DEFAULT_FILEPATH]:
        if filepaths is not None:
            kwargs["filepath"] = filepath
        for i in range(n):
            yield f"{filepath}_{i}", {"id": i, **kwargs}


def generate_tables_fn(**kwargs):
    kwargs = kwargs.copy()
    n = kwargs.pop("n", DEFAULT_N_EXAMPLES)
    batch_size = kwargs.pop("batch_size", DEFAULT_BATCH_SIZE)
    filepaths = kwargs.pop("filepaths", None)
    for filepath in filepaths or [DEFAULT_FILEPATH]:
        buffer = []
        batch_idx = 0
        if filepaths is not None:
            kwargs["filepath"] = filepath
        for i in range(n):
            buffer.append({"id": i, **kwargs})
            if len(buffer) == batch_size:
                yield f"{filepath}_{batch_idx}", pa.Table.from_pylist(buffer)
                buffer = []
                batch_idx += 1
        yield batch_idx, pa.Table.from_pylist(buffer)


@pytest.fixture
def dataset():
    ex_iterable = ExamplesIterable(generate_examples_fn, {})
    return IterableDataset(ex_iterable, info=DatasetInfo(description="dummy"), split="train")


@pytest.fixture
def dataset_with_several_columns():
    ex_iterable = ExamplesIterable(
        generate_examples_fn,
        {"filepath": ["data0.txt", "data1.txt", "data2.txt"], "metadata": {"sources": ["https://foo.bar"]}},
    )
    return IterableDataset(ex_iterable, info=DatasetInfo(description="dummy"), split="train")


@pytest.fixture
def arrow_file(tmp_path_factory, dataset: IterableDataset):
    filename = str(tmp_path_factory.mktemp("data") / "file.arrow")
    Dataset.from_generator(dataset.__iter__).map(cache_file_name=filename)
    return filename


def assert_load_state_dict_resumes_iteration(ex_iterable: _BaseExamplesIterable):
    ex_iterable._init_state_dict()
    state_dicts = [ex_iterable.state_dict()]
    examples = []
    for _, example in ex_iterable:
        state_dicts.append(ex_iterable.state_dict())
        examples.append(example)
    for i, state_dict in enumerate(state_dicts):
        ex_iterable.load_state_dict(state_dict)
        examples_after_resuming = [example for _, example in ex_iterable]
        assert examples_after_resuming == examples[i:], f"resuming from idx {i} with {state_dict=}"


def assert_load_state_dict_resumes_arrow_iteration(ex_iterable: _BaseExamplesIterable):
    assert ex_iterable.iter_arrow is not None
    ex_iterable._init_state_dict()
    state_dicts = [ex_iterable.state_dict()]
    examples = []
    indices = [0]
    for _, pa_table in ex_iterable.iter_arrow():
        state_dicts.append(ex_iterable.state_dict())
        examples.extend(pa_table.to_pylist())
        indices.append(indices[-1] + len(pa_table))
    for i, state_dict in zip(indices, state_dicts):
        ex_iterable.load_state_dict(state_dict)
        examples_after_resuming = [
            example for _, pa_table in ex_iterable.iter_arrow() for example in pa_table.to_pylist()
        ]
        assert examples_after_resuming == examples[i:], f"resuming from idx {i} with {state_dict=}"


################################
#
#   Utilities tests
#
################################


@pytest.mark.parametrize("batch_size", [1, 2, 3, 9, 10, 11, 20])
@pytest.mark.parametrize("drop_last_batch", [False, True])
def test_convert_to_arrow(batch_size, drop_last_batch):
    examples = [{"foo": i} for i in range(10)]
    full_table = pa.Table.from_pylist(examples)
    num_rows = len(full_table) if not drop_last_batch else len(full_table) // batch_size * batch_size
    num_batches = (num_rows // batch_size) + 1 if num_rows % batch_size else num_rows // batch_size
    subtables = list(
        _convert_to_arrow(
            list(enumerate(examples)),
            batch_size=batch_size,
            drop_last_batch=drop_last_batch,
        )
    )
    assert len(subtables) == num_batches
    if drop_last_batch:
        assert all(len(subtable) == batch_size for _, subtable in subtables)
    else:
        assert all(len(subtable) == batch_size for _, subtable in subtables[:-1])
        assert len(subtables[-1][1]) <= batch_size
    if num_rows > 0:
        reloaded = pa.concat_tables([subtable for _, subtable in subtables])
        assert full_table.slice(0, num_rows).to_pydict() == reloaded.to_pydict()


################################
#
#   _BaseExampleIterable tests
#
################################


def test_examples_iterable():
    ex_iterable = ExamplesIterable(generate_examples_fn, {})
    expected = list(generate_examples_fn())
    assert next(iter(ex_iterable)) == expected[0]
    assert list(ex_iterable) == expected
    assert ex_iterable.iter_arrow is None
    assert_load_state_dict_resumes_iteration(ex_iterable)


def test_examples_iterable_with_kwargs():
    ex_iterable = ExamplesIterable(generate_examples_fn, {"filepaths": ["0.txt", "1.txt"], "split": "train"})
    expected = list(generate_examples_fn(filepaths=["0.txt", "1.txt"], split="train"))
    assert list(ex_iterable) == expected
    assert all("split" in ex for _, ex in ex_iterable)
    assert sorted({ex["filepath"] for _, ex in ex_iterable}) == ["0.txt", "1.txt"]
    assert_load_state_dict_resumes_iteration(ex_iterable)


def test_examples_iterable_shuffle_data_sources():
    ex_iterable = ExamplesIterable(generate_examples_fn, {"filepaths": ["0.txt", "1.txt"]})
    ex_iterable = ex_iterable.shuffle_data_sources(np.random.default_rng(40))
    expected = list(generate_examples_fn(filepaths=["1.txt", "0.txt"]))  # shuffle the filepaths
    assert list(ex_iterable) == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)


def test_examples_iterable_shuffle_shards_and_metadata():
    def gen(filepaths, all_metadata):
        for i, (filepath, metadata) in enumerate(zip(filepaths, all_metadata)):
            yield i, {"filepath": filepath, "metadata": metadata}

    ex_iterable = ExamplesIterable(
        gen,
        {
            "filepaths": [f"{i}.txt" for i in range(100)],
            "all_metadata": [{"id": str(i)} for i in range(100)],
        },
    )
    ex_iterable = ex_iterable.shuffle_data_sources(np.random.default_rng(42))
    out = list(ex_iterable)
    filepaths_ids = [x["filepath"].split(".")[0] for _, x in out]
    metadata_ids = [x["metadata"]["id"] for _, x in out]
    assert filepaths_ids == metadata_ids, "entangled lists of shards/metadata should be shuffled the same way"
    assert_load_state_dict_resumes_iteration(ex_iterable)


def test_arrow_examples_iterable():
    ex_iterable = ArrowExamplesIterable(generate_tables_fn, {})
    expected = sum([pa_table.to_pylist() for _, pa_table in generate_tables_fn()], [])
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [example for _, example in ex_iterable] == expected
    expected = list(generate_tables_fn())
    assert list(ex_iterable.iter_arrow()) == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)


def test_arrow_examples_iterable_with_kwargs():
    ex_iterable = ArrowExamplesIterable(generate_tables_fn, {"filepaths": ["0.txt", "1.txt"], "split": "train"})
    expected = sum(
        [pa_table.to_pylist() for _, pa_table in generate_tables_fn(filepaths=["0.txt", "1.txt"], split="train")], []
    )
    assert [example for _, example in ex_iterable] == expected
    assert all("split" in ex for _, ex in ex_iterable)
    assert sorted({ex["filepath"] for _, ex in ex_iterable}) == ["0.txt", "1.txt"]
    expected = list(generate_tables_fn(filepaths=["0.txt", "1.txt"], split="train"))
    assert list(ex_iterable.iter_arrow()) == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)


def test_arrow_examples_iterable_shuffle_data_sources():
    ex_iterable = ArrowExamplesIterable(generate_tables_fn, {"filepaths": ["0.txt", "1.txt"]})
    ex_iterable = ex_iterable.shuffle_data_sources(np.random.default_rng(40))
    expected = sum(
        [pa_table.to_pylist() for _, pa_table in generate_tables_fn(filepaths=["1.txt", "0.txt"])], []
    )  # shuffle the filepaths
    assert [example for _, example in ex_iterable] == expected
    expected = list(generate_tables_fn(filepaths=["1.txt", "0.txt"]))
    assert list(ex_iterable.iter_arrow()) == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)


@pytest.mark.parametrize(
    "tables",
    [
        [pa.table({"foo": range(10)})],
        [pa.table({"foo": range(5 * i, 5 * (i + 1))}) for i in range(2)],
        [pa.table({"foo": range(5 * i, 5 * (i + 1))}) for i in range(7)],
        [pa.table({"foo": [i]}) for i in range(10)],
    ],
)
@pytest.mark.parametrize("batch_size", [1, 2, 3, 7, 9, 10, 11, 13, 20])
@pytest.mark.parametrize("drop_last_batch", [False, True])
def test_rebatched_arrow_examples_iterable(tables, batch_size, drop_last_batch):
    full_table = pa.concat_tables(tables)
    num_rows = len(full_table) if not drop_last_batch else len(full_table) // batch_size * batch_size
    num_batches = (num_rows // batch_size) + 1 if num_rows % batch_size else num_rows // batch_size

    def gen(tables):
        for i, table in enumerate(tables):
            yield str(i), table

    ex_iterable = ArrowExamplesIterable(gen, {"tables": tables})
    ex_iterable = RebatchedArrowExamplesIterable(ex_iterable, batch_size=batch_size, drop_last_batch=drop_last_batch)
    subtables = list(ex_iterable.iter_arrow())
    assert len(subtables) == num_batches
    if drop_last_batch:
        assert all(len(subtable) == batch_size for _, subtable in subtables)
    else:
        assert all(len(subtable) == batch_size for _, subtable in subtables[:-1])
        assert len(subtables[-1][1]) <= batch_size
    if num_rows > 0:
        reloaded = pa.concat_tables([subtable for _, subtable in subtables])
        assert full_table.slice(0, num_rows).to_pydict() == reloaded.to_pydict()
    assert_load_state_dict_resumes_iteration(ex_iterable)
    assert_load_state_dict_resumes_arrow_iteration(ex_iterable)


@pytest.mark.parametrize(
    "table_chunks",
    [
        [[1], [3], [4], [2]],  # A partial chunk is replayed at consecutive checkpoints.
        [[1], [3], [2], [3], [4], [2], [7]],  # A replayed partial chunk completes an exact boundary.
        [[3], [6], [3], [9], [4]],  # Exact chunk and table boundaries, then a short final batch.
        [[1, 2, 4, 1, 5, 3, 7, 2]],  # Multiple chunks within one source table.
        [[], [0], [1], [], [0, 3, 0, 4, 0], [], [2], [0]],  # Empty tables and array chunks.
        [[], [0], []],
    ],
)
@pytest.mark.parametrize("checkpoint_interval", [1, 2, 3])
@pytest.mark.parametrize("drop_last_batch", [False, True])
def test_rebatched_arrow_examples_iterable_repeated_restore(table_chunks, checkpoint_interval, drop_last_batch):
    batch_size = 3
    num_rows = sum(sum(chunk_sizes) for chunk_sizes in table_chunks)
    expected_rows = num_rows // batch_size * batch_size if drop_last_batch else num_rows
    expected = [list(range(i, min(i + batch_size, expected_rows))) for i in range(0, expected_rows, batch_size)]

    def gen():
        offset = 0
        for key, chunk_sizes in enumerate(table_chunks):
            chunks = []
            for size in chunk_sizes:
                chunks.append(pa.array(range(offset, offset + size), type=pa.int64()))
                offset += size
            yield key, pa.table({"id": pa.chunked_array(chunks, type=pa.int64())})

    def make_iterable(state=None):
        ex_iterable = RebatchedArrowExamplesIterable(
            ArrowExamplesIterable(gen, {}), batch_size=batch_size, drop_last_batch=drop_last_batch
        )
        ex_iterable._init_state_dict()
        if state is not None:
            ex_iterable.load_state_dict(state)
        return ex_iterable

    # Check the reference batching separately from checkpoint replay.
    assert [table["id"].to_pylist() for _, table in make_iterable().iter_arrow()] == expected
    ex_iterable = make_iterable()
    iterator = ex_iterable.iter_arrow()
    for batch_idx, expected_batch in enumerate(expected, 1):
        _, table = next(iterator)
        assert table["id"].to_pylist() == expected_batch
        if batch_idx % checkpoint_interval == 0 or batch_idx == len(expected):
            state = json.loads(json.dumps(ex_iterable.state_dict()))
            ex_iterable = make_iterable(state)
            iterator = ex_iterable.iter_arrow()
    with pytest.raises(StopIteration):
        next(iterator)
    # An exhausted checkpoint must also remain exhausted after a fresh restore.
    state = json.loads(json.dumps(ex_iterable.state_dict()))
    assert list(make_iterable(state).iter_arrow()) == []


@pytest.mark.parametrize(
    "table_chunks",
    [
        [[1], [2]],  # A batch crosses tables and leaves a cropped tail.
        [[], [1], [2], []],  # Empty tables surround the same boundary.
        [[1, 2]],  # The same boundary within a chunked source table.
        [[1]],  # All rows are discarded.
        [[2]],  # Exact final batch.
        [[], []],  # No rows.
    ],
)
def test_rebatched_arrow_examples_iterable_drop_last_exhausted_checkpoint(table_chunks):
    def gen():
        offset = 0
        for key, chunk_sizes in enumerate(table_chunks):
            chunks = []
            for size in chunk_sizes:
                chunks.append(pa.array(range(offset, offset + size), type=pa.int64()))
                offset += size
            yield key, pa.table({"id": pa.chunked_array(chunks, type=pa.int64())})

    def make_iterable(state=None):
        ex_iterable = RebatchedArrowExamplesIterable(
            ArrowExamplesIterable(gen, {}), batch_size=2, drop_last_batch=True
        )
        ex_iterable._init_state_dict()
        if state is not None:
            ex_iterable.load_state_dict(state)
        return ex_iterable

    num_rows = sum(sum(chunk_sizes) for chunk_sizes in table_chunks)
    expected = [list(range(i, i + 2)) for i in range(0, num_rows - 1, 2)]
    ex_iterable = make_iterable()
    # Exhaust uninterrupted iteration, including the discarded tail, before saving.
    assert [table["id"].to_pylist() for _, table in ex_iterable.iter_arrow()] == expected
    for _ in range(2):
        state = json.loads(json.dumps(ex_iterable.state_dict()))
        assert state["batch_idx"] == len(expected)
        ex_iterable = make_iterable(state)
        assert list(ex_iterable.iter_arrow()) == []


@pytest.mark.parametrize("drop_last_batch", [False, True])
def test_rebatched_arrow_examples_iterable_restore_existing_partial_checkpoint(drop_last_batch):
    def gen():
        for key, ids in enumerate([[0], [1, 2, 3], [4, 5, 6, 7], [8, 9]]):
            yield key, pa.table({"id": ids})

    # A valid checkpoint written by the previous implementation after yielding [0, 1, 2].
    state = {
        "examples_iterable": {"shard_idx": 0, "shard_example_idx": 4, "type": "ArrowExamplesIterable"},
        "previous_state": {"shard_idx": 0, "shard_example_idx": 0, "type": "ArrowExamplesIterable"},
        "batch_idx": 1,
        "num_chunks_since_previous_state": 2,
        "cropped_chunk_length": 2,
        "type": "RebatchedArrowExamplesIterable",
    }
    expected = [[3, 4, 5], [6, 7, 8]] + ([] if drop_last_batch else [[9]])
    for expected_batch in expected:
        ex_iterable = RebatchedArrowExamplesIterable(
            ArrowExamplesIterable(gen, {}), batch_size=3, drop_last_batch=drop_last_batch
        )
        ex_iterable._init_state_dict()
        ex_iterable.load_state_dict(json.loads(json.dumps(state)))
        _, table = next(ex_iterable.iter_arrow())
        assert table["id"].to_pylist() == expected_batch
        state = ex_iterable.state_dict()
        if expected_batch == [3, 4, 5]:
            assert state["num_chunks_since_previous_state"] == 3
            assert state["cropped_chunk_length"] == 2


@pytest.mark.parametrize("seed", [42, 1337, 101010, 123456])
def test_buffer_shuffled_examples_iterable(seed):
    n, buffer_size = 100, 30
    generator = np.random.default_rng(seed)
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    ex_iterable = BufferShuffledExamplesIterable(base_ex_iterable, buffer_size=buffer_size, generator=generator)

    rng = deepcopy(generator)
    # The final order of examples is the result of a block-shuffling buffer.
    all_examples = list(generate_examples_fn(n=n))
    mem_buffer = []
    current_len = 0
    expected = []
    for x in all_examples:
        mem_buffer.append(x)
        current_len += 1
        if current_len >= buffer_size:
            indices = rng.permutation(current_len)
            keep_rows = buffer_size // 2
            rows_to_yield = current_len - keep_rows
            for i in indices[:rows_to_yield]:
                expected.append(mem_buffer[i])
            mem_buffer = [mem_buffer[i] for i in indices[rows_to_yield:]]
            current_len = keep_rows
    if current_len > 0:
        indices = rng.permutation(current_len)
        for i in indices:
            expected.append(mem_buffer[i])

    assert next(iter(ex_iterable)) == expected[0]
    assert list(ex_iterable) == expected
    assert sorted(ex_iterable) == sorted(all_examples)
    assert list(ex_iterable) != all_examples


class MockArrowIterable:
    def __init__(self, tables):
        self.tables = tables
        self.has_state = False

    def iter_arrow(self):
        for i, table in enumerate(self.tables):
            yield f"key_{i}", table

    def state_dict(self):
        return {}


def test_buffer_shuffled_examples_iterable_arrow():
    generator = np.random.default_rng(42)

    # Create chunks of arrow tables
    tables = [
        pa.Table.from_pydict({"x": list(range(i * 10, (i + 1) * 10))})
        for i in range(5)  # 5 chunks of 10 rows = 50 rows total
    ]

    base_iterable = MockArrowIterable(tables)

    # buffer_size=15
    buffer_size = 15
    shuffled_iterable = BufferShuffledExamplesIterable(base_iterable, buffer_size=buffer_size, generator=generator)

    shuffled_tables = list(shuffled_iterable.iter_arrow())
    assert len(shuffled_tables) > 0

    # Reassemble and verify all elements are present
    all_x = []
    for key, table in shuffled_tables:
        all_x.extend(table.column("x").to_pylist())

    assert len(all_x) == 50
    assert sorted(all_x) == list(range(50))
    # verify it's shuffled
    assert all_x != list(range(50))


def _buffer_shuffled_ex_iterable(n, buffer_size, num_std, arrow=False, batch_size=5, seed=42):
    if arrow:
        base_ex_iterable = ArrowExamplesIterable(generate_tables_fn, {"n": n, "batch_size": batch_size})
    else:
        base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    return BufferShuffledExamplesIterable(
        base_ex_iterable, buffer_size=buffer_size, generator=np.random.default_rng(seed), num_std=num_std
    )


def _ids_of(ex_iterable: _BaseExamplesIterable) -> list:
    """The ids of the examples of `ex_iterable`, read either as arrow tables or as python dicts."""
    if ex_iterable.iter_arrow:
        return [_id for _, pa_table in ex_iterable.iter_arrow() for _id in pa_table["id"].to_pylist()]
    return [example["id"] for _, example in ex_iterable]


def _iterate_until_checkpoint(ex_iterable: _BaseExamplesIterable, num_examples: int):
    """Yield examples of `ex_iterable` and stop after `num_examples` examples, as a training loop does before saving.

    Returns:
        `tuple[list, Optional[dict]]`: the ids of the examples that have been yielded, and the state dict to resume
        from (or None if the iterable ran out of examples before reaching the checkpoint).
    """
    if ex_iterable._state_dict is None:
        ex_iterable._init_state_dict()
    ids = []
    iterator = ex_iterable.iter_arrow() if ex_iterable.iter_arrow else ex_iterable
    for _, examples in iterator:
        ids.extend(examples["id"].to_pylist() if isinstance(examples, pa.Table) else [examples["id"]])
        if len(ids) >= num_examples:
            return ids, json.loads(json.dumps(ex_iterable.state_dict()))
    return ids, None


@pytest.mark.parametrize("arrow", [False, True])
def test_buffer_shuffled_examples_iterable_state_dict(arrow):
    n, buffer_size, num_std = 100, 10, 3
    ex_iterable = _buffer_shuffled_ex_iterable(n, buffer_size, num_std, arrow=arrow)
    ex_iterable._init_state_dict()
    state_dict = ex_iterable.state_dict()
    assert state_dict["type"] == "BufferShuffledExamplesIterable"
    assert state_dict["num_examples_read"] == 0
    assert state_dict["num_examples_yielded"] == 0
    # the content of the shuffle buffer is not saved: past states of the underlying iterable are saved instead, and
    # the state at the beginning of the epoch is always available
    assert state_dict["previous_states"] == [
        {"examples_iterable": state_dict["examples_iterable"], "num_examples_read": 0, "num_examples_yielded": 0},
        {"examples_iterable": state_dict["examples_iterable"], "num_examples_read": 0, "num_examples_yielded": 0},
    ]
    assert json.loads(json.dumps(state_dict)) == state_dict, "the state dict has to be json serializable"

    assert len(_ids_of(ex_iterable)) == n
    state_dict = ex_iterable.state_dict()
    assert state_dict["num_examples_yielded"] == n
    assert state_dict["num_examples_read"] == n
    previous_states = state_dict["previous_states"]
    # only the two last states are kept: the oldest one is at least `num_std * buffer_size` examples behind, and the
    # most recent one replaces it as soon as it gets too recent
    assert len(previous_states) == 2
    assert 0 < previous_states[0]["num_examples_read"] <= previous_states[-1]["num_examples_read"] <= n
    assert n - previous_states[-1]["num_examples_read"] <= (num_std + 1) * buffer_size
    assert previous_states[-1]["num_examples_yielded"] <= previous_states[-1]["num_examples_read"]
    assert json.loads(json.dumps(state_dict)) == state_dict


@pytest.mark.parametrize("arrow", [False, True])
def test_buffer_shuffled_examples_iterable_warmup_num_examples(arrow):
    assert _buffer_shuffled_ex_iterable(100, 10, num_std=0, arrow=arrow).warmup_num_examples == 0
    assert _buffer_shuffled_ex_iterable(100, 10, num_std=3, arrow=arrow).warmup_num_examples == 30
    assert _buffer_shuffled_ex_iterable(100, 10, num_std=-1, arrow=arrow).warmup_num_examples == 0


def test_buffer_shuffled_examples_iterable_num_std_from_config(monkeypatch):
    monkeypatch.setattr(config, "SHUFFLE_BUFFER_WARMUP_NUM_STD", 3)
    ex_iterable = _buffer_shuffled_ex_iterable(100, 10, num_std=None)
    assert ex_iterable.num_std == 3
    assert ex_iterable.warmup_num_examples == 3 * 10


@pytest.mark.parametrize("arrow", [False, True])
def test_buffer_shuffled_examples_iterable_resumes_exactly_when_replaying_the_epoch(arrow):
    n, buffer_size = 60, 10
    # with `num_std * buffer_size >= n`, all the examples that have been read are read again when resuming: the shuffle
    # buffer is restored exactly as it was, and the iteration resumes exactly where it stopped
    num_std = n // buffer_size + 1
    full_ids = _ids_of(_buffer_shuffled_ex_iterable(n, buffer_size, num_std, arrow=arrow))
    assert sorted(full_ids) == list(range(n))
    for checkpoint in range(1, n, 7):
        ex_iterable = _buffer_shuffled_ex_iterable(n, buffer_size, num_std, arrow=arrow)
        ids, state_dict = _iterate_until_checkpoint(ex_iterable, checkpoint)
        if state_dict is None:
            continue
        ex_iterable.load_state_dict(state_dict)
        assert _ids_of(ex_iterable) == full_ids[len(ids) :], f"resuming from {checkpoint=} with {state_dict=}"


@pytest.mark.parametrize("num_std", [0, 1, 5])
@pytest.mark.parametrize("arrow", [False, True])
def test_buffer_shuffled_examples_iterable_resumes_with_warmup(arrow, num_std):
    n, buffer_size, batch_size = 200, 20, 5
    full_ids = _ids_of(_buffer_shuffled_ex_iterable(n, buffer_size, num_std, arrow=arrow, batch_size=batch_size))
    assert sorted(full_ids) == list(range(n))
    for checkpoint in (1, 20, 97, 150, 199):
        ex_iterable = _buffer_shuffled_ex_iterable(n, buffer_size, num_std, arrow=arrow, batch_size=batch_size)
        ids, state_dict = _iterate_until_checkpoint(ex_iterable, checkpoint)
        ex_iterable.load_state_dict(state_dict)
        resumed_ids = _ids_of(ex_iterable)
        assert set(resumed_ids) <= set(range(n))
        lost_ids = set(range(n)) - set(ids) - set(resumed_ids)
        repeated_ids = set(ids) & set(resumed_ids)
        # the examples that were in the shuffle buffer when the checkpoint was saved are lost, or read again and
        # yielded twice: this is bounded by the size of the buffer (+ the size of a batch of examples for arrow)
        assert len(lost_ids) <= buffer_size + batch_size, f"resuming from {checkpoint=} lost {lost_ids}"
        assert len(repeated_ids) <= buffer_size + batch_size, f"resuming from {checkpoint=} repeated {repeated_ids}"
        # the resumed iteration is not delayed, nor ahead: it yields about as many examples as it would have without
        # interrupting the iteration
        assert abs(len(resumed_ids) - (n - len(ids))) <= buffer_size + batch_size


@pytest.mark.parametrize("arrow", [False, True])
def test_buffer_shuffled_examples_iterable_resumes_same_way_twice(arrow):
    n, buffer_size, num_std = 200, 20, 2
    ex_iterable = _buffer_shuffled_ex_iterable(n, buffer_size, num_std, arrow=arrow)
    _, state_dict = _iterate_until_checkpoint(ex_iterable, n // 2)
    ex_iterable.load_state_dict(deepcopy(state_dict))
    resumed_ids = _ids_of(ex_iterable)
    ex_iterable.load_state_dict(deepcopy(state_dict))
    assert _ids_of(ex_iterable) == resumed_ids, "resuming twice from the same state dict has to give the same examples"


@pytest.mark.parametrize("arrow", [False, True])
def test_buffer_shuffled_examples_iterable_resumes_several_times(arrow):
    """Resuming again and again must not make the iteration take distance from a single uninterrupted iteration."""
    n, buffer_size, num_std = 500, 20, 5
    single_pass_ids = _ids_of(_buffer_shuffled_ex_iterable(n, buffer_size, num_std, arrow=arrow))
    ex_iterable = _buffer_shuffled_ex_iterable(n, buffer_size, num_std, arrow=arrow)
    ids = []
    while True:
        new_ids, state_dict = _iterate_until_checkpoint(ex_iterable, 50)
        ids.extend(new_ids)
        if state_dict is None:
            break
        ex_iterable.load_state_dict(state_dict)
    # the examples that are in the shuffle buffer at each checkpoint are either lost or yielded twice
    assert len(set(ids)) >= n - n // 50 * buffer_size
    # the iteration does not take distance from a single pass: the examples are yielded at about the same position
    positions = {example_id: position for position, example_id in enumerate(single_pass_ids)}
    displacements = [position - positions[example_id] for position, example_id in enumerate(ids)]
    assert np.std(displacements) < 2 * buffer_size, f"{np.std(displacements)=} for {buffer_size=}"


@pytest.mark.parametrize("arrow", [False, True])
def test_buffer_shuffled_examples_iterable_resumes_from_checkpoint_at_the_end_of_the_epoch(arrow):
    """A checkpoint saved when the underlying iterable is exhausted must not yield the last examples again and again.

    The examples that are still in the shuffle buffer are lost: they were all read before the checkpointed position, so
    yielding them would yield examples a second time.
    """
    n, buffer_size, num_std = 100, 20, 1
    ex_iterable = _buffer_shuffled_ex_iterable(n, buffer_size, num_std, arrow=arrow)
    ex_iterable._init_state_dict()
    ids, state_dict = [], None
    for _, examples in ex_iterable.iter_arrow() if arrow else ex_iterable:
        ids.extend(examples["id"].to_pylist() if isinstance(examples, pa.Table) else [examples["id"]])
        state_dict = json.loads(json.dumps(ex_iterable.state_dict()))
        if state_dict["num_examples_read"] == n:
            break
    assert state_dict["num_examples_read"] == n
    assert len(ids) < n, "the underlying iterable is exhausted, but the shuffle buffer still has examples"
    ex_iterable.load_state_dict(deepcopy(state_dict))
    assert _ids_of(ex_iterable) == []


def test_buffer_shuffled_examples_iterable_restore_legacy_state_dict(caplog):
    n, buffer_size = 200, 10
    ex_iterable = _buffer_shuffled_ex_iterable(n, buffer_size, num_std=5)
    ids, state_dict = _iterate_until_checkpoint(ex_iterable, n // 2)
    # a state dict saved by an older version of the library only contains the state of the underlying iterable
    legacy_state_dict = state_dict["examples_iterable"]
    ex_iterable = _buffer_shuffled_ex_iterable(n, buffer_size, num_std=5)
    ex_iterable._init_state_dict()
    with caplog.at_level("WARNING"):
        ex_iterable.load_state_dict(legacy_state_dict)
    assert any("shuffle buffer" in record.message for record in caplog.records)
    resumed_ids, new_state_dict = _iterate_until_checkpoint(ex_iterable, n // 4)
    # the shuffle buffer can't be refilled with the examples that were in it: they are lost, and none is yielded twice
    assert not set(resumed_ids) & set(ids), "examples that had already been yielded are not yielded again"
    # the counters are reset at the position of the legacy checkpoint: resuming from a state dict saved after the
    # legacy resume doesn't read the whole epoch again
    assert new_state_dict is not None
    ex_iterable.load_state_dict(new_state_dict)
    resumed_ids += _ids_of(ex_iterable)
    all_ids = ids + resumed_ids
    # at each checkpoint, the examples in the shuffle buffer are either lost or yielded a second time
    assert len(set(all_ids)) >= n - 2 * buffer_size, f"{len(set(all_ids))=}/{n} with {buffer_size=}"
    assert len(set(all_ids)) >= len(all_ids) - buffer_size, f"{len(set(all_ids))=}/{len(all_ids)} with {buffer_size=}"


def test_buffer_shuffled_examples_iterable_num_std_is_kept_when_transforming_data_sources():
    ex_iterable = _buffer_shuffled_ex_iterable(100, 10, num_std=3)
    for transformed in (
        ex_iterable.shift_rngs(1),
        ex_iterable.shuffle_data_sources(np.random.default_rng(42)),
        ex_iterable.shard_data_sources(2, 0),
        ex_iterable.reshard_data_sources(),
    ):
        assert isinstance(transformed, BufferShuffledExamplesIterable)
        assert transformed.num_std == 3
        assert transformed.warmup_num_examples == 3 * 10


def test_cycling_multi_sources_examples_iterable():
    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"text": "foo"})
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {"text": "bar"})
    ex_iterable = CyclingMultiSourcesExamplesIterable([ex_iterable1, ex_iterable2])
    expected = list(chain(*zip(generate_examples_fn(text="foo"), generate_examples_fn(text="bar"))))

    # The cycling stops as soon as one iterable is out of examples (here ex_iterable1), so the last sample from ex_iterable2 is unecessary
    expected = expected[:-1]

    assert next(iter(ex_iterable)) == expected[0]
    assert list(ex_iterable) == expected
    assert all((x["id"], x["text"]) == (i // 2, "bar" if i % 2 else "foo") for i, (_, x) in enumerate(ex_iterable))
    assert_load_state_dict_resumes_iteration(ex_iterable)


def test_sharded_cycling_multi_sources_examples_iterable():
    ex_iterable1 = ExamplesIterable(
        generate_examples_fn, {"text": "foo", "filepaths": [f"{i}.txt" for i in range(3)], "n": 2}
    )
    ex_iterable2 = ExamplesIterable(
        generate_examples_fn, {"text": "bar", "filepaths": [f"{i}.txt" for i in range(2)], "n": 2}
    )
    ex_iterable = CyclingMultiSourcesExamplesIterable([ex_iterable1, ex_iterable2])
    expected = [
        x
        for i in range(2)
        for x in chain(
            *zip(
                generate_examples_fn(text="foo", filepaths=[f"{i}.txt"], n=2),
                generate_examples_fn(text="bar", filepaths=[f"{i}.txt"], n=2),
            )
        )
    ]

    # The cycling stops as soon as one iterable is out of examples (here ex_iterable2 since it has 2 shards and ex_iterable1 has 3)

    assert next(iter(ex_iterable)) == expected[0]
    assert list(ex_iterable) == expected
    assert all(x["text"] == "bar" if i % 2 else "foo" for i, (_, x) in enumerate(ex_iterable))
    assert_load_state_dict_resumes_iteration(ex_iterable)


@pytest.mark.parametrize("probabilities", [None, (0.5, 0.5), (0.9, 0.1)])
def test_randomly_cycling_multi_sources_examples_iterable(probabilities):
    seed = 42
    generator = np.random.default_rng(seed)
    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"text": "foo"})
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {"text": "bar"})
    ex_iterable = RandomlyCyclingMultiSourcesExamplesIterable(
        [ex_iterable1, ex_iterable2], generator=generator, probabilities=probabilities
    )

    # The source used randomly changes at each example. It stops when one of the iterators is empty.
    rng = deepcopy(generator)
    iterators = (generate_examples_fn(text="foo"), generate_examples_fn(text="bar"))
    indices_iterator = cycle(rng.choice(len(iterators), size=1000, p=probabilities))
    expected = []
    lengths = [len(list(ex_iterable1)), len(list(ex_iterable2))]
    for i in indices_iterator:
        if lengths[0] == 0 or lengths[1] == 0:
            break
        for key, example in iterators[i]:
            expected.append((key, example))
            lengths[i] -= 1
            break
        else:
            break

    assert next(iter(ex_iterable)) == expected[0]
    assert list(ex_iterable) == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)


@pytest.mark.parametrize("probabilities", [None, (0.5, 0.5), (0.9, 0.1)])
@pytest.mark.parametrize("stopping_strategy", ["first_exhausted", "all_exhausted"])
@pytest.mark.parametrize("step", [-1, 0, 5, 20, 30, 300])
def test_randomly_cycling_multi_sources_examples_iterable_state(probabilities, stopping_strategy, step):
    seed = 42
    generator = np.random.default_rng(seed)
    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"text": "foo"})
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {"text": "bar"})
    ex_iterable = RandomlyCyclingMultiSourcesExamplesIterable(
        [ex_iterable1, ex_iterable2],
        generator=generator,
        probabilities=probabilities,
        stopping_strategy=stopping_strategy,
    )
    step = min(step, len(list(ex_iterable)) - 1)
    ex_iterable._init_state_dict()
    state_dict = ex_iterable.state_dict()
    examples = []
    for i, x in enumerate(ex_iterable):
        examples.append(x)
        if i == step:
            state_dict = ex_iterable.state_dict()
    ex_iterable.load_state_dict(state_dict)
    assert examples[step + 1 :] == list(ex_iterable)


@pytest.mark.parametrize(
    "n, func, batched, batch_size",
    [
        (3, lambda x: {"id+1": x["id"] + 1}, False, None),  # just add 1 to the id
        (3, lambda x: {"id+1": [x["id"][0] + 1]}, True, 1),  # same with bs=1
        (5, lambda x: {"id+1": [i + 1 for i in x["id"]]}, True, 10),  # same with bs=10
        (25, lambda x: {"id+1": [i + 1 for i in x["id"]]}, True, 10),  # same with bs=10
        (5, lambda x: {"id+1": [i + 1 for i in x["id"]]}, True, None),  # same with bs=None
        (5, lambda x: {"id+1": [i + 1 for i in x["id"]]}, True, -1),  # same with bs<=0
        (3, lambda x: {k: v * 2 for k, v in x.items()}, True, 1),  # make a duplicate of each example
    ],
)
def test_mapped_examples_iterable(n, func, batched, batch_size):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    ex_iterable = MappedExamplesIterable(base_ex_iterable, func, batched=batched, batch_size=batch_size)
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    if batched is False:
        expected = [{**x, **func(x)} for x in all_examples]
    else:
        # For batched map we have to format the examples as a batch (i.e. in one single dictionary) to pass the batch to the function
        all_transformed_examples = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = _examples_to_batch(examples)
            transformed_batch = func(batch)
            all_transformed_examples.extend(_batch_to_examples(transformed_batch))
        expected = _examples_to_batch(all_examples)
        expected.update(_examples_to_batch(all_transformed_examples))
        expected = list(_batch_to_examples(expected))
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)


@pytest.mark.parametrize(
    "n, func, batched, batch_size",
    [
        (3, lambda x: {"id+1": x["id"] + 1}, False, None),  # just add 1 to the id
        (3, lambda x: {"id+1": [x["id"][0] + 1]}, True, 1),  # same with bs=1
        (5, lambda x: {"id+1": [i + 1 for i in x["id"]]}, True, 10),  # same with bs=10
        (25, lambda x: {"id+1": [i + 1 for i in x["id"]]}, True, 10),  # same with bs=10
        (5, lambda x: {"id+1": [i + 1 for i in x["id"]]}, True, None),  # same with bs=None
        (5, lambda x: {"id+1": [i + 1 for i in x["id"]]}, True, -1),  # same with bs<=0
        (3, lambda x: {k: v * 2 for k, v in x.items()}, True, 1),  # make a duplicate of each example
    ],
)
def test_mapped_examples_iterable_drop_last_batch(n, func, batched, batch_size):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    ex_iterable = MappedExamplesIterable(
        base_ex_iterable, func, batched=batched, batch_size=batch_size, drop_last_batch=True
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    is_empty = False
    if batched is False:
        # `drop_last_batch` has no effect here
        expected = [{**x, **func(x)} for x in all_examples]
    else:
        # For batched map we have to format the examples as a batch (i.e. in one single dictionary) to pass the batch to the function
        all_transformed_examples = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            if len(examples) < batch_size:  # ignore last batch
                break
            batch = _examples_to_batch(examples)
            transformed_batch = func(batch)
            all_transformed_examples.extend(_batch_to_examples(transformed_batch))
        all_examples = all_examples if n % batch_size == 0 else all_examples[: n // batch_size * batch_size]
        if all_examples:
            expected = _examples_to_batch(all_examples)
            expected.update(_examples_to_batch(all_transformed_examples))
            expected = list(_batch_to_examples(expected))
        else:
            is_empty = True

    if not is_empty:
        assert next(iter(ex_iterable))[1] == expected[0]
        assert [x for _, x in ex_iterable] == expected
    else:
        with pytest.raises(StopIteration):
            next(iter(ex_iterable))


def _wrap_async(func, *args, **kwargs):
    async def wrapped_func(*args, **kwargs):
        return func(*args, **kwargs)

    return wrapped_func


@pytest.mark.parametrize(
    "n, func, batched, batch_size",
    [
        (3, lambda x, index: {"id+idx": x["id"] + index}, False, None),  # add the index to the id
        (
            25,
            lambda x, indices: {"id+idx": [i + j for i, j in zip(x["id"], indices)]},
            True,
            10,
        ),  # add the index to the id
        (5, lambda x, indices: {"id+idx": [i + j for i, j in zip(x["id"], indices)]}, True, None),  # same with bs=None
        (5, lambda x, indices: {"id+idx": [i + j for i, j in zip(x["id"], indices)]}, True, -1),  # same with bs<=0
    ],
)
@pytest.mark.parametrize("wrapper", [lambda x: x, _wrap_async])
def test_mapped_examples_iterable_with_indices(n, func, batched, batch_size, wrapper):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    ex_iterable = MappedExamplesIterable(
        base_ex_iterable, wrapper(func), batched=batched, batch_size=batch_size, with_indices=True
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    if batched is False:
        expected = [{**x, **func(x, idx)} for idx, x in enumerate(all_examples)]
    else:
        # For batched map we have to format the examples as a batch (i.e. in one single dictionary) to pass the batch to the function
        all_transformed_examples = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = _examples_to_batch(examples)
            indices = list(range(batch_offset, batch_offset + len(examples)))
            transformed_batch = func(batch, indices)
            all_transformed_examples.extend(_batch_to_examples(transformed_batch))
        expected = _examples_to_batch(all_examples)
        expected.update(_examples_to_batch(all_transformed_examples))
        expected = list(_batch_to_examples(expected))
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)


@pytest.mark.parametrize(
    "n, func, batched, batch_size, remove_columns",
    [
        (3, lambda x: {"id+1": x["id"] + 1}, False, None, ["extra_column"]),  # just add 1 to the id
        (25, lambda x: {"id+1": [i + 1 for i in x["id"]]}, True, 10, ["extra_column"]),  # same with bs=10
        (
            50,
            lambda x: {"foo": ["bar"] * np.random.default_rng(x["id"][0]).integers(0, 10)},
            True,
            8,
            ["extra_column", "id"],
        ),  # make a duplicate of each example
        (5, lambda x: {"id+1": [i + 1 for i in x["id"]]}, True, None, ["extra_column"]),  # same with bs=None
        (5, lambda x: {"id+1": [i + 1 for i in x["id"]]}, True, -1, ["extra_column"]),  # same with bs<=0
    ],
)
def test_mapped_examples_iterable_remove_columns(n, func, batched, batch_size, remove_columns):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n, "extra_column": "foo"})
    ex_iterable = MappedExamplesIterable(
        base_ex_iterable, func, batched=batched, batch_size=batch_size, remove_columns=remove_columns
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    columns_to_remove = remove_columns if isinstance(remove_columns, list) else [remove_columns]
    if batched is False:
        expected = [{**{k: v for k, v in x.items() if k not in columns_to_remove}, **func(x)} for x in all_examples]
    else:
        # For batched map we have to format the examples as a batch (i.e. in one single dictionary) to pass the batch to the function
        all_transformed_examples = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = _examples_to_batch(examples)
            transformed_batch = func(batch)
            all_transformed_examples.extend(_batch_to_examples(transformed_batch))
        expected = {k: v for k, v in _examples_to_batch(all_examples).items() if k not in columns_to_remove}
        expected.update(_examples_to_batch(all_transformed_examples))
        expected = list(_batch_to_examples(expected))
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)


# issue #7345 and PR #7353
@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("batch_size", [None, 2])
@pytest.mark.parametrize("input_columns", [None, ["i"]])
@pytest.mark.parametrize("remove_columns", [None, ["i"]])
@pytest.mark.parametrize("new_output", [False, True])
def test_iterable_dataset_vs_dataset_map(batched, batch_size, input_columns, remove_columns, new_output):
    if input_columns is not None and not new_output:
        return

    ds1 = Dataset.from_list([{"i": i} for i in range(4)])

    if batched:

        def f1(i):
            return {"i": [j + 1 for j in i]}
    else:

        def f1(i):
            return {"i": i + 1}

    if input_columns is None:

        def f2(x):
            return f1(x["i"])
    else:
        f2 = f1

    if new_output:
        f = f2
    else:

        def f(x):
            x["i"] = f2(x)["i"]
            return x

    r = [
        list(
            ds2.map(
                f,
                batch_size=batch_size,
                batched=batched,
                remove_columns=remove_columns,
                input_columns=input_columns,
            )
        )
        for ds2 in [ds1, ds1.to_iterable_dataset()]
    ]
    r[1] = [x for x in r[1] if len(x) > 0]
    assert len(r[0]) == len(r[1])
    assert all(x == y for x, y in zip(*r))


def test_iterable_dataset_map_batched_shrink_without_all_columns_raises():
    # A batched function that shrinks the batch but does not re-emit every retained input column
    # used to silently produce misaligned/truncated rows instead of raising.
    # Eager Dataset.map raises pyarrow.lib.ArrowInvalid on the same input, so streaming should
    # fail loudly too (this code path mimics Dataset.map).
    data = [{"a": i, "b": i} for i in range(6)]

    def shrink(batch):
        return {"a": [x for x in batch["a"] if x >= 3]}

    ds = IterableDataset.from_generator(lambda: iter(data)).map(shrink, batched=True, batch_size=6)
    with pytest.raises(ValueError, match="Column lengths mismatch"):
        list(ds)

    # Parity with eager Dataset.map, which already raises on the identical input.
    with pytest.raises(pa.lib.ArrowInvalid, match="expected length"):
        Dataset.from_list(data).map(shrink, batched=True, batch_size=6)


def test_iterable_dataset_map_batched_expand_without_all_columns_raises():
    # A batched function that grows the returned column beyond the batch length without re-emitting
    # the retained input columns used to raise a bare IndexError; it should raise a clear ValueError.
    data = [{"a": i, "b": i} for i in range(6)]

    def expand(batch):
        return {"a": [x for x in batch["a"] for _ in range(2)]}

    ds = IterableDataset.from_generator(lambda: iter(data)).map(expand, batched=True, batch_size=6)
    with pytest.raises(ValueError, match="Column lengths mismatch"):
        list(ds)


def test_iterable_dataset_map_batched_new_shorter_column_raises():
    # A batched function that only returns a new column shorter than the batch, while keeping the
    # input columns, used to raise a bare IndexError; it should raise a clear ValueError.
    data = [{"a": i, "b": i} for i in range(6)]

    def new_shorter(batch):
        return {"c": [x for x in batch["a"] if x >= 3]}

    ds = IterableDataset.from_generator(lambda: iter(data)).map(new_shorter, batched=True, batch_size=6)
    with pytest.raises(ValueError, match="Column lengths mismatch"):
        list(ds)


def test_iterable_dataset_map_batched_length_change_valid_patterns():
    # Legitimate batched patterns that change the row count must keep working after the length check.
    data = [{"a": i, "b": i} for i in range(6)]

    def mk():
        return IterableDataset.from_generator(lambda: iter(data))

    # 1) Every column re-emitted at a new (doubled) length.
    doubled = list(
        mk().map(
            lambda b: {k: [v for v in vals for _ in range(2)] for k, vals in b.items()},
            batched=True,
            batch_size=3,
        )
    )
    assert len(doubled) == 12
    assert doubled[0] == {"a": 0, "b": 0} and doubled[1] == {"a": 0, "b": 0}

    # 2) Every column re-emitted at a shrunk (filtered) length.
    shrunk = list(
        mk().map(
            lambda b: {k: [v for i, v in enumerate(vals) if b["a"][i] >= 3] for k, vals in b.items()},
            batched=True,
            batch_size=6,
        )
    )
    assert shrunk == [{"a": 3, "b": 3}, {"a": 4, "b": 4}, {"a": 5, "b": 5}]

    # 3) Same-length overwrite of an existing column.
    overwritten = list(mk().map(lambda b: {"a": [x + 1 for x in b["a"]]}, batched=True, batch_size=6))
    assert [x["a"] for x in overwritten] == [1, 2, 3, 4, 5, 6]
    assert [x["b"] for x in overwritten] == [0, 1, 2, 3, 4, 5]

    # 4) New column at batch length.
    with_new_col = list(mk().map(lambda b: {"c": [x * 10 for x in b["a"]]}, batched=True, batch_size=6))
    assert [x["c"] for x in with_new_col] == [0, 10, 20, 30, 40, 50]

    # 5) New column at a different length while dropping every input column via remove_columns.
    replaced = list(mk().map(lambda b: {"c": [1, 2]}, batched=True, batch_size=6, remove_columns=["a", "b"]))
    assert replaced == [{"c": 1}, {"c": 2}]


@pytest.mark.parametrize(
    "n, func, batched, batch_size, fn_kwargs",
    [
        (3, lambda x, y=0: {"id+y": x["id"] + y}, False, None, None),
        (3, lambda x, y=0: {"id+y": x["id"] + y}, False, None, {"y": 3}),
        (25, lambda x, y=0: {"id+y": [i + y for i in x["id"]]}, True, 10, {"y": 3}),
        (5, lambda x, y=0: {"id+y": [i + y for i in x["id"]]}, True, None, {"y": 3}),  # same with bs=None
        (5, lambda x, y=0: {"id+y": [i + y for i in x["id"]]}, True, -1, {"y": 3}),  # same with bs<=0
    ],
)
def test_mapped_examples_iterable_fn_kwargs(n, func, batched, batch_size, fn_kwargs):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    ex_iterable = MappedExamplesIterable(
        base_ex_iterable, func, batched=batched, batch_size=batch_size, fn_kwargs=fn_kwargs
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    if fn_kwargs is None:
        fn_kwargs = {}
    if batched is False:
        expected = [{**x, **func(x, **fn_kwargs)} for x in all_examples]
    else:
        # For batched map we have to format the examples as a batch (i.e. in one single dictionary) to pass the batch to the function
        all_transformed_examples = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = _examples_to_batch(examples)
            transformed_batch = func(batch, **fn_kwargs)
            all_transformed_examples.extend(_batch_to_examples(transformed_batch))
        expected = _examples_to_batch(all_examples)
        expected.update(_examples_to_batch(all_transformed_examples))
        expected = list(_batch_to_examples(expected))
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)


@pytest.mark.parametrize(
    "n, func, batched, batch_size, input_columns",
    [
        (3, lambda id_: {"id+1": id_ + 1}, False, None, ["id"]),  # just add 1 to the id
        (25, lambda ids_: {"id+1": [i + 1 for i in ids_]}, True, 10, ["id"]),  # same with bs=10
        (5, lambda ids_: {"id+1": [i + 1 for i in ids_]}, True, None, ["id"]),  # same with bs=None
        (5, lambda ids_: {"id+1": [i + 1 for i in ids_]}, True, -1, ["id"]),  # same with bs<=0
    ],
)
def test_mapped_examples_iterable_input_columns(n, func, batched, batch_size, input_columns):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    ex_iterable = MappedExamplesIterable(
        base_ex_iterable, func, batched=batched, batch_size=batch_size, input_columns=input_columns
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    columns_to_input = input_columns if isinstance(input_columns, list) else [input_columns]
    if batched is False:
        expected = [{**x, **func(*[x[col] for col in columns_to_input])} for x in all_examples]
    else:
        # For batched map we have to format the examples as a batch (i.e. in one single dictionary) to pass the batch to the function
        all_transformed_examples = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = _examples_to_batch(examples)
            transformed_batch = func(*[batch[col] for col in columns_to_input])
            all_transformed_examples.extend(_batch_to_examples(transformed_batch))
        expected = _examples_to_batch(all_examples)
        expected.update(_examples_to_batch(all_transformed_examples))
        expected = list(_batch_to_examples(expected))
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)


@pytest.mark.parametrize(
    "n, func, batched, batch_size",
    [
        (3, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), False, None),  # just add 1 to the id
        (3, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, 1),  # same with bs=1
        (5, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, 10),  # same with bs=10
        (25, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, 10),  # same with bs=10
        (5, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, -1),  # same with bs<=0
        (3, lambda t: pa.concat_tables([t] * 2), True, 1),  # make a duplicate of each example
    ],
)
def test_mapped_examples_iterable_arrow_format(n, func, batched, batch_size):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    base_ex_iterable = RebatchedArrowExamplesIterable(
        base_ex_iterable, batch_size=batch_size if batched else 1, force_convert_to_arrow=True
    )
    ex_iterable = MappedExamplesIterable(
        base_ex_iterable,
        func,
        batched=batched,
        batch_size=batch_size,
        formatting=FormattingConfig(format_type="arrow"),
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    if batched is False:
        expected = [func(pa.Table.from_pylist([x])).to_pylist()[0] for x in all_examples]
    else:
        expected = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = pa.Table.from_pylist(examples)
            expected.extend(func(batch).to_pylist())
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)
    assert_load_state_dict_resumes_arrow_iteration(ex_iterable)


@pytest.mark.parametrize(
    "n, func, batched, batch_size",
    [
        (3, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), False, None),  # just add 1 to the id
        (3, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, 1),  # same with bs=1
        (5, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, 10),  # same with bs=10
        (25, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, 10),  # same with bs=10
        (5, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, None),  # same with bs=None
        (5, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, -1),  # same with bs<=0
        (3, lambda t: pa.concat_tables([t] * 2), True, 1),  # make a duplicate of each example
    ],
)
def test_mapped_examples_iterable_arrow_format_from_arrow_examples_iterable(n, func, batched, batch_size):
    base_ex_iterable = ArrowExamplesIterable(generate_tables_fn, {"n": n})
    if not batched or batch_size is not None:
        base_ex_iterable = RebatchedArrowExamplesIterable(base_ex_iterable, batch_size=batch_size if batched else 1)
    ex_iterable = MappedExamplesIterable(
        base_ex_iterable,
        func,
        batched=batched,
        batch_size=batch_size,
        formatting=FormattingConfig(format_type="arrow"),
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    if batched is False:
        expected = [func(pa.Table.from_pylist([x])).to_pylist()[0] for x in all_examples]
    else:
        expected = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = pa.Table.from_pylist(examples)
            expected.extend(func(batch).to_pylist())
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)
    assert_load_state_dict_resumes_arrow_iteration(ex_iterable)


@pytest.mark.parametrize(
    "n, func, batched, batch_size",
    [
        (3, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), False, None),  # just add 1 to the id
        (3, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, 1),  # same with bs=1
        (5, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, 10),  # same with bs=10
        (25, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, 10),  # same with bs=10
        (5, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, -1),  # same with bs<=0
        (3, lambda t: pa.concat_tables([t] * 2), True, 1),  # make a duplicate of each example
    ],
)
def test_mapped_examples_iterable_drop_last_batch_and_arrow_format(n, func, batched, batch_size):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    base_ex_iterable = RebatchedArrowExamplesIterable(
        base_ex_iterable, batch_size=batch_size if batched else 1, force_convert_to_arrow=True
    )
    ex_iterable = MappedExamplesIterable(
        base_ex_iterable,
        func,
        batched=batched,
        batch_size=batch_size,
        drop_last_batch=True,
        formatting=FormattingConfig(format_type="arrow"),
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    is_empty = False
    if batched is False:
        # `drop_last_batch` has no effect here
        expected = [func(pa.Table.from_pylist([x])).to_pylist()[0] for x in all_examples]
    else:
        all_transformed_examples = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            if len(examples) < batch_size:  # ignore last batch
                break
            batch = pa.Table.from_pylist(examples)
            out = func(batch)
            all_transformed_examples.extend(
                out.to_pylist()
            )  # we don't merge with input since they're arrow tables and not dictionaries
        all_examples = all_examples if n % batch_size == 0 else all_examples[: n // batch_size * batch_size]
        if all_examples:
            expected = all_transformed_examples
        else:
            is_empty = True

    if not is_empty:
        assert next(iter(ex_iterable))[1] == expected[0]
        assert [x for _, x in ex_iterable] == expected
    else:
        with pytest.raises(StopIteration):
            next(iter(ex_iterable))


@pytest.mark.parametrize(
    "n, func, batched, batch_size",
    [
        (
            3,
            lambda t, index: t.append_column("id+idx", pc.add(t["id"], index)),
            False,
            None,
        ),  # add the index to the id
        (
            25,
            lambda t, indices: t.append_column("id+idx", pc.add(t["id"], indices)),
            True,
            10,
        ),  # add the index to the id
        (5, lambda t, indices: t.append_column("id+idx", pc.add(t["id"], indices)), True, -1),  # same with bs<=0
    ],
)
def test_mapped_examples_iterable_with_indices_and_arrow_format(n, func, batched, batch_size):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    base_ex_iterable = RebatchedArrowExamplesIterable(
        base_ex_iterable, batch_size=batch_size if batched else 1, force_convert_to_arrow=True
    )
    ex_iterable = MappedExamplesIterable(
        base_ex_iterable,
        func,
        batched=batched,
        batch_size=batch_size,
        with_indices=True,
        formatting=FormattingConfig(format_type="arrow"),
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    if batched is False:
        expected = [func(pa.Table.from_pylist([x]), i).to_pylist()[0] for i, x in enumerate(all_examples)]
    else:
        expected = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = pa.Table.from_pylist(examples)
            expected.extend(func(batch, list(range(batch_offset, batch_offset + len(batch)))).to_pylist())
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)
    assert_load_state_dict_resumes_arrow_iteration(ex_iterable)


@pytest.mark.parametrize(
    "n, func, batched, batch_size, remove_columns",
    [
        (
            3,
            lambda t: t.append_column("id+1", pc.add(t["id"], 1)),
            False,
            None,
            ["extra_column"],
        ),  # just add 1 to the id
        (25, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, 10, ["extra_column"]),  # same with bs=10
        (
            50,
            lambda t: pa.table({"foo": ["bar"] * np.random.default_rng(t["id"][0].as_py()).integers(0, 10)}),
            True,
            8,
            ["extra_column", "id"],
        ),  # make a duplicate of each example
        (5, lambda t: t.append_column("id+1", pc.add(t["id"], 1)), True, -1, ["extra_column"]),  # same with bs<=0
    ],
)
def test_mapped_examples_iterable_remove_columns_arrow_format(n, func, batched, batch_size, remove_columns):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n, "extra_column": "foo"})
    base_ex_iterable = RebatchedArrowExamplesIterable(
        base_ex_iterable, batch_size=batch_size if batched else 1, force_convert_to_arrow=True
    )
    ex_iterable = MappedExamplesIterable(
        base_ex_iterable,
        func,
        batched=batched,
        batch_size=batch_size,
        remove_columns=remove_columns,
        formatting=FormattingConfig(format_type="arrow"),
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    columns_to_remove = remove_columns if isinstance(remove_columns, list) else [remove_columns]
    if batched is False:
        expected = [
            {**{k: v for k, v in func(pa.Table.from_pylist([x])).to_pylist()[0].items() if k not in columns_to_remove}}
            for x in all_examples
        ]
    else:
        expected = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = pa.Table.from_pylist(examples)
            expected.extend(
                [{k: v for k, v in x.items() if k not in columns_to_remove} for x in func(batch).to_pylist()]
            )
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)
    assert_load_state_dict_resumes_arrow_iteration(ex_iterable)


@pytest.mark.parametrize(
    "n, func, batched, batch_size, fn_kwargs",
    [
        (3, lambda t, y=0: t.append_column("id+idx", pc.add(t["id"], y)), False, None, None),
        (3, lambda t, y=0: t.append_column("id+idx", pc.add(t["id"], y)), False, None, {"y": 3}),
        (25, lambda t, y=0: t.append_column("id+idx", pc.add(t["id"], y)), True, 10, {"y": 3}),
        (5, lambda t, y=0: t.append_column("id+idx", pc.add(t["id"], y)), True, -1, {"y": 3}),  # same with bs<=0
    ],
)
def test_mapped_examples_iterable_fn_kwargs_and_arrow_format(n, func, batched, batch_size, fn_kwargs):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    base_ex_iterable = RebatchedArrowExamplesIterable(
        base_ex_iterable, batch_size=batch_size if batched else 1, force_convert_to_arrow=True
    )
    ex_iterable = MappedExamplesIterable(
        base_ex_iterable,
        func,
        batched=batched,
        batch_size=batch_size,
        fn_kwargs=fn_kwargs,
        formatting=FormattingConfig(format_type="arrow"),
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    if fn_kwargs is None:
        fn_kwargs = {}
    if batched is False:
        expected = [func(pa.Table.from_pylist([x]), **fn_kwargs).to_pylist()[0] for x in all_examples]
    else:
        expected = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = pa.Table.from_pylist(examples)
            expected.extend(func(batch, **fn_kwargs).to_pylist())
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)
    assert_load_state_dict_resumes_arrow_iteration(ex_iterable)


@pytest.mark.parametrize(
    "n, func, batched, batch_size, input_columns",
    [
        (3, lambda id_: pa.table({"id+1": pc.add(id_, 1)}), False, None, ["id"]),  # just add 1 to the id
        (25, lambda ids_: pa.table({"id+1": pc.add(ids_, 1)}), True, 10, ["id"]),  # same with bs=10
        (5, lambda ids_: pa.table({"id+1": pc.add(ids_, 1)}), True, -1, ["id"]),  # same with bs<=0
    ],
)
def test_mapped_examples_iterable_input_columns_and_arrow_format(n, func, batched, batch_size, input_columns):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    base_ex_iterable = RebatchedArrowExamplesIterable(
        base_ex_iterable, batch_size=batch_size if batched else 1, force_convert_to_arrow=True
    )
    ex_iterable = MappedExamplesIterable(
        base_ex_iterable,
        func,
        batched=batched,
        batch_size=batch_size,
        input_columns=input_columns,
        formatting=FormattingConfig(format_type="arrow"),
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    columns_to_input = input_columns if isinstance(input_columns, list) else [input_columns]
    if batched is False:
        expected = [
            func(*[pa.Table.from_pylist([x])[col] for col in columns_to_input]).to_pylist()[0] for x in all_examples
        ]
    else:
        expected = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = pa.Table.from_pylist(examples)
            expected.extend(func(*[batch[col] for col in columns_to_input]).to_pylist())
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)
    assert_load_state_dict_resumes_arrow_iteration(ex_iterable)


@pytest.mark.parametrize(
    "n, func, batched, batch_size",
    [
        (3, lambda x: x["id"] % 2 == 0, False, None),  # keep even number
        (3, lambda x: [x["id"][0] % 2 == 0], True, 1),  # same with bs=1
        (25, lambda x: [i % 2 == 0 for i in x["id"]], True, 10),  # same with bs=10
        (5, lambda x: [i % 2 == 0 for i in x["id"]], True, None),  # same with bs=None
        (5, lambda x: [i % 2 == 0 for i in x["id"]], True, -1),  # same with bs<=0
        (3, lambda x: False, False, None),  # return 0 examples
        (3, lambda x: [False] * len(x["id"]), True, 10),  # same with bs=10
    ],
)
def test_filtered_examples_iterable(n, func, batched, batch_size):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    ex_iterable = FilteredExamplesIterable(base_ex_iterable, func, batched=batched, batch_size=batch_size)
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    if batched is False:
        expected = [x for x in all_examples if func(x)]
    else:
        # For batched filter we have to format the examples as a batch (i.e. in one single dictionary) to pass the batch to the function
        expected = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = _examples_to_batch(examples)
            mask = func(batch)
            expected.extend([x for x, to_keep in zip(examples, mask) if to_keep])
    if expected:
        assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)


@pytest.mark.parametrize(
    "n, func, batched, batch_size",
    [
        (3, lambda x, index: index % 2 == 0, False, None),  # keep even number
        (25, lambda x, indices: [idx % 2 == 0 for idx in indices], True, 10),  # same with bs=10
        (5, lambda x, indices: [idx % 2 == 0 for idx in indices], True, None),  # same with bs=None
        (5, lambda x, indices: [idx % 2 == 0 for idx in indices], True, -1),  # same with bs<=0
    ],
)
def test_filtered_examples_iterable_with_indices(n, func, batched, batch_size):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    ex_iterable = FilteredExamplesIterable(
        base_ex_iterable, func, batched=batched, batch_size=batch_size, with_indices=True
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    if batched is False:
        expected = [x for idx, x in enumerate(all_examples) if func(x, idx)]
    else:
        # For batched filter we have to format the examples as a batch (i.e. in one single dictionary) to pass the batch to the function
        expected = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = _examples_to_batch(examples)
            indices = list(range(batch_offset, batch_offset + len(examples)))
            mask = func(batch, indices)
            expected.extend([x for x, to_keep in zip(examples, mask) if to_keep])
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)


@pytest.mark.parametrize(
    "n, func, batched, batch_size, input_columns",
    [
        (3, lambda id_: id_ % 2 == 0, False, None, ["id"]),  # keep even number
        (25, lambda ids_: [i % 2 == 0 for i in ids_], True, 10, ["id"]),  # same with bs=10
        (3, lambda ids_: [i % 2 == 0 for i in ids_], True, None, ["id"]),  # same with bs=None
        (3, lambda ids_: [i % 2 == 0 for i in ids_], True, None, ["id"]),  # same with bs=None
    ],
)
def test_filtered_examples_iterable_input_columns(n, func, batched, batch_size, input_columns):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    ex_iterable = FilteredExamplesIterable(
        base_ex_iterable, func, batched=batched, batch_size=batch_size, input_columns=input_columns
    )
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    columns_to_input = input_columns if isinstance(input_columns, list) else [input_columns]
    if batched is False:
        expected = [x for x in all_examples if func(*[x[col] for col in columns_to_input])]
    else:
        # For batched filter we have to format the examples as a batch (i.e. in one single dictionary) to pass the batch to the function
        expected = []
        # If batch_size is None or <=0, we use the whole dataset as a single batch
        if batch_size is None or batch_size <= 0:
            batch_size = len(all_examples)
        for batch_offset in range(0, len(all_examples), batch_size):
            examples = all_examples[batch_offset : batch_offset + batch_size]
            batch = _examples_to_batch(examples)
            mask = func(*[batch[col] for col in columns_to_input])
            expected.extend([x for x, to_keep in zip(examples, mask) if to_keep])
    assert next(iter(ex_iterable))[1] == expected[0]
    assert [x for _, x in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)


def test_map_async():
    dset = Dataset.from_dict({"x": range(100)}).to_iterable_dataset()

    async def f(example):
        await asyncio.sleep(0.1)
        return {"y": 1}

    _start = time.time()
    out = dset.map(f)
    assert time.time() - _start < 2.0
    assert next(iter(out))["y"] == 1

    async def f(batch):
        await asyncio.sleep(0.1)
        return {"y": [1] * len(batch["x"])}

    _start = time.time()
    out = dset.map(f, batched=True)
    assert time.time() - _start < 2.0
    assert next(iter(out))["y"] == 1


@pytest.mark.parametrize("batched", [False, True])
def test_map_async_stop_early_cancels_tasks(batched):
    """Stopping an async map early must not leave pending tasks nor a dangling event loop behind.

    A "break" in the consumer closes the iterator with a GeneratorExit; tasks that are not canceled then get
    garbage collected while still pending, which makes asyncio log one "Task was destroyed but it is pending!"
    error per task, and the event loop they were created on is never closed.
    """
    dset = Dataset.from_dict({"x": range(200)}).to_iterable_dataset()

    if batched:

        async def f(batch):
            if min(batch["x"]) >= 3:  # only the first batch is meant to complete
                await asyncio.sleep(60.0)
            return {"y": [1] * len(batch["x"])}

    else:

        async def f(example):
            if example["x"] >= 3:  # only the first examples are meant to complete
                await asyncio.sleep(60.0)
            return {"y": 1}

    dset = dset.map(f, batched=batched, batch_size=4)
    ex_iterable = dset._ex_iterable

    iterator = iter(dset)
    for _ in range(3):
        next(iterator)

    loops_and_tasks = list(ex_iterable._owned_loops_and_tasks)
    pending_before = sum(1 for _, tasks in loops_and_tasks for task in tasks if not task.done())
    assert pending_before > 0

    iterator.close()

    assert ex_iterable._owned_loops_and_tasks == []
    assert all(task.done() for _, tasks in loops_and_tasks for task in tasks)
    # The loop is kept open on purpose: the next iteration reuses it (see _AsyncMapLoopCache).
    assert all(not loop.is_closed() for loop, _ in loops_and_tasks)


def test_map_async_reuses_event_loop_across_iterations():
    """An asyncio object created once must survive from one "iter()" to the next.

    An asyncio.Semaphore binds itself to the loop of its first use and then raises "is bound to a different event
    loop" when used from another one. Creating the object outside of the map function (a module level semaphore, a
    shared aiohttp session, a limiter held by a dataset wrapper...) therefore only works if iterations share a loop.
    """
    semaphore = asyncio.Semaphore(2)

    async def f(example):
        async with semaphore:
            await asyncio.sleep(0)
            return {"y": example["x"] + 1}

    dset = Dataset.from_dict({"x": range(6)}).to_iterable_dataset().map(f)

    assert [example["y"] for example in dset] == [1, 2, 3, 4, 5, 6]
    assert [example["y"] for example in dset] == [1, 2, 3, 4, 5, 6]
    # resuming iterates the dataset again too, which used to fail the same way
    iterator = iter(dset)
    assert [next(iterator)["y"] for _ in range(3)] == [1, 2, 3]
    mid_iteration_state = dset.state_dict()
    iterator.close()
    dset.load_state_dict(mid_iteration_state)
    assert [example["y"] for example in dset] == [4, 5, 6]


def test_map_async_loop_is_closed_when_the_dataset_is_dropped():
    """Reusing the loop must not turn it into a resource leak: it is closed with the dataset."""

    async def f(example):
        await asyncio.sleep(0)
        return {"y": example["x"]}

    dset = Dataset.from_dict({"x": range(3)}).to_iterable_dataset().map(f)
    assert [example["y"] for example in dset] == [0, 1, 2]

    (loop,) = list(dset._ex_iterable._async_map_loops._loops.values())
    assert not loop.is_closed()

    # a dataset derived from it ("skip"/"take" copy the iterable tree at iteration time) shares the same loop, so
    # it stays open until the last of them is gone
    derived = dset.take(2)
    assert [example["y"] for example in derived] == [0, 1]
    del derived
    gc.collect()
    assert not loop.is_closed()

    del dset
    gc.collect()
    assert loop.is_closed()


def test_map_async_error_is_reported_once(caplog, monkeypatch):
    """The failures of the other in-flight examples must not spam the logs.

    Every example of an async map runs in its own task, and asyncio logs one "Task exception was never
    retrieved" traceback for every task whose exception nobody took. Only the first failure reaches the
    consumer, so the other ones bury it under one identical traceback per in-flight example.
    """
    monkeypatch.setattr(config, "MAX_NUM_RUNNING_ASYNC_MAP_FUNCTIONS_IN_PARALLEL", 10)
    dset = Dataset.from_dict({"x": range(200)}).to_iterable_dataset()

    async def f(example):
        await asyncio.sleep(0)
        raise ValueError("boom")

    dset = dset.map(f)

    with caplog.at_level(logging.ERROR, logger="asyncio"):
        with pytest.raises(ValueError, match="boom"):
            next(iter(dset))
        gc.collect()

    assert not [record for record in caplog.records if "Task exception was never retrieved" in record.getMessage()]


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("use_arrow", [False, True])
@pytest.mark.parametrize("max_concurrency", [2, 1000])
@pytest.mark.parametrize("wrapper", [lambda function: function, _wrap_async])
def test_map_resume_multiple_times(batched, use_arrow, max_concurrency, wrapper, monkeypatch):
    monkeypatch.setattr(config, "MAX_NUM_RUNNING_ASYNC_MAP_FUNCTIONS_IN_PARALLEL", max_concurrency)

    def build():
        if use_arrow:
            dataset = Dataset.from_dict({"id": list(range(30))}).to_iterable_dataset(num_shards=3)
        else:
            dataset = IterableDataset(ExamplesIterable(generate_examples_fn, {"n": 30}))
        return dataset.map(
            wrapper(lambda example, indices: {"index": indices}),
            with_indices=True,
            batched=batched,
            batch_size=7,
        )

    expected = list(build())
    dataset = build()
    actual = []
    for consume in [2, 3, 7]:
        iterator = iter(dataset)
        actual.extend(islice(iterator, consume))
        state = pickle.loads(pickle.dumps(dataset.state_dict()))
        dataset = build()
        dataset.load_state_dict(state)
    actual.extend(dataset)
    assert actual == expected


@pytest.mark.parametrize("batch_size", [2, 3, 4])
@pytest.mark.parametrize("checkpoint_interval", [1, 2, 3])
def test_map_resume_multiple_times_from_parquet(tmp_path, batch_size, checkpoint_interval):
    path = tmp_path / "multiple_row_groups.parquet"
    schema = pa.schema([("id", pa.int64())])
    offset = 0
    with pq.ParquetWriter(path, schema) as writer:
        for group_size in [2, 3, 4, 1]:
            writer.write_table(pa.table({"id": range(offset, offset + group_size)}, schema=schema))
            offset += group_size

    def build():
        dataset = load_dataset("parquet", data_files=str(path), split="train", streaming=True)
        return dataset.map(lambda batch: batch, batched=True, batch_size=batch_size)

    expected = [{"id": i} for i in range(offset)]
    dataset = build()
    actual = []
    for _ in range(0, len(expected), checkpoint_interval):
        actual.extend(islice(iter(dataset), checkpoint_interval))
        state = json.loads(json.dumps(dataset.state_dict()))
        dataset = build()
        dataset.load_state_dict(state)
    actual.extend(islice(dataset, len(expected) + 1))
    assert actual == expected


def test_filter_async():
    dset = Dataset.from_dict({"x": range(100)}).to_iterable_dataset()

    async def f(example):
        await asyncio.sleep(0.1)
        return example["x"] == 42

    _start = time.time()
    out = dset.filter(f)
    assert time.time() - _start < 2.0
    assert len(list(out)) == 1

    async def f(batch):
        await asyncio.sleep(0.1)
        return [x == 42 for x in batch["x"]]

    _start = time.time()
    out = dset.filter(f, batched=True)
    assert time.time() - _start < 2.0
    assert len(list(out)) == 1


def test_skip_examples_iterable():
    total, count = 10, 2
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": total})
    skip_ex_iterable = SkipExamplesIterable(base_ex_iterable, n=count)
    expected = list(generate_examples_fn(n=total))[count:]
    assert list(skip_ex_iterable) == expected
    with pytest.raises(DataSourcesShufflingDisallowed):
        skip_ex_iterable.shuffle_data_sources(np.random.default_rng(42))
    assert_load_state_dict_resumes_iteration(skip_ex_iterable)


def test_take_examples_iterable():
    total, count = 10, 2
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": total})
    take_ex_iterable = TakeExamplesIterable(base_ex_iterable, n=count)
    expected = list(generate_examples_fn(n=total))[:count]
    assert list(take_ex_iterable) == expected
    with pytest.raises(DataSourcesShufflingDisallowed):
        take_ex_iterable.shuffle_data_sources(np.random.default_rng(42))
    assert_load_state_dict_resumes_iteration(take_ex_iterable)


@pytest.mark.parametrize("num_sources, num_shards", [(1, 2), (2, 3), (3, 3)])
@pytest.mark.parametrize("contiguous", [False, True])
@pytest.mark.parametrize("ex_iterable_cls", [SkipExamplesIterable, TakeExamplesIterable])
def test_skip_and_take_examples_iterable_with_more_shards_than_sources(
    ex_iterable_cls, contiguous, num_sources, num_shards
):
    n_per_source, count = 10, 4
    filepaths = [f"{i}.txt" for i in range(num_sources)]
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"filepaths": filepaths, "n": n_per_source})
    ex_iterable = ex_iterable_cls(base_ex_iterable, n=count)
    # like a DataLoader worker, a shard index without any data source is not iterated
    num_examples = sum(
        len(list(ex_iterable.shard_data_sources(num_shards, index, contiguous=contiguous)))
        for index in range(num_shards)
        if ex_iterable.split_shard_indices_by_worker(num_shards, index, contiguous=contiguous)
    )
    total = n_per_source * num_sources
    assert num_examples == (count if ex_iterable_cls is TakeExamplesIterable else total - count)


def test_step_examples_iterable():
    total, step, offset = 10, 2, 1
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": total})
    step_ex_iterable = StepExamplesIterable(base_ex_iterable, step=step, offset=offset)
    expected = list(generate_examples_fn(n=total))[offset::step]
    assert list(step_ex_iterable) == expected
    assert_load_state_dict_resumes_iteration(step_ex_iterable)


@pytest.mark.parametrize("count", [2, DEFAULT_BATCH_SIZE, DEFAULT_BATCH_SIZE + 2, DEFAULT_BATCH_SIZE * 3])
def test_skip_arrow_examples_iterable(count):
    total = 10
    base_ex_iterable = ArrowExamplesIterable(generate_tables_fn, {"n": total})
    skip_ex_iterable = SkipExamplesIterable(base_ex_iterable, n=count)
    expected = [x for _, pa_table in generate_tables_fn(n=total) for x in pa_table.to_pylist()][count:]
    assert [example for _, example in skip_ex_iterable] == expected
    assert [example for _, pa_table in skip_ex_iterable.iter_arrow() for example in pa_table.to_pylist()] == expected
    with pytest.raises(DataSourcesShufflingDisallowed):
        skip_ex_iterable.shuffle_data_sources(np.random.default_rng(42))
    assert_load_state_dict_resumes_iteration(skip_ex_iterable)
    assert_load_state_dict_resumes_arrow_iteration(skip_ex_iterable)


def test_take_arrow_examples_iterable():
    total, count = 10, 2
    base_ex_iterable = ArrowExamplesIterable(generate_tables_fn, {"n": total})
    take_ex_iterable = TakeExamplesIterable(base_ex_iterable, n=count)
    expected = [x for _, pa_table in generate_tables_fn(n=total) for x in pa_table.to_pylist()][:count]
    assert [example for _, example in take_ex_iterable] == expected
    with pytest.raises(DataSourcesShufflingDisallowed):
        take_ex_iterable.shuffle_data_sources(np.random.default_rng(42))
    assert_load_state_dict_resumes_iteration(take_ex_iterable)


def test_step_arrow_examples_iterable():
    total, step, offset = 10, 2, 1
    base_ex_iterable = ArrowExamplesIterable(generate_tables_fn, {"n": total})
    step_ex_iterable = StepExamplesIterable(base_ex_iterable, step=step, offset=offset)
    expected = [x for _, pa_table in generate_tables_fn(n=total) for x in pa_table.to_pylist()][offset::step]
    assert [example for _, example in step_ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(step_ex_iterable)


@pytest.mark.parametrize(
    "n, num_times",
    [
        (3, None),
        (3, 3),
        (3, 0),
    ],
)
def test_repeat_examples_iterable(n, num_times):
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": n})
    ex_iterable = RepeatExamplesIterable(base_ex_iterable, num_times=num_times)
    all_examples = [x for _, x in generate_examples_fn(n=n)]
    if num_times is not None:
        expected = all_examples * max(num_times, 0)
        assert [x for _, x in ex_iterable] == expected
    else:
        max_iters = 135
        iterator = iter(ex_iterable)
        for i in range(max_iters):
            assert next(iterator)[1] == all_examples[i % len(all_examples)], f"iteration {i} failed,"


@pytest.mark.parametrize("num_times", [2, 0])
def test_repeat_examples_iterable_arrow(num_times):
    base_ex_iterable = ArrowExamplesIterable(generate_tables_fn, {"n": 10})
    ex_iterable = RepeatExamplesIterable(base_ex_iterable, num_times=num_times)
    assert ex_iterable.iter_arrow is not None
    assert ex_iterable.is_typed == base_ex_iterable.is_typed
    assert ex_iterable.features == base_ex_iterable.features
    expected = sum([pa_table.to_pylist() for _, pa_table in generate_tables_fn(n=10)], []) * num_times
    assert [example for _, pa_table in ex_iterable.iter_arrow() for example in pa_table.to_pylist()] == expected
    assert [example for _, example in ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(ex_iterable)
    assert_load_state_dict_resumes_arrow_iteration(ex_iterable)


def test_repeat_examples_iterable_without_arrow_stays_without_arrow():
    base_ex_iterable = ExamplesIterable(generate_examples_fn, {"n": 3})
    ex_iterable = RepeatExamplesIterable(base_ex_iterable, num_times=2)
    assert ex_iterable.iter_arrow is None


@pytest.mark.parametrize("source_kind", ["examples", "arrow", "empty_arrow_table"])
@pytest.mark.parametrize("with_state", [False, True])
def test_repeat_empty_examples_iterable(source_kind, with_state):
    starts = 0

    def generate_empty():
        nonlocal starts
        starts += 1
        if starts > 2:
            pytest.fail("An empty input was restarted indefinitely")
        if source_kind == "empty_arrow_table":
            yield "empty", pa.table({"id": pa.array([], type=pa.int64())})

    base_cls = ExamplesIterable if source_kind == "examples" else ArrowExamplesIterable
    ex_iterable = RepeatExamplesIterable(base_cls(generate_empty, {}), num_times=None)
    if with_state:
        ex_iterable._init_state_dict()
    if source_kind == "examples":
        assert list(ex_iterable) == []
    else:
        assert [row for _, table in ex_iterable.iter_arrow() for row in table.to_pylist()] == []


@pytest.mark.parametrize("source_kind", ["examples", "arrow"])
@pytest.mark.parametrize("consume", [1, 3, 4, 6])
def test_repeat_forever_resumes_at_repetition_boundary(source_kind, consume):
    def generate():
        for i in range(3):
            yield {"id": i}

    if source_kind == "examples":
        base = IterableDataset.from_generator(generate)
    else:
        base = Dataset.from_dict({"id": list(range(3))}).to_iterable_dataset().with_format("arrow")

    def take_ids(iterator, n):
        return [row["id"][0].as_py() if isinstance(row, pa.Table) else row["id"] for row in islice(iterator, n)]

    ds = base.repeat(None)
    iterator = iter(ds)
    assert take_ids(iterator, consume) == [i % 3 for i in range(consume)]
    state = ds.state_dict()
    resumed = base.repeat(None)
    resumed.load_state_dict(state)
    assert take_ids(resumed, 8) == [i % 3 for i in range(consume, consume + 8)]


@pytest.mark.parametrize("num_times", [None, 2, 3])
def test_repeat_dynamic_empty_first_iteration(num_times):
    starts = 0

    def generate():
        nonlocal starts
        starts += 1
        if starts > 1:
            yield 0, {"id": starts}

    ex_iterable = RepeatExamplesIterable(ExamplesIterable(generate, {}), num_times=num_times)
    if num_times is None:
        assert [row for _, row in islice(ex_iterable, 3)] == [{"id": i} for i in range(2, 5)]
    else:
        assert [row for _, row in ex_iterable] == [{"id": i} for i in range(2, num_times + 1)]


@pytest.mark.parametrize("format_type", [None, "arrow"])
@pytest.mark.parametrize("rank", [0, 1])
def test_iterable_dataset_repeat_filtered_empty_rank(format_type, rank):
    calls = 0

    def keep_second_shard(batch):
        nonlocal calls
        calls += 1
        if calls > 4:
            pytest.fail("An empty rank was restarted indefinitely")
        if isinstance(batch, pa.Table):
            return batch.filter(pc.greater_equal(batch["id"], 3))
        return [i >= 3 for i in batch["id"]]

    base = Dataset.from_dict({"id": list(range(6))}).to_iterable_dataset(num_shards=2)
    ds = split_dataset_by_node(base, rank=rank, world_size=2).with_format(format_type)
    transform = ds.map if format_type == "arrow" else ds.filter
    ds = transform(keep_second_shard, batched=True, batch_size=3).repeat(None).take(4)
    if format_type == "arrow":
        rows = [row for table in ds for row in table.to_pylist()]
    else:
        rows = list(ds)
    assert rows == ([] if rank == 0 else [{"id": i} for i in [3, 4, 5, 3]])


def test_vertically_concatenated_examples_iterable():
    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"label": 10})
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {"label": 5})
    concatenated_ex_iterable = VerticallyConcatenatedMultiSourcesExamplesIterable([ex_iterable1, ex_iterable2])
    expected = [x for _, x in ex_iterable1] + [x for _, x in ex_iterable2]
    assert [x for _, x in concatenated_ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(concatenated_ex_iterable)


def test_vertically_concatenated_examples_iterable_with_different_columns():
    # having different columns is supported
    # Though iterable datasets fill the missing data with nulls
    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"label": 10})
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {})
    concatenated_ex_iterable = VerticallyConcatenatedMultiSourcesExamplesIterable([ex_iterable1, ex_iterable2])
    expected = [x for _, x in ex_iterable1] + [x for _, x in ex_iterable2]
    assert [x for _, x in concatenated_ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(concatenated_ex_iterable)


def test_vertically_concatenated_examples_iterable_shuffle_data_sources():
    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"label": 10})
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {"label": 5})
    concatenated_ex_iterable = VerticallyConcatenatedMultiSourcesExamplesIterable([ex_iterable1, ex_iterable2])
    rng = np.random.default_rng(42)
    shuffled_ex_iterable = concatenated_ex_iterable.shuffle_data_sources(rng)
    # make sure the list of examples iterables is shuffled, and each examples iterable is shuffled
    expected = [x for _, x in ex_iterable2.shuffle_data_sources(rng)] + [
        x for _, x in ex_iterable1.shuffle_data_sources(rng)
    ]
    assert [x for _, x in shuffled_ex_iterable] == expected
    assert_load_state_dict_resumes_iteration(shuffled_ex_iterable)


def test_horizontally_concatenated_examples_iterable():
    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"label1": 10})
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {"label2": 5})
    concatenated_ex_iterable = HorizontallyConcatenatedMultiSourcesExamplesIterable([ex_iterable1, ex_iterable2])
    with pytest.raises(ValueError):  # column "id" is duplicated -> raise an error
        list(concatenated_ex_iterable)
    ex_iterable2 = MappedExamplesIterable(ex_iterable2, lambda x: x, remove_columns=["id"])
    concatenated_ex_iterable = HorizontallyConcatenatedMultiSourcesExamplesIterable([ex_iterable1, ex_iterable2])
    expected = [{**x, **y} for (_, x), (_, y) in zip(ex_iterable1, ex_iterable2)]
    assert [x for _, x in concatenated_ex_iterable] == expected
    assert concatenated_ex_iterable.shuffle_data_sources(np.random.default_rng(42)) is concatenated_ex_iterable, (
        "horizontally concatenated examples makes the shards order fixed"
    )
    assert_load_state_dict_resumes_iteration(concatenated_ex_iterable)


@pytest.mark.parametrize(
    "ex_iterable",
    [
        ExamplesIterable(generate_examples_fn, {}),
        SelectColumnsIterable(ExamplesIterable(generate_examples_fn, {}), ["id"]),
        StepExamplesIterable(ExamplesIterable(generate_examples_fn, {}), 2, 0),
        CyclingMultiSourcesExamplesIterable([ExamplesIterable(generate_examples_fn, {})]),
        VerticallyConcatenatedMultiSourcesExamplesIterable([ExamplesIterable(generate_examples_fn, {})]),
        HorizontallyConcatenatedMultiSourcesExamplesIterable([ExamplesIterable(generate_examples_fn, {})]),
        RandomlyCyclingMultiSourcesExamplesIterable(
            [ExamplesIterable(generate_examples_fn, {})], np.random.default_rng(42)
        ),
        MappedExamplesIterable(ExamplesIterable(generate_examples_fn, {}), lambda x: x),
        MappedExamplesIterable(ArrowExamplesIterable(generate_tables_fn, {}), lambda x: x),
        FilteredExamplesIterable(ExamplesIterable(generate_examples_fn, {}), lambda x: True),
        FilteredExamplesIterable(ArrowExamplesIterable(generate_tables_fn, {}), lambda x: True),
        BufferShuffledExamplesIterable(ExamplesIterable(generate_examples_fn, {}), 10, np.random.default_rng(42)),
        SkipExamplesIterable(ExamplesIterable(generate_examples_fn, {}), 10),
        TakeExamplesIterable(ExamplesIterable(generate_examples_fn, {}), 10),
        FormattedExamplesIterable(
            ExamplesIterable(generate_examples_fn, {}), None, Features({"id": Value("int32")}), token_per_repo_id={}
        ),
    ],
)
def test_no_iter_arrow(ex_iterable: _BaseExamplesIterable):
    assert ex_iterable.iter_arrow is None
    if not isinstance(ex_iterable, BufferShuffledExamplesIterable):
        # the content of the shuffle buffer is not saved: resuming loses or repeats a few examples (see
        # `test_buffer_shuffled_examples_iterable_resumes_with_warmup`)
        assert_load_state_dict_resumes_iteration(ex_iterable)


@pytest.mark.parametrize(
    "ex_iterable",
    [
        ArrowExamplesIterable(generate_tables_fn, {}),
        SelectColumnsIterable(ArrowExamplesIterable(generate_tables_fn, {}), ["id"]),
        StepExamplesIterable(ArrowExamplesIterable(generate_tables_fn, {}), 2, 0),
        # CyclingMultiSourcesExamplesIterable([ArrowExamplesIterable(generate_tables_fn, {})]),  # not implemented
        VerticallyConcatenatedMultiSourcesExamplesIterable([ArrowExamplesIterable(generate_tables_fn, {})]),
        HorizontallyConcatenatedMultiSourcesExamplesIterable([ArrowExamplesIterable(generate_tables_fn, {})]),
        # RandomlyCyclingMultiSourcesExamplesIterable([ArrowExamplesIterable(generate_tables_fn, {})], np.random.default_rng(42)),  # not implemented
        MappedExamplesIterable(
            RebatchedArrowExamplesIterable(
                ExamplesIterable(generate_examples_fn, {}), batch_size=1, force_convert_to_arrow=True
            ),
            lambda t: t,
            formatting=FormattingConfig(format_type="arrow"),
        ),
        MappedExamplesIterable(
            RebatchedArrowExamplesIterable(ArrowExamplesIterable(generate_tables_fn, {}), batch_size=1),
            lambda t: t,
            formatting=FormattingConfig(format_type="arrow"),
        ),
        FilteredExamplesIterable(
            RebatchedArrowExamplesIterable(
                ExamplesIterable(generate_examples_fn, {}), batch_size=1, force_convert_to_arrow=True
            ),
            lambda t: True,
            formatting=FormattingConfig(format_type="arrow"),
        ),
        FilteredExamplesIterable(
            RebatchedArrowExamplesIterable(
                ArrowExamplesIterable(generate_tables_fn, {}), batch_size=1, force_convert_to_arrow=True
            ),
            lambda t: True,
            formatting=FormattingConfig(format_type="arrow"),
        ),
        # BufferShuffledExamplesIterable(ArrowExamplesIterable(generate_tables_fn, {}), 10, np.random.default_rng(42)),  # resuming is not exact, see `test_buffer_shuffled_examples_iterable_resumes_with_warmup`
        SkipExamplesIterable(ArrowExamplesIterable(generate_tables_fn, {}), 10),
        TakeExamplesIterable(ArrowExamplesIterable(generate_tables_fn, {}), 10),
        FormattedExamplesIterable(
            ArrowExamplesIterable(generate_tables_fn, {}), None, Features({"id": Value("int32")}), token_per_repo_id={}
        ),
    ],
)
def test_iter_arrow(ex_iterable: _BaseExamplesIterable):
    assert ex_iterable.iter_arrow is not None
    key, pa_table = next(ex_iterable.iter_arrow())
    assert isinstance(pa_table, pa.Table)
    assert_load_state_dict_resumes_arrow_iteration(ex_iterable)


############################
#
#   IterableDataset tests
#
############################


def test_iterable_dataset():
    dataset = IterableDataset(ExamplesIterable(generate_examples_fn, {}))
    expected = [x for _, x in generate_examples_fn()]
    assert next(iter(dataset)) == expected[0]
    assert list(dataset) == expected


@pytest.mark.parametrize(
    "source_shards, num_shards, num_proc, expected_lengths",
    [
        (1, 3, None, [4, 3, 3]),
        (3, 7, None, [2, 1, 1, 2, 1, 2, 1]),
        (1, 3, 2, [4, 3, 3]),
        (3, 7, 2, [2, 1, 1, 2, 1, 2, 1]),
        (4, 8, 2, [2, 1, 2, 1, 1, 1, 1, 1]),
        (2, 7, None, [2, 1, 1, 1, 2, 2, 1]),
        (2, 7, 2, [2, 1, 1, 1, 2, 2, 1]),
        (1, 12, None, [1] * 10 + [0, 0]),
        (4, 4, None, [3, 3, 2, 2]),
        (4, 2, 2, [6, 4]),
    ],
)
def test_iterable_dataset_push_to_hub_more_shards_than_source(
    offline_parquet_uploads, source_shards, num_shards, num_proc, expected_lengths
):
    dataset = Dataset.from_dict({"id": list(range(10))}).to_iterable_dataset(num_shards=source_shards)
    _, paths, features, split_info, _ = push_parquet_shards_offline(dataset, num_shards=num_shards, num_proc=num_proc)
    files = sorted(offline_parquet_uploads.glob("*.parquet"))
    assert [file.name for file in files] == [f"train-{i:05d}-of-{num_shards:05d}.parquet" for i in range(num_shards)]
    assert sorted(paths) == [f"data/{file.name}" for file in files]
    tables = [pq.read_table(file) for file in files]
    assert [len(table) for table in tables] == expected_lengths
    assert sorted(pa.concat_tables(tables)["id"].to_pylist()) == list(range(10))
    assert all(Features.from_arrow_schema(table.schema) == features for table in tables)
    assert split_info.num_examples == 10


def test_iterable_dataset_push_to_hub_more_shards_round_robin(offline_parquet_uploads):
    # Each input shard is spread over its own consecutive output shards, one example at a time.
    dataset = Dataset.from_dict({"id": list(range(10))}).to_iterable_dataset(num_shards=2)
    push_parquet_shards_offline(dataset, num_shards=5)
    files = sorted(offline_parquet_uploads.glob("*.parquet"))
    assert [pq.read_table(file)["id"].to_pylist() for file in files] == [[0, 3], [1, 4], [2], [5, 7, 9], [6, 8]]


def test_iterable_dataset_push_to_hub_more_shards_across_batches(offline_parquet_uploads):
    # The round robin continues across Arrow batches instead of restarting at every batch.
    dataset = Dataset.from_dict({"id": list(range(2503))}).to_iterable_dataset(num_shards=1)
    push_parquet_shards_offline(dataset, num_shards=3)
    files = sorted(offline_parquet_uploads.glob("*.parquet"))
    rows = [pq.read_table(file)["id"].to_pylist() for file in files]
    assert rows == [list(range(i, 2503, 3)) for i in range(3)]


@pytest.mark.parametrize("embed_external_files", [False, True])
def test_iterable_dataset_push_to_hub_more_shards_with_images(
    offline_parquet_uploads, image_file, embed_external_files
):
    image_path = str(Path(image_file).resolve())
    dataset = Dataset.from_dict({"image": [image_path] * 3}).cast_column("image", Image()).to_iterable_dataset()
    push_parquet_shards_offline(dataset, num_shards=3, embed_external_files=embed_external_files)
    files = sorted(offline_parquet_uploads.glob("*.parquet"))
    images = [pq.read_table(file)["image"].to_pylist()[0] for file in files]
    assert len(images) == 3
    if embed_external_files:
        assert all(image["bytes"] == Path(image_path).read_bytes() for image in images)
    else:
        assert all(image["bytes"] is None and image["path"] == image_path for image in images)


def test_iterable_dataset_push_to_hub_max_shard_size_and_num_shards_are_mutually_exclusive():
    dataset = IterableDataset.from_generator(lambda: iter([{"id": 0}]))
    with pytest.raises(ValueError, match="either max_shard_size or num_shards"):
        dataset.push_to_hub("user/dataset", max_shard_size="1MB", num_shards=2)


def test_iterable_dataset_push_to_hub_single_shard_disables_multiprocessing():
    dataset = IterableDataset.from_generator(lambda: iter([{"id": 0}]))
    mock_context = MagicMock()
    mock_pool = MagicMock()
    mock_pool_cls = MagicMock(return_value=mock_pool)
    mock_context.Pool = mock_pool_cls
    with (
        patch("multiprocess.get_context", return_value=mock_context),
        patch.object(
            IterableDataset,
            "_push_parquet_shards_to_hub_single",
            return_value=iter([(0, True, ([], [], Features(), 0, 1))]),
        ),
    ):
        additions, new_parquet_paths, features, spit_info, uploaded_size = dataset._push_parquet_shards_to_hub(
            resolved_output_path=HfFileSystemResolvedRepositoryPath(
                repo_type="dataset", repo_id="user/dataset", revision="main", path_in_repo=""
            ),
            data_dir="data",
            split="train",
            token=None,
            create_pr=False,
            max_shard_size=None,
            num_shards=1,
            embed_external_files=False,
            num_proc=4,
        )
    mock_pool.assert_not_called()
    assert additions == []
    assert new_parquet_paths == []
    assert features == Features()
    assert spit_info.name == "train"
    assert spit_info.num_bytes == 0
    assert spit_info.num_examples == 1
    assert uploaded_size == 0


def test_iterable_dataset_push_to_hub_unknown_features():
    # Regression test: pushing an IterableDataset with unknown features (e.g. from a generator,
    # or streamed CSV/JSON files without declared features) used to fail with
    # "AttributeError: 'NoneType' object has no attribute 'items'" when embed_external_files=True (default).
    dataset = IterableDataset.from_generator(lambda: iter([{"id": 0}]))
    assert dataset.features is None

    captured_features = {}

    def mock_push_single(**kwargs):
        captured_features["value"] = kwargs["self"].features
        return iter([(0, True, ([], [], kwargs["self"].features, 0, 1))])

    with patch.object(IterableDataset, "_push_parquet_shards_to_hub_single", side_effect=mock_push_single):
        additions, new_parquet_paths, features, split_info, uploaded_size = dataset._push_parquet_shards_to_hub(
            resolved_output_path=HfFileSystemResolvedRepositoryPath(
                repo_type="dataset", repo_id="user/dataset", revision="main", path_in_repo=""
            ),
            data_dir="data",
            split="train",
            token=None,
            create_pr=False,
            max_shard_size=None,
            num_shards=1,
            embed_external_files=True,
            num_proc=None,
        )

    assert captured_features["value"] == Features({"id": Value("int64")})
    assert features == Features({"id": Value("int64")})
    assert split_info.num_examples == 1


def test_iterable_dataset_push_to_hub_unknown_features_streaming_csv(tmp_path):
    # Same regression test for the reported scenario: load_dataset(..., streaming=True) on CSV files
    csv_path = tmp_path / "data.csv"
    csv_path.write_text("name,age\nalice,30\nbob,25\n")
    dataset = load_dataset("csv", data_files=str(csv_path), split="train", streaming=True)
    assert dataset.features is None

    captured_features = {}

    def mock_push_single(**kwargs):
        captured_features["value"] = kwargs["self"].features
        return iter([(0, True, ([], [], kwargs["self"].features, 0, 2))])

    with patch.object(IterableDataset, "_push_parquet_shards_to_hub_single", side_effect=mock_push_single):
        dataset._push_parquet_shards_to_hub(
            resolved_output_path=HfFileSystemResolvedRepositoryPath(
                repo_type="dataset", repo_id="user/dataset", revision="main", path_in_repo=""
            ),
            data_dir="data",
            split="train",
            token=None,
            create_pr=False,
            max_shard_size=None,
            num_shards=1,
            embed_external_files=True,
            num_proc=None,
        )

    assert captured_features["value"] == Features({"name": Value("string"), "age": Value("int64")})


def test_iterable_dataset_push_to_hub_default_num_shards_uses_dataset_num_shards():
    def gen(shard_names):
        for shard_name in shard_names:
            yield {"shard_name": shard_name}

    dataset = IterableDataset.from_generator(gen, gen_kwargs={"shard_names": ["train-0", "train-1", "train-2"]})
    captured_num_shards = {}

    def mock_push_single(**kwargs):
        captured_num_shards["value"] = kwargs["num_shards"]
        return iter([(0, True, ([], [], Features(), 0, 0))])

    with patch.object(IterableDataset, "_push_parquet_shards_to_hub_single", side_effect=mock_push_single):
        dataset._push_parquet_shards_to_hub(
            resolved_output_path=HfFileSystemResolvedRepositoryPath(
                repo_type="dataset", repo_id="user/dataset", revision="main", path_in_repo=""
            ),
            data_dir="data",
            split="train",
            token=None,
            create_pr=False,
            max_shard_size=None,
            num_shards=None,
            embed_external_files=False,
            num_proc=None,
        )

    assert captured_num_shards["value"] == dataset.num_shards


def test_iterable_dataset_push_to_hub_max_shard_size_computes_num_shards_from_estimated_size():
    dataset = Dataset.from_dict({"id": list(range(16)), "text": ["value"] * 16}).to_iterable_dataset()
    estimated_nbytes = sum(
        table.nbytes for table in dataset.with_format("arrow").iter(batch_size=config.DEFAULT_MAX_BATCH_SIZE)
    )
    max_shard_size = max(1, estimated_nbytes // 2)
    expected_num_shards = max(int(estimated_nbytes / max_shard_size) + 1, 1)
    captured_num_shards = {}

    def mock_push_single(**kwargs):
        captured_num_shards["value"] = kwargs["num_shards"]
        return iter([(0, True, ([], [], Features(), 0, 0))])

    with patch.object(IterableDataset, "_push_parquet_shards_to_hub_single", side_effect=mock_push_single):
        dataset._push_parquet_shards_to_hub(
            resolved_output_path=HfFileSystemResolvedRepositoryPath(
                repo_type="dataset", repo_id="user/dataset", revision="main", path_in_repo=""
            ),
            data_dir="data",
            split="train",
            token=None,
            create_pr=False,
            max_shard_size=max_shard_size,
            num_shards=None,
            embed_external_files=False,
            num_proc=None,
        )

    assert captured_num_shards["value"] == expected_num_shards


def test_iterable_dataset_push_to_hub_max_shard_size_respects_num_proc_floor():
    dataset = IterableDataset.from_generator(
        lambda shard_names: ({"shard_name": shard_name} for shard_name in shard_names),
        gen_kwargs={"shard_names": ["train-0", "train-1", "train-2"]},
    )
    estimated_nbytes = sum(
        table.nbytes for table in dataset.with_format("arrow").iter(batch_size=config.DEFAULT_MAX_BATCH_SIZE)
    )
    requested_num_proc = dataset.num_shards
    max_shard_size = max(estimated_nbytes * 2, 1)
    expected_num_shards = max(int(estimated_nbytes / max_shard_size) + 1, requested_num_proc)

    with (
        patch(
            "datasets.iterable_dataset.iflatmap_unordered",
            return_value=iter([(0, True, ([], [], Features(), 0, 0))]),
        ) as mock_iflatmap_unordered,
    ):
        dataset._push_parquet_shards_to_hub(
            resolved_output_path=HfFileSystemResolvedRepositoryPath(
                repo_id="user/dataset", path_in_repo="", revision="main", repo_type="dataset"
            ),
            data_dir="data",
            split="train",
            token=None,
            create_pr=False,
            max_shard_size=max_shard_size,
            num_shards=None,
            embed_external_files=False,
            num_proc=requested_num_proc,
        )

    kwargs_iterable = mock_iflatmap_unordered.call_args.kwargs["kwargs_iterable"]
    assert len(kwargs_iterable) == requested_num_proc
    assert {job_kwargs["num_shards"] for job_kwargs in kwargs_iterable} == {expected_num_shards}


def test_iterable_dataset_from_generator():
    data = [
        {"col_1": "0", "col_2": 0, "col_3": 0.0},
        {"col_1": "1", "col_2": 1, "col_3": 1.0},
        {"col_1": "2", "col_2": 2, "col_3": 2.0},
        {"col_1": "3", "col_2": 3, "col_3": 3.0},
    ]

    def gen():
        yield from data

    dataset = IterableDataset.from_generator(gen)
    assert isinstance(dataset, IterableDataset)
    assert list(dataset) == data


def test_iterable_dataset_from_generator_with_shards():
    def gen(shard_names):
        for shard_name in shard_names:
            for i in range(10):
                yield {"shard_name": shard_name, "i": i}

    shard_names = [f"data{shard_idx}.txt" for shard_idx in range(4)]
    dataset = IterableDataset.from_generator(gen, gen_kwargs={"shard_names": shard_names})
    assert isinstance(dataset, IterableDataset)
    assert dataset.num_shards == len(shard_names)


def test_iterable_dataset_to_pandas_preserves_declared_features():
    features = Features({"col": Value("int32")})
    dataset = Dataset.from_dict({"col": [0, None]}, features=features).to_iterable_dataset()

    df = dataset.to_pandas()
    assert list(df.columns) == ["col"]
    assert df["col"].iloc[0] == 0
    assert pd.isna(df["col"].iloc[1])

    batches = list(dataset.to_pandas(batch_size=1, batched=True))
    assert len(batches) == 2
    assert batches[0]["col"].iloc[0] == 0
    assert pd.isna(batches[1]["col"].iloc[0])


def test_iterable_dataset_to_pandas_casts_when_schema_mismatch():
    from datasets.table import cast_table_to_features as original_cast_table_to_features

    features = Features({"col": Value("int32")})
    dataset = IterableDataset(
        ExamplesIterable(lambda: iter([("0", {"col": 0}), ("1", {"col": 1})]), {}),
        info=DatasetInfo(features=features),
    )

    with patch(
        "datasets.iterable_dataset.cast_table_to_features",
        wraps=original_cast_table_to_features,
    ) as mock_cast:
        df = dataset.to_pandas()
        batches = list(dataset.to_pandas(batch_size=1, batched=True))

    assert mock_cast.call_count >= 1
    assert list(df.columns) == ["col"]
    assert df["col"].iloc[0] == 0
    assert len(batches) == 2


def test_iterable_dataset_to_dict():
    dataset = Dataset.from_dict({"col": [0, 1, 2]}).to_iterable_dataset()

    result = dataset.to_dict()
    assert isinstance(result, dict)
    assert result == {"col": [0, 1, 2]}

    batches = list(dataset.to_dict(batch_size=2, batched=True))
    assert batches == [{"col": [0, 1]}, {"col": [2]}]


@require_polars
def test_iterable_dataset_to_polars():
    import polars as pl

    dataset = Dataset.from_dict({"col": [0, 1, 2]}).to_iterable_dataset()

    df = dataset.to_polars()
    assert isinstance(df, pl.DataFrame)
    assert df["col"].to_list() == [0, 1, 2]

    batches = list(dataset.to_polars(batch_size=2, batched=True))
    assert [batch["col"].to_list() for batch in batches] == [[0, 1], [2]]


def test_iterable_dataset_to_dict_batched_is_lazy():
    consumed = []

    def gen():
        for i in range(3):
            consumed.append(i)
            yield {"col": i}

    dataset = IterableDataset.from_generator(gen)
    batches = dataset.to_dict(batch_size=2, batched=True)

    assert consumed == []
    assert next(batches) == {"col": [0, 1]}
    assert consumed == [0, 1]


@require_polars
def test_iterable_dataset_to_polars_forwards_kwargs():
    import polars as pl

    dataset = Dataset.from_dict({"col": [0, 1, 2]}).to_iterable_dataset()

    df = dataset.to_polars(schema_overrides={"col": pl.Int16})
    assert df.schema["col"] == pl.Int16

    batches = list(dataset.to_polars(batch_size=2, batched=True, schema_overrides={"col": pl.Int16}))
    assert all(batch.schema["col"] == pl.Int16 for batch in batches)


def test_iterable_dataset_arrow_c_stream():
    # Typed IterableDataset is lazy until the consumer pulls batches
    typed_calls = 0

    def typed_gen():
        nonlocal typed_calls
        typed_calls += 1
        for i in range(5):
            yield {"text": f"s{i}", "label": i}

    typed_ds = IterableDataset.from_generator(
        typed_gen,
        features=Features({"text": Value("string"), "label": Value("int32")}),
    )
    reader = pa.RecordBatchReader.from_stream(typed_ds)
    assert typed_calls == 0
    table = reader.read_all()
    assert typed_calls == 1
    assert table.schema.field("label").type == pa.int32()
    assert table.to_pydict() == {"text": ["s0", "s1", "s2", "s3", "s4"], "label": [0, 1, 2, 3, 4]}

    # Untyped IterableDataset infers features in a single pass without restarting the generator
    untyped_calls = 0

    def untyped_gen():
        nonlocal untyped_calls
        untyped_calls += 1
        for i in range(5):
            yield {"a": i, "b": f"v{i}"}

    untyped_ds = IterableDataset.from_generator(untyped_gen)
    with patch("datasets.config.DEFAULT_MAX_BATCH_SIZE", 2):
        untyped_table = pa.table(untyped_ds)
    assert untyped_calls == 1
    assert untyped_table.to_pydict() == {"a": [0, 1, 2, 3, 4], "b": ["v0", "v1", "v2", "v3", "v4"]}

    # Empty untyped and typed IterableDatasets
    empty_untyped = pa.table(IterableDataset.from_generator(lambda: iter([])))
    assert empty_untyped.num_rows == 0
    assert empty_untyped.num_columns == 0

    empty_typed = pa.table(IterableDataset.from_generator(lambda: iter([]), features=Features({"x": Value("int64")})))
    assert empty_typed.num_rows == 0
    assert empty_typed.schema.names == ["x"]

    # Filter dropping initial batches, map, take, and non-arrow formatting preservation
    filtered = untyped_ds.filter(lambda x: x["a"] >= 3)
    with patch("datasets.config.DEFAULT_MAX_BATCH_SIZE", 2):
        assert pa.table(filtered).to_pydict() == {"a": [3, 4], "b": ["v3", "v4"]}

    formatted = Dataset.from_dict({"x": [1, 2, 3]}).to_iterable_dataset().with_format("numpy")
    assert pa.table(formatted).to_pydict() == {"x": [1, 2, 3]}
    assert formatted._formatting.format_type == "numpy"

    # requested_schema casting via Arrow PyCapsule interface
    requested = pa.schema([("text", pa.string()), ("label", pa.int64())])
    casted = pa.RecordBatchReader.from_stream(typed_ds, schema=requested).read_all()
    assert casted.schema.field("label").type == pa.int64()
    assert casted.to_pydict() == {"text": ["s0", "s1", "s2", "s3", "s4"], "label": [0, 1, 2, 3, 4]}


def test_iterable_dataset_arrow_c_stream_casts_schema_mismatch():
    features = Features({"col": Value("int32")})
    dataset = IterableDataset(
        ExamplesIterable(lambda: iter([("0", {"col": 0}), ("1", {"col": 1})]), {}),
        info=DatasetInfo(features=features),
    )
    with patch("datasets.config.DEFAULT_MAX_BATCH_SIZE", 1):
        table = pa.table(dataset)
    assert table.schema.field("col").type == pa.int32()
    assert table.to_pydict() == {"col": [0, 1]}

    # Typed ex_iterable with info.features=None resolves features without eager reads
    typed_ex_ds = IterableDataset(dataset.map(lambda x: x, features=features)._ex_iterable)
    assert typed_ex_ds.features is None
    assert typed_ex_ds._ex_iterable.is_typed
    assert pa.table(typed_ex_ds).to_pydict() == {"col": [0, 1]}
    assert pa.table(typed_ex_ds).to_pydict() == {"col": [0, 1]}


@require_polars
def test_iterable_dataset_arrow_c_stream_polars():
    import polars as pl

    dataset = Dataset.from_dict({"col": [0, 1, 2]}).to_iterable_dataset()
    df = pl.DataFrame(dataset)
    assert df["col"].to_list() == [0, 1, 2]


@require_numpy1_on_windows
def test_iterable_dataset_from_file(dataset: IterableDataset, arrow_file: str):
    with assert_arrow_memory_doesnt_increase():
        dataset_from_file = IterableDataset.from_file(arrow_file)
    expected_features = dataset._resolve_features().features
    assert dataset_from_file.features.type == expected_features.type
    assert dataset_from_file.features == expected_features
    assert isinstance(dataset_from_file, IterableDataset)
    assert list(dataset_from_file) == list(dataset)


@require_not_windows
@require_dill_gt_0_3_2
@require_pyspark
def test_from_spark_streaming():
    import pyspark

    spark = pyspark.sql.SparkSession.builder.master("local[*]").appName("pyspark").getOrCreate()
    data = [
        ("0", 0, 0.0),
        ("1", 1, 1.0),
        ("2", 2, 2.0),
        ("3", 3, 3.0),
    ]
    df = spark.createDataFrame(data, "col_1: string, col_2: int, col_3: float")
    dataset = IterableDataset.from_spark(df)
    assert isinstance(dataset, IterableDataset)
    results = []
    for ex in dataset:
        results.append(ex)
    assert results == [
        {"col_1": "0", "col_2": 0, "col_3": 0.0},
        {"col_1": "1", "col_2": 1, "col_3": 1.0},
        {"col_1": "2", "col_2": 2, "col_3": 2.0},
        {"col_1": "3", "col_2": 3, "col_3": 3.0},
    ]


@require_not_windows
@require_dill_gt_0_3_2
@require_pyspark
def test_from_spark_streaming_features():
    import PIL.Image
    import pyspark

    spark = pyspark.sql.SparkSession.builder.master("local[*]").appName("pyspark").getOrCreate()
    data = [(0, np.arange(4 * 4 * 3).reshape(4, 4, 3).tolist())]
    df = spark.createDataFrame(data, "idx: int, image: array<array<array<int>>>")
    features = Features({"idx": Value("int64"), "image": Image()})
    dataset = IterableDataset.from_spark(
        df,
        features=features,
    )
    assert isinstance(dataset, IterableDataset)
    results = []
    for ex in dataset:
        results.append(ex)
    assert len(results) == 1
    isinstance(results[0]["image"], PIL.Image.Image)


@require_torch
def test_iterable_dataset_torch_integration():
    ex_iterable = ExamplesIterable(generate_examples_fn, {})
    dataset = IterableDataset(ex_iterable)
    import torch.utils.data

    assert isinstance(dataset, torch.utils.data.IterableDataset)
    assert isinstance(dataset, IterableDataset)


@require_torch
def test_iterable_dataset_torch_picklable():
    import pickle

    ex_iterable = ExamplesIterable(generate_examples_fn, {})
    dataset = IterableDataset(ex_iterable, formatting=FormattingConfig(format_type="torch"))
    reloaded_dataset = pickle.loads(pickle.dumps(dataset))

    import torch.utils.data

    assert isinstance(reloaded_dataset, IterableDataset)
    assert isinstance(reloaded_dataset, torch.utils.data.IterableDataset)
    assert reloaded_dataset._formatting.format_type == "torch"
    assert len(list(dataset)) == len(list(reloaded_dataset))


@require_torch
def test_iterable_dataset_with_format_torch():
    ex_iterable = ExamplesIterable(generate_examples_fn, {})
    dataset = IterableDataset(ex_iterable)
    from torch.utils.data import DataLoader

    dataloader = DataLoader(dataset)
    assert len(list(dataloader)) == len(list(ex_iterable))


@require_torch
def test_iterable_dataset_torch_dataloader_parallel():
    from torch.utils.data import DataLoader

    ex_iterable = ExamplesIterable(generate_examples_fn, {})
    dataset = IterableDataset(ex_iterable)
    dataloader = DataLoader(dataset, num_workers=2, batch_size=None)
    result = list(dataloader)
    expected = [example for _, example in ex_iterable]
    assert len(result) == len(expected)
    assert {str(x) for x in result} == {str(x) for x in expected}


@require_torch
@pytest.mark.parametrize("method, n, expected", [("take", 5, 5), ("skip", 5, DEFAULT_N_EXAMPLES - 5)])
def test_skip_and_take_torch_dataloader_with_more_workers_than_shards(method, n, expected):
    from torch.utils.data import DataLoader

    dataset = getattr(IterableDataset(ExamplesIterable(generate_examples_fn, {})), method)(n)
    assert dataset.num_shards == 1
    dataloader = DataLoader(dataset, batch_size=None, num_workers=2)
    assert len(list(dataloader)) == expected


@require_torch
@pytest.mark.filterwarnings("ignore:This DataLoader will create:UserWarning")
@pytest.mark.parametrize("num_shards, num_workers", [(2, 1), (2, 2), (3, 2), (2, 3)])
def test_sharded_iterable_dataset_torch_dataloader_parallel(num_shards, num_workers):
    from torch.utils.data import DataLoader

    ex_iterable = ExamplesIterable(generate_examples_fn, {"filepaths": [f"{i}.txt" for i in range(num_shards)]})
    dataset = IterableDataset(ex_iterable)
    dataloader = DataLoader(dataset, batch_size=None, num_workers=num_workers)
    result = list(dataloader)
    expected = [example for _, example in ex_iterable]
    assert len(result) == len(expected)
    assert {str(x) for x in result} == {str(x) for x in expected}


@require_torch
@pytest.mark.integration
@pytest.mark.parametrize("num_workers", [1, 2])
def test_iterable_dataset_from_hub_torch_dataloader_parallel(num_workers, tmp_path):
    from torch.utils.data import DataLoader

    dataset = load_dataset(SAMPLE_DATASET_IDENTIFIER, cache_dir=str(tmp_path), streaming=True, split="train")
    dataloader = DataLoader(dataset, batch_size=None, num_workers=num_workers)
    result = list(dataloader)
    assert len(result) == 10


def gen_with_worker_info(shard):
    from torch.utils.data import get_worker_info

    worker_info = get_worker_info()
    for i in range(100):
        yield {"value": i, "worker_id": worker_info.id}


@require_torch
def test_iterable_dataset_shuffle_with_multiple_workers_different_rng():
    # GH 7567
    from torch.utils.data import DataLoader

    num_workers = 20
    ds = IterableDataset.from_generator(gen_with_worker_info, gen_kwargs={"shard": list(range(num_workers))})
    ds = ds.shuffle(buffer_size=100, seed=1234)
    dataloader = DataLoader(ds, batch_size=None, num_workers=num_workers)

    result = list(dataloader)
    for single_chunk in [result[x : x + num_workers] for x in range(0, len(result), num_workers)]:
        values = [item["value"] for item in single_chunk]
        # This will fail with the chance 1/100 ** 20!
        assert len(set(values)) != 1, "Make sure not all values are identical"


def test_iterable_dataset_shuffle_buffer_uses_multiple_input_shards():
    ds = IterableDataset.from_dict({"i": range(100)}, num_shards=10)

    # Note: We use inequalities rather than exact hardcoded lengths because `numpy.random.default_rng()`
    # does not guarantee stream stability across NumPy versions. This ensures the test robustly verifies
    # that multiple upstream shards are interleaved, without breaking when a user's NumPy version changes.
    shuffled_ds = ds.shuffle(buffer_size=10, seed=1234)
    shard_indices_of_first_ten_examples = {i // 10 for i in shuffled_ds.take(10)["i"]}
    assert len(shard_indices_of_first_ten_examples) > 5

    shuffled_ds = ds.shuffle(buffer_size=10, seed=1234, max_buffer_input_shards=1)
    shard_indices_of_first_ten_examples = {i // 10 for i in shuffled_ds.take(10)["i"]}
    assert len(shard_indices_of_first_ten_examples) <= 2

    shuffled_ds = ds.shuffle(buffer_size=10, seed=1234, max_buffer_input_shards=4)
    shard_indices_of_first_ten_examples = {i // 10 for i in shuffled_ds.take(10)["i"]}
    assert 2 < len(shard_indices_of_first_ten_examples) <= 5


def generate_numbered_shards(shards):
    for shard in shards:
        for offset in range(10):
            yield {"id": 10 * shard + offset}


def make_numbered_shards_dataset(source_type, num_shards):
    if source_type == "arrow":
        return IterableDataset.from_dict({"id": range(10 * num_shards)}, num_shards=num_shards)
    return IterableDataset.from_generator(generate_numbered_shards, gen_kwargs={"shards": list(range(num_shards))})


@pytest.mark.parametrize("source_type", ["arrow", "python"])
@pytest.mark.parametrize("max_buffer_input_shards", [None, 1, 4, 10])
def test_iterable_dataset_shuffle_preserves_source_shards(source_type, max_buffer_input_shards):
    # GH 8669: interleaving input shards must not reduce the shards available to workers.
    dataset = make_numbered_shards_dataset(source_type, num_shards=19)
    kwargs = {} if max_buffer_input_shards is None else {"max_buffer_input_shards": max_buffer_input_shards}
    shuffled = dataset.shuffle(seed=42, buffer_size=7, **kwargs)

    assert shuffled.num_shards == 19
    workers = [shuffled.shard(num_shards=4, index=i, contiguous=False) for i in range(4)]
    assert [worker.num_shards for worker in workers] == [5, 5, 5, 4]
    worker_ids = [[row["id"] for row in worker] for worker in workers]
    assert [len(ids) for ids in worker_ids] == [50, 50, 50, 40]
    assert [len({i // 10 for i in ids}) for ids in worker_ids] == [5, 5, 5, 4]
    assert sorted(chain.from_iterable(worker_ids)) == list(range(190))


@pytest.mark.parametrize("source_type", ["arrow", "python"])
def test_iterable_dataset_shuffle_node_and_worker_shards(source_type):
    shuffled = make_numbered_shards_dataset(source_type, num_shards=24).shuffle(seed=42, buffer_size=7)
    all_ids = []
    for rank in range(2):
        node = split_dataset_by_node(shuffled, rank=rank, world_size=2)
        assert node.num_shards == 12
        for worker_id in range(4):
            worker = node.shard(num_shards=4, index=worker_id, contiguous=False)
            assert worker.num_shards == 3
            ids = [row["id"] for row in worker]
            assert len(ids) == 30
            assert len({i // 10 for i in ids}) == 3
            all_ids.extend(ids)
    assert sorted(all_ids) == list(range(240))


@pytest.mark.parametrize("source_type", ["arrow", "python"])
def test_iterable_dataset_shuffle_source_shards_epoch_and_resume(source_type):
    dataset = make_numbered_shards_dataset(source_type, num_shards=19)
    shuffled = dataset.shuffle(seed=42, buffer_size=1)
    first_epoch = list(shuffled)
    assert list(shuffled) == first_epoch
    shuffled.set_epoch(1)
    second_epoch = list(shuffled)
    assert second_epoch != first_epoch
    assert sorted(row["id"] for row in second_epoch) == list(range(190))
    assert list(shuffled) == second_epoch

    # A one-example buffer has no retained examples to discard on checkpoint restore.
    iterator = iter(shuffled)
    consumed = list(islice(iterator, 17))
    state = shuffled.state_dict()
    expected_remaining = list(iterator)
    restored = dataset.shuffle(seed=42, buffer_size=1)
    restored.set_epoch(1)
    restored.load_state_dict(state)
    assert list(restored) == expected_remaining
    assert consumed + expected_remaining == second_epoch


def add_worker_id(example):
    from torch.utils.data import get_worker_info

    worker = get_worker_info()
    return {"worker_id": worker.id if worker is not None else -1}


@require_torch
@pytest.mark.parametrize("source_type", ["arrow", "python"])
@pytest.mark.parametrize("num_shards", [2, 19])
@pytest.mark.parametrize("num_workers", [0, 4])
def test_iterable_dataset_shuffle_preserves_dataloader_workers(source_type, num_shards, num_workers):
    from torch.utils.data import DataLoader

    dataset = make_numbered_shards_dataset(source_type, num_shards=num_shards)
    shuffled = dataset.shuffle(seed=42, buffer_size=7).map(add_worker_id)
    dataloader = DataLoader(shuffled, batch_size=None, num_workers=num_workers)
    result = list(dataloader)

    assert sorted(row["id"] for row in result) == list(range(10 * num_shards))
    if num_workers:
        assert {row["worker_id"] for row in result} == set(range(min(num_shards, num_workers)))
        expected_counts = [10, 10, 0, 0] if num_shards == 2 else [50, 50, 50, 40]
        assert [sum(row["worker_id"] == worker_id for row in result) for worker_id in range(4)] == expected_counts
    else:
        assert {row["worker_id"] for row in result} == {-1}


@require_torch
@pytest.mark.parametrize("source_type", ["arrow", "python"])
def test_iterable_dataset_shuffle_distributed_dataloader_workers(source_type):
    from torch.utils.data import DataLoader

    dataset = make_numbered_shards_dataset(source_type, num_shards=24)
    shuffled = dataset.shuffle(seed=42, buffer_size=7).map(add_worker_id)
    all_ids = []
    for rank in range(2):
        node = split_dataset_by_node(shuffled, rank=rank, world_size=2)
        assert node.num_shards == 12
        result = list(DataLoader(node, batch_size=None, num_workers=4))
        assert len(result) == 120
        assert {row["worker_id"] for row in result} == set(range(4))
        assert [sum(row["worker_id"] == worker_id for row in result) for worker_id in range(4)] == [30] * 4
        all_ids.extend(row["id"] for row in result)
    assert sorted(all_ids) == list(range(240))


def test_iterable_dataset_dict_shuffle_forwards_max_buffer_input_shards():
    ds = IterableDataset.from_dict({"i": range(100)}, num_shards=10)
    dsets = IterableDatasetDict({"train": ds})

    # Same assertion as test_iterable_dataset_shuffle_buffer_uses_multiple_input_shards: without the
    # argument reaching the split, the buffer interleaves far more than two shards.
    shuffled_dsets = dsets.shuffle(buffer_size=10, seed=1234, max_buffer_input_shards=1)
    shard_indices_of_first_ten_examples = {i // 10 for i in shuffled_dsets["train"].take(10)["i"]}
    assert len(shard_indices_of_first_ten_examples) <= 2


def gen_with_value(shard, value):
    for i in range(100):
        yield {"value": value}


@require_torch
def test_iterable_dataset_interleave_dataset_with_multiple_workers():
    # GH 7567
    from torch.utils.data import DataLoader

    num_workers = 20
    ds = [
        IterableDataset.from_generator(gen_with_value, gen_kwargs={"shard": list(range(num_workers)), "value": i})
        for i in range(10)
    ]
    ds = interleave_datasets(ds, probabilities=[1 / len(ds)] * len(ds), seed=1234)
    dataloader = DataLoader(ds, batch_size=None, num_workers=num_workers)

    result = list(dataloader)
    for single_chunk in [result[x : x + num_workers] for x in range(0, len(result), num_workers)]:
        values = [item["value"] for item in single_chunk]
        assert len(set(values)) != 1, "Make sure not all values are identical"


def gen_with_id(shard, value):
    for i in range(50):
        yield {"value": value, "id": i}


@require_torch
def test_iterable_dataset_interleave_dataset_deterministic_across_iterations():
    # GH 7567
    from torch.utils.data import DataLoader

    num_workers = 10
    ds = [
        IterableDataset.from_generator(gen_with_id, gen_kwargs={"shard": list(range(num_workers)), "value": i})
        for i in range(5)
    ]
    ds = interleave_datasets(ds, probabilities=[1 / len(ds)] * len(ds), seed=1234)
    dataloader = DataLoader(ds, batch_size=None, num_workers=num_workers)

    # First iteration
    first_result = list(dataloader)

    # Second iteration
    second_result = list(dataloader)

    assert first_result == second_result, "Results should be identical across iterations when using same seed"


@pytest.mark.parametrize("batch_size", [4, 5])
@pytest.mark.parametrize("drop_last_batch", [False, True])
def test_iterable_dataset_iter_batch(batch_size, drop_last_batch):
    n = 25
    dataset = IterableDataset(ExamplesIterable(generate_examples_fn, {"n": n}))
    all_examples = [ex for _, ex in generate_examples_fn(n=n)]
    expected = []
    for i in range(0, len(all_examples), batch_size):
        if len(all_examples[i : i + batch_size]) < batch_size and drop_last_batch:
            continue
        expected.append(_examples_to_batch(all_examples[i : i + batch_size]))
    assert next(iter(dataset.iter(batch_size, drop_last_batch=drop_last_batch))) == expected[0]
    assert list(dataset.iter(batch_size, drop_last_batch=drop_last_batch)) == expected


def test_iterable_dataset_info():
    info = DatasetInfo(description="desc", citation="@article{}", size_in_bytes=42)
    ex_iterable = ExamplesIterable(generate_examples_fn, {})
    dataset = IterableDataset(ex_iterable, info=info)
    assert dataset.info == info
    assert dataset.description == info.description
    assert dataset.citation == info.citation
    assert dataset.size_in_bytes == info.size_in_bytes


def test_iterable_dataset_set_epoch(dataset: IterableDataset):
    assert dataset._epoch == 0
    dataset.set_epoch(42)
    assert dataset._epoch == 42


def test_iterable_dataset_set_epoch_resuming(dataset: IterableDataset):
    dataset_length = len(list(dataset))
    assert len(list(dataset)) == dataset_length > 0
    dataset.load_state_dict(dataset.state_dict())
    assert len(list(dataset)) == 0
    dataset.set_epoch(1)
    assert len(list(dataset)) == dataset_length > 0
    dataset.load_state_dict(dataset.state_dict())
    assert len(list(dataset)) == 0


def _generate_ids_by_shard(shards):
    for shard in shards:
        for i in range(4):
            yield {"id": shard * 100 + i}


@pytest.mark.parametrize("source_kind", ["python", "arrow"])
@pytest.mark.parametrize("sibling_action", ["create", "iterate"])
@pytest.mark.parametrize("resume_first", [False, True])
def test_iterable_dataset_state_dict_not_frozen_by_sibling_dataset(source_kind, sibling_action, resume_first):
    # `ds.skip()` and `ds.take()` share the ex_iterables of `ds`. Creating or iterating the take
    # dataset must not freeze the state_dict of the skip dataset while it is being iterated,
    # including when that iteration resumed from a checkpoint ("resume, then evaluate").
    def make_source():
        if source_kind == "python":
            return IterableDataset.from_generator(_generate_ids_by_shard, gen_kwargs={"shards": list(range(4))})
        ids = [shard * 100 + i for shard in range(4) for i in range(4)]
        return Dataset.from_dict({"id": ids}).to_iterable_dataset(num_shards=4)

    expected = [example["id"] for example in make_source().skip(2)]
    ds = make_source()
    train_ds = ds.skip(2)
    seen = []
    if resume_first:
        before_restart = make_source().skip(2)
        before_restart_iter = iter(before_restart)
        seen = [next(before_restart_iter)["id"] for _ in range(2)]
        train_ds.load_state_dict(before_restart.state_dict())
    train_iter = iter(train_ds)
    seen += [next(train_iter)["id"] for _ in range(2)]
    eval_ds = ds.take(2)
    if sibling_action == "iterate":
        list(eval_ds)
    seen += [next(train_iter)["id"] for _ in range(12 - len(seen))]  # crosses several shards

    resumed = make_source().skip(2)
    resumed.load_state_dict(train_ds.state_dict())
    assert seen + [example["id"] for example in resumed] == expected


def test_iterable_dataset_load_state_dict_resumes_only_once():
    ex_iterable = ExamplesIterable(generate_examples_fn, {"filepaths": [f"file{i}.txt" for i in range(4)]})
    all_examples = list(IterableDataset(ex_iterable))

    dataset = IterableDataset(ex_iterable)
    it = iter(dataset)
    consumed = [next(it) for _ in range(3)]
    state_dict = dataset.state_dict()

    resumed = IterableDataset(ex_iterable)
    resumed.load_state_dict(state_dict)
    assert consumed + list(resumed) == all_examples
    # later passes in the same epoch read the whole dataset again
    assert list(resumed) == all_examples
    assert list(resumed) == all_examples


def test_iterable_dataset_load_state_dict_restores_epoch():
    ex_iterable = ExamplesIterable(generate_examples_fn, {"filepaths": [f"file{i}.txt" for i in range(4)]})
    all_examples = list(IterableDataset(ex_iterable))

    dataset = IterableDataset(ex_iterable)
    dataset.set_epoch(1)
    it = iter(dataset)
    consumed = [next(it) for _ in range(3)]
    state_dict = dataset.state_dict()

    resumed = IterableDataset(ex_iterable)
    resumed.load_state_dict(state_dict)
    assert resumed.epoch == 1
    # resumes right away, without calling set_epoch(1) first
    assert consumed + list(resumed) == all_examples


def test_iterable_dataset_set_epoch_after_load_state_dict():
    ex_iterable = ExamplesIterable(generate_examples_fn, {"filepaths": [f"file{i}.txt" for i in range(4)]})
    all_examples = list(IterableDataset(ex_iterable))

    dataset = IterableDataset(ex_iterable)
    it = iter(dataset)
    consumed = [next(it) for _ in range(3)]
    state_dict = dataset.state_dict()

    # setting the same epoch keeps the loaded state
    resumed = IterableDataset(ex_iterable)
    resumed.load_state_dict(state_dict)
    resumed.set_epoch(0)
    assert consumed + list(resumed) == all_examples

    # moving to another epoch drops it, even when coming back to the checkpoint's epoch
    resumed = IterableDataset(ex_iterable)
    resumed.load_state_dict(state_dict)
    resumed.set_epoch(1)
    resumed.set_epoch(0)
    assert list(resumed) == all_examples


@pytest.mark.parametrize("drop_last_batch", [False, True])
def test_iterable_dataset_batched_iter_resumes_only_once(drop_last_batch):
    def gen():
        yield from ({"id": i} for i in range(5))

    dataset = IterableDataset.from_generator(gen)
    it = iter(dataset)
    for _ in range(4):
        next(it)
    resumed = IterableDataset.from_generator(gen)
    resumed.load_state_dict(dataset.state_dict())
    # the resumed pass has no full batch left, but it still uses up the loaded state
    assert list(resumed.iter(batch_size=2, drop_last_batch=drop_last_batch)) == (
        [] if drop_last_batch else [{"id": [4]}]
    )
    expected = [{"id": [0, 1]}, {"id": [2, 3]}] + ([] if drop_last_batch else [{"id": [4]}])
    assert list(resumed.iter(batch_size=2, drop_last_batch=drop_last_batch)) == expected


@pytest.mark.parametrize("method", ["skip", "take"])
@pytest.mark.parametrize("source_kind", ["python", "arrow"])
@pytest.mark.parametrize("shuffle_before", [False, True])
def test_iterable_dataset_set_epoch_preserves_frozen_shards(method, source_kind, shuffle_before):
    kwargs = {"n": 8, "filepaths": [f"{i}.txt" for i in range(4)]}
    if source_kind == "python":
        ex_iterable = ExamplesIterable(generate_examples_fn, kwargs)
    else:
        ex_iterable = ArrowExamplesIterable(generate_tables_fn, kwargs)
    dataset = IterableDataset(ex_iterable)
    if shuffle_before:
        dataset = dataset.shuffle(seed=42, buffer_size=1, max_buffer_input_shards=1)
    dataset = getattr(dataset, method)(10)
    expected = list(dataset)

    for epoch in [1, 2, 1, 0]:
        dataset.set_epoch(epoch)
        assert list(dataset) == expected


@pytest.mark.parametrize("method", ["skip", "take"])
@pytest.mark.parametrize("source_kind", ["python", "arrow"])
def test_iterable_dataset_set_epoch_shuffles_frozen_subset_reproducibly(method, source_kind):
    kwargs = {"n": 8, "filepaths": [f"{i}.txt" for i in range(4)]}
    if source_kind == "python":
        ex_iterable = ExamplesIterable(generate_examples_fn, kwargs)
    else:
        ex_iterable = ArrowExamplesIterable(generate_tables_fn, kwargs)
    dataset = getattr(IterableDataset(ex_iterable), method)(10)
    expected = list(dataset)
    dataset = dataset.shuffle(seed=42, buffer_size=100).map(lambda example: example)
    epoch0 = list(dataset)
    dataset.set_epoch(1)
    epoch1 = list(dataset)
    key = lambda example: (example["filepath"], example["id"])  # noqa: E731
    assert sorted(epoch1, key=key) == sorted(expected, key=key)
    assert epoch1 != epoch0
    assert list(dataset) == epoch1
    dataset.set_epoch(2)
    assert list(dataset) != epoch1
    dataset.set_epoch(1)
    assert list(dataset) == epoch1
    dataset.set_epoch(0)
    assert list(dataset) == epoch0


def test_iterable_dataset_map(
    dataset: IterableDataset,
):
    func = lambda x: {"id+1": x["id"] + 1}  # noqa: E731
    mapped_dataset = dataset.map(func)
    assert isinstance(mapped_dataset._ex_iterable, MappedExamplesIterable)
    assert mapped_dataset._ex_iterable.function is func
    assert mapped_dataset._ex_iterable.batched is False
    assert next(iter(mapped_dataset)) == {**next(iter(dataset)), **func(next(iter(generate_examples_fn()))[1])}


def test_iterable_dataset_map_batched(
    dataset: IterableDataset,
):
    func = lambda x: {"id+1": [i + 1 for i in x["id"]]}  # noqa: E731
    batch_size = 3
    dataset = dataset.map(func, batched=True, batch_size=batch_size)
    assert isinstance(dataset._ex_iterable, MappedExamplesIterable)
    assert dataset._ex_iterable.function is func
    assert dataset._ex_iterable.batch_size == batch_size
    assert next(iter(dataset)) == {"id": 0, "id+1": 1}


def test_iterable_dataset_map_complex_features(
    dataset: IterableDataset,
):
    # https://github.com/huggingface/datasets/issues/3505
    ex_iterable = ExamplesIterable(generate_examples_fn, {"label": "positive"})
    features = Features(
        {
            "id": Value("int64"),
            "label": Value("string"),
        }
    )
    dataset = IterableDataset(ex_iterable, info=DatasetInfo(features=features))
    dataset = dataset.cast_column("label", ClassLabel(names=["negative", "positive"]))
    dataset = dataset.map(lambda x: {"id+1": x["id"] + 1, **x})
    assert isinstance(dataset._ex_iterable, MappedExamplesIterable)
    features["label"] = ClassLabel(names=["negative", "positive"])
    assert [{k: v for k, v in ex.items() if k != "id+1"} for ex in dataset] == [
        features.encode_example(ex) for _, ex in ex_iterable
    ]


def test_iterable_dataset_map_with_features(dataset: IterableDataset) -> None:
    # https://github.com/huggingface/datasets/issues/3888
    ex_iterable = ExamplesIterable(generate_examples_fn, {"label": "positive"})
    features_before_map = Features(
        {
            "id": Value("int64"),
            "label": Value("string"),
        }
    )
    dataset = IterableDataset(ex_iterable, info=DatasetInfo(features=features_before_map))
    assert dataset.info.features is not None
    assert dataset.info.features == features_before_map
    features_after_map = Features(
        {
            "id": Value("int64"),
            "label": Value("string"),
            "target": Value("string"),
        }
    )
    dataset = dataset.map(lambda x: {"target": x["label"]}, features=features_after_map)
    assert dataset.info.features is not None
    assert dataset.info.features == features_after_map


def test_iterable_dataset_map_with_fn_kwargs(dataset: IterableDataset) -> None:
    fn_kwargs = {"y": 1}
    mapped_dataset = dataset.map(lambda x, y: {"id+y": x["id"] + y}, fn_kwargs=fn_kwargs)
    assert mapped_dataset._ex_iterable.batched is False
    assert next(iter(mapped_dataset)) == {"id": 0, "id+y": 1}
    batch_size = 3
    mapped_dataset = dataset.map(
        lambda x, y: {"id+y": [i + y for i in x["id"]]}, batched=True, batch_size=batch_size, fn_kwargs=fn_kwargs
    )
    assert isinstance(mapped_dataset._ex_iterable, MappedExamplesIterable)
    assert mapped_dataset._ex_iterable.batch_size == batch_size
    assert next(iter(mapped_dataset)) == {"id": 0, "id+y": 1}


def test_iterable_dataset_filter(dataset: IterableDataset) -> None:
    fn_kwargs = {"y": 1}
    filtered_dataset = dataset.filter(lambda x, y: x["id"] == y, fn_kwargs=fn_kwargs)
    assert filtered_dataset._ex_iterable.batched is False
    assert next(iter(filtered_dataset)) == {"id": 1}


@pytest.mark.parametrize("batch_size", [1, 3, 1000])
@pytest.mark.parametrize(
    "format_type, function",
    [
        ("arrow", lambda t: pc.greater(t["a"], 5)),
        ("arrow", lambda t: [a > 5 for a in t["a"].to_pylist()]),
        ("pandas", lambda df: df["a"] > 5),
        pytest.param(
            "polars",
            lambda df: df["a"] > 5,
            marks=pytest.mark.skipif(not config.POLARS_AVAILABLE, reason="test requires polars"),
        ),
    ],
)
@pytest.mark.parametrize("arrow_backed", [False, True])
def test_iterable_dataset_filter_table_formats(format_type, function, batch_size, arrow_backed):
    features = Features({"a": Value("int64")})
    if arrow_backed:
        ds = Dataset.from_dict({"a": list(range(10))}, features=features).to_iterable_dataset(num_shards=2)
    else:
        ds = IterableDataset.from_generator(lambda: ({"a": i} for i in range(10)), features=features)
    filtered_ds = ds.with_format(format_type).filter(function, batched=True, batch_size=batch_size)
    assert filtered_ds.features == features
    assert list(filtered_ds.with_format(None)) == [{"a": a} for a in range(6, 10)]


def test_iterable_dataset_filter_chaining_does_not_raise() -> None:
    """Chaining two .filter() calls must not raise TypeError.

    After the first .filter() the internal ex_iterable becomes typed
    (is_typed=True) because FilteredExamplesIterable adds a mask column.
    The second .filter() then wraps it in FormattedExamplesIterable.
    Previously, features=None was passed when is_typed=True, causing
    FilteredExamplesIterable.__init__ to crash with:
      TypeError: 'NoneType' object is not a mapping
    (issue #8037)
    """
    from datasets import IterableDataset
    from datasets.features import Features, Value

    features = Features({"id": Value("int32"), "text": Value("string")})

    def gen():
        for i in range(5):
            yield {"id": i, "text": f"item-{i}"}

    ds = IterableDataset.from_generator(gen, features=features)
    ds = ds.filter(lambda x: x["id"] >= 1)
    # Second filter must not raise TypeError
    ds = ds.filter(lambda x: x["id"] <= 3)
    result = list(ds)
    assert [row["id"] for row in result] == [1, 2, 3]


@pytest.mark.parametrize("seed", [42, 1337, 101010, 123456])
@pytest.mark.parametrize("epoch", [None, 0, 1])
def test_iterable_dataset_shuffle(dataset: IterableDataset, seed, epoch):
    buffer_size = 3
    dataset = deepcopy(dataset)
    dataset._ex_iterable.kwargs["filepaths"] = ["0.txt", "1.txt"]
    dataset = dataset.shuffle(seed, buffer_size=buffer_size, max_buffer_input_shards=1)
    # Effective seed is mix of seed and epoch
    if epoch is None or epoch == 0:
        effective_seed = seed
    else:
        dataset.set_epoch(epoch)
        effective_seed = np.random.default_rng(seed).integers(0, 1 << 63) - epoch
    # Shuffling adds a shuffle buffer
    expected_first_example_index = np.random.default_rng(effective_seed).permutation(buffer_size)[0]
    assert isinstance(dataset._ex_iterable, BufferShuffledExamplesIterable)
    # It also shuffles the underlying examples iterable
    expected_ex_iterable = ExamplesIterable(
        generate_examples_fn, {"filepaths": ["0.txt", "1.txt"]}
    ).shuffle_data_sources(np.random.default_rng(seed))
    if epoch:
        expected_ex_iterable = expected_ex_iterable.shuffle_data_sources(np.random.default_rng(epoch))
    assert isinstance(dataset._ex_iterable.ex_iterable, ExamplesIterable)
    assert next(iter(dataset)) == list(islice(expected_ex_iterable, expected_first_example_index + 1))[-1][1]


@pytest.mark.parametrize(
    "features",
    [
        None,
        Features(
            {
                "id": Value("int64"),
                "label": Value("int64"),
            }
        ),
        Features(
            {
                "id": Value("int64"),
                "label": ClassLabel(names=["negative", "positive"]),
            }
        ),
    ],
)
def test_iterable_dataset_features(features):
    ex_iterable = ExamplesIterable(generate_examples_fn, {"label": 0})
    dataset = IterableDataset(ex_iterable, info=DatasetInfo(features=features))
    if features:
        expected = [features.encode_example(x) for _, x in ex_iterable]
    else:
        expected = [x for _, x in ex_iterable]
    assert list(dataset) == expected


def test_iterable_dataset_features_cast_to_python():
    ex_iterable = ExamplesIterable(
        generate_examples_fn, {"timestamp": pd.Timestamp(2020, 1, 1), "array": np.ones(5), "n": 1}
    )
    features = Features(
        {
            "id": Value("int64"),
            "timestamp": Value("timestamp[us]"),
            "array": List(Value("int64")),
        }
    )
    dataset = IterableDataset(ex_iterable, info=DatasetInfo(features=features))
    assert list(dataset) == [{"timestamp": pd.Timestamp(2020, 1, 1).to_pydatetime(), "array": [1] * 5, "id": 0}]


@require_torch
@require_tf
@require_jax
@pytest.mark.parametrize(
    "format_type", [None, "torch", "python", "tf", "tensorflow", "np", "numpy", "jax", "arrow", "pd", "pandas"]
)
def test_iterable_dataset_with_format(dataset: IterableDataset, format_type):
    formatted_dataset = dataset.with_format(format_type)
    assert formatted_dataset._formatting.format_type == get_format_type_from_alias(format_type)


@require_torch
def test_iterable_dataset_is_torch_iterable_dataset(dataset: IterableDataset):
    from torch.utils.data import DataLoader, _DatasetKind

    dataloader = DataLoader(dataset)
    assert dataloader._dataset_kind == _DatasetKind.Iterable
    out = list(dataloader)
    assert len(out) == DEFAULT_N_EXAMPLES


@require_torch
def test_iterable_dataset_persists_epoch_in_torch_workers(dataset: IterableDataset):
    from torch.utils.data import DataLoader

    dataset = dataset.shuffle(seed=42)
    dataloader = DataLoader(dataset, num_workers=1, persistent_workers=True)
    epoch0 = list(dataloader)
    assert list(dataloader) == epoch0
    dataset.set_epoch(1)
    assert list(dataloader) != epoch0

    # Make sure pickle works even with torch objects in shared memory
    dataset_copy: IterableDataset = pickle.loads(pickle.dumps(dataset))
    dataloader = DataLoader(dataset_copy, num_workers=1, persistent_workers=True)
    epoch1 = list(dataloader)
    assert list(dataloader) == epoch1
    dataset.set_epoch(2)  # this should not affect the copy
    assert list(dataloader) == epoch1
    dataset_copy.set_epoch(2)
    assert list(dataloader) != epoch1


@pytest.mark.parametrize("n", [0, 2, int(1e10)])
def test_iterable_dataset_skip(dataset: IterableDataset, n):
    skip_dataset = dataset.skip(n)
    assert isinstance(skip_dataset._ex_iterable, SkipExamplesIterable)
    assert skip_dataset._ex_iterable.n == n
    assert list(skip_dataset) == list(dataset)[n:]


@pytest.mark.parametrize("n", [0, 2, int(1e10)])
def test_iterable_dataset_take(dataset: IterableDataset, n):
    take_dataset = dataset.take(n)
    assert isinstance(take_dataset._ex_iterable, TakeExamplesIterable)
    assert take_dataset._ex_iterable.n == n
    assert list(take_dataset) == list(dataset)[:n]


@pytest.mark.parametrize("n", [0, 2])
def test_iterable_dataset_repeat(dataset: IterableDataset, n):
    repeat_dataset = dataset.repeat(n)
    assert isinstance(repeat_dataset._ex_iterable, RepeatExamplesIterable)
    assert repeat_dataset._ex_iterable.num_times == n
    assert list(repeat_dataset) == list(dataset) * n


def test_iterable_dataset_repeat_keeps_numpy_dtypes():
    features = Features({"i32": Value("int32"), "f32": Value("float32"), "u8": Value("uint8")})
    ds = Dataset.from_dict({"i32": [1, 2], "f32": [1.5, 2.5], "u8": [3, 4]}, features=features)
    ds = ds.to_iterable_dataset().with_format("numpy")
    expected = {key: value.dtype for key, value in next(iter(ds)).items()}
    assert {key: value.dtype for key, value in next(iter(ds.repeat(2))).items()} == expected


def test_iterable_dataset_shard():
    num_examples = 20
    num_shards = 5
    dataset = Dataset.from_dict({"a": range(num_examples)}).to_iterable_dataset(num_shards=num_shards)
    assert sum(dataset.shard(num_shards, i).num_shards for i in range(num_shards)) == dataset.num_shards
    assert list(concatenate_datasets([dataset.shard(num_shards, i) for i in range(num_shards)])) == list(dataset)
    num_shards = 2
    assert sum(dataset.shard(num_shards, i).num_shards for i in range(num_shards)) == dataset.num_shards
    assert list(concatenate_datasets([dataset.shard(num_shards, i) for i in range(num_shards)])) == list(dataset)
    assert (
        sum(dataset.shard(num_shards, i, contiguous=False).num_shards for i in range(num_shards)) == dataset.num_shards
    )
    assert list(
        concatenate_datasets([dataset.shard(num_shards, i, contiguous=False) for i in range(num_shards)])
    ) != list(dataset)
    assert sorted(
        concatenate_datasets([dataset.shard(num_shards, i, contiguous=False) for i in range(num_shards)]),
        key=lambda x: x["a"],
    ) == list(dataset)


@pytest.mark.parametrize("method", ["skip", "take"])
@pytest.mark.parametrize("after_shuffle", [False, True])
@pytest.mark.parametrize("count", [2, 5, 11])
def test_iterable_dataset_skip_or_take_after_shuffle(method, after_shuffle, count):
    seed = 42
    n, num_shards = 3, 10
    ex_iterable = ExamplesIterable(
        generate_examples_fn, {"n": n, "filepaths": [f"{i}.txt" for i in range(num_shards)]}
    )
    dataset = IterableDataset(ex_iterable)
    shuffled_dataset = dataset
    if after_shuffle:
        shuffled_dataset = shuffled_dataset.shuffle(seed, buffer_size=DEFAULT_N_EXAMPLES)
        shuffled_dataset = shuffled_dataset.skip(count) if method == "skip" else shuffled_dataset.take(count)
        # skip/take a shuffled dataset should not keep the same examples and shuffle the shards
        key = lambda x: f"{x['filepath']}_{x['id']}"  # noqa: E731
        assert (len(list(dataset)) - count if method == "skip" else count) == len(list(shuffled_dataset))
        assert sorted(list(dataset)[count:] if method == "skip" else list(dataset)[:count], key=key) != sorted(
            shuffled_dataset, key=key
        )
    else:
        shuffled_dataset = shuffled_dataset.skip(count) if method == "skip" else shuffled_dataset.take(count)
        shuffled_dataset = shuffled_dataset.shuffle(seed, buffer_size=DEFAULT_N_EXAMPLES)
        # shuffling a skip/take dataset should keep the same examples and don't shuffle the shards
        key = lambda x: f"{x['filepath']}_{x['id']}"  # noqa: E731
        assert (len(list(dataset)) - count if method == "skip" else count) == len(list(shuffled_dataset))
        assert sorted(list(dataset)[count:] if method == "skip" else list(dataset)[:count], key=key) == sorted(
            shuffled_dataset, key=key
        )


@pytest.mark.parametrize("method", ["skip", "take"])
@pytest.mark.parametrize("after_split_by_node", [False, True])
@pytest.mark.parametrize("count", [2, 5, 11])
def test_iterable_dataset_skip_or_take_after_split_by_node(method, after_split_by_node, count):
    n, num_shards = 3, 10
    rank, world_size = 1, 2
    ex_iterable = ExamplesIterable(
        generate_examples_fn, {"n": n, "filepaths": [f"{i}.txt" for i in range(num_shards)]}
    )
    dataset = IterableDataset(ex_iterable)
    distributed_dataset = dataset
    true_distributed_dataset = split_dataset_by_node(dataset, rank=rank, world_size=world_size)
    if after_split_by_node:
        distributed_dataset = split_dataset_by_node(distributed_dataset, rank=rank, world_size=world_size)
        distributed_dataset = distributed_dataset.skip(count) if method == "skip" else distributed_dataset.take(count)
        expected = (
            list(true_distributed_dataset)[count:] if method == "skip" else list(true_distributed_dataset)[:count]
        )
        assert expected == list(distributed_dataset)
    else:
        distributed_dataset = distributed_dataset.skip(count) if method == "skip" else distributed_dataset.take(count)
        distributed_dataset = split_dataset_by_node(distributed_dataset, rank=rank, world_size=world_size)
        assert len(
            list(true_distributed_dataset)[count // world_size :]
            if method == "skip"
            else list(true_distributed_dataset)[: count // world_size]
        ) == len(list(distributed_dataset))


def test_iterable_dataset_add_column(dataset_with_several_columns: IterableDataset):
    new_column = list(range(3 * DEFAULT_N_EXAMPLES))
    new_dataset = dataset_with_several_columns.add_column("new_column", new_column)
    assert list(new_dataset) == [
        {**example, "new_column": idx} for idx, example in enumerate(dataset_with_several_columns)
    ]
    new_dataset = new_dataset._resolve_features()
    assert "new_column" in new_dataset.column_names


def test_iterable_dataset_rename_column(dataset_with_several_columns: IterableDataset):
    new_dataset = dataset_with_several_columns.rename_column("id", "new_id")
    assert list(new_dataset) == [
        {("new_id" if k == "id" else k): v for k, v in example.items()} for example in dataset_with_several_columns
    ]
    assert new_dataset.features is None
    assert new_dataset.column_names is None
    # rename the column if ds.features was not None
    new_dataset = dataset_with_several_columns._resolve_features().rename_column("id", "new_id")
    assert new_dataset.features is not None
    assert new_dataset.column_names is not None
    assert "id" not in new_dataset.column_names
    assert "new_id" in new_dataset.column_names


def test_iterable_dataset_rename_columns(dataset_with_several_columns: IterableDataset):
    column_mapping = {"id": "new_id", "filepath": "filename"}
    new_dataset = dataset_with_several_columns.rename_columns(column_mapping)
    assert list(new_dataset) == [
        {column_mapping.get(k, k): v for k, v in example.items()} for example in dataset_with_several_columns
    ]
    assert new_dataset.features is None
    assert new_dataset.column_names is None
    # rename the columns if ds.features was not None
    new_dataset = dataset_with_several_columns._resolve_features().rename_columns(column_mapping)
    assert new_dataset.features is not None
    assert new_dataset.column_names is not None
    assert all(c not in new_dataset.column_names for c in ["id", "filepath"])
    assert all(c in new_dataset.column_names for c in ["new_id", "filename"])


@pytest.mark.parametrize("format_type", ["arrow", "pandas"])
def test_iterable_dataset_rename_columns_with_table_format(format_type):
    ds = IterableDataset.from_dict({"a": [1, 2, 3], "b": ["x", "y", "z"]})
    new_dataset = ds.with_format(format_type).rename_columns({"a": "c"})
    assert new_dataset.column_names == ["c", "b"]
    outputs = list(new_dataset)
    assert len(outputs) == 3
    assert all(isinstance(output, pa.Table if format_type == "arrow" else pd.DataFrame) for output in outputs)
    assert list(new_dataset.with_format(None)) == [{"c": 1, "b": "x"}, {"c": 2, "b": "y"}, {"c": 3, "b": "z"}]
    with pytest.raises(ValueError):
        list(ds.with_format(format_type).rename_columns({"missing": "c"}))


def test_iterable_dataset_remove_columns(dataset_with_several_columns: IterableDataset):
    new_dataset = dataset_with_several_columns.remove_columns("id")
    assert list(new_dataset) == [
        {k: v for k, v in example.items() if k != "id"} for example in dataset_with_several_columns
    ]
    assert new_dataset.features is None
    new_dataset = dataset_with_several_columns.remove_columns(["id", "filepath"])
    assert list(new_dataset) == [
        {k: v for k, v in example.items() if k != "id" and k != "filepath"} for example in dataset_with_several_columns
    ]
    assert new_dataset.features is None
    assert new_dataset.column_names is None
    # remove the columns if ds.features was not None
    new_dataset = dataset_with_several_columns._resolve_features().remove_columns(["id", "filepath"])
    assert new_dataset.features is not None
    assert new_dataset.column_names is not None
    assert all(c not in new_dataset.features for c in ["id", "filepath"])
    assert all(c not in new_dataset.column_names for c in ["id", "filepath"])


def test_iterable_dataset_select_columns(dataset_with_several_columns: IterableDataset):
    new_dataset = dataset_with_several_columns.select_columns("id")
    assert list(new_dataset) == [
        {k: v for k, v in example.items() if k == "id"} for example in dataset_with_several_columns
    ]
    assert new_dataset.features is None
    new_dataset = dataset_with_several_columns.select_columns(["id", "filepath"])
    assert list(new_dataset) == [
        {k: v for k, v in example.items() if k in ("id", "filepath")} for example in dataset_with_several_columns
    ]
    assert new_dataset.features is None
    # select the columns if ds.features was not None
    new_dataset = dataset_with_several_columns._resolve_features().select_columns(["id", "filepath"])
    assert new_dataset.features is not None
    assert new_dataset.column_names is not None
    assert all(c in new_dataset.features for c in ["id", "filepath"])
    assert all(c in new_dataset.column_names for c in ["id", "filepath"])


def test_iterable_dataset_cast_column():
    ex_iterable = ExamplesIterable(generate_examples_fn, {"label": 10})
    features = Features({"id": Value("int64"), "label": Value("int64")})
    dataset = IterableDataset(ex_iterable, info=DatasetInfo(features=features))
    casted_dataset = dataset.cast_column("label", Value("bool"))
    casted_features = features.copy()
    casted_features["label"] = Value("bool")
    assert list(casted_dataset) == [casted_features.encode_example(ex) for _, ex in ex_iterable]


def test_iterable_dataset_cast():
    ex_iterable = ExamplesIterable(generate_examples_fn, {"label": 10})
    features = Features({"id": Value("int64"), "label": Value("int64")})
    dataset = IterableDataset(ex_iterable, info=DatasetInfo(features=features))
    new_features = Features({"id": Value("int64"), "label": Value("bool")})
    casted_dataset = dataset.cast(new_features)
    assert list(casted_dataset) == [new_features.encode_example(ex) for _, ex in ex_iterable]


def test_iterable_dataset_resolve_features():
    ex_iterable = ExamplesIterable(generate_examples_fn, {})
    dataset = IterableDataset(ex_iterable)
    assert dataset.features is None
    assert dataset.column_names is None
    dataset = dataset._resolve_features()
    assert dataset.features == Features(
        {
            "id": Value("int64"),
        }
    )
    assert dataset.column_names == ["id"]


def test_iterable_dataset_resolve_features_keep_order():
    def gen():
        yield from zip(range(3), [{"a": 1}, {"c": 1}, {"b": 1}])

    ex_iterable = ExamplesIterable(gen, {})
    dataset = IterableDataset(ex_iterable)._resolve_features()
    # columns appear in order of appearance in the dataset
    assert list(dataset.features) == ["a", "c", "b"]
    assert dataset.column_names == ["a", "c", "b"]


def test_iterable_dataset_with_features_fill_with_none():
    def gen():
        yield from zip(range(2), [{"a": 1}, {"b": 1}])

    ex_iterable = ExamplesIterable(gen, {})
    info = DatasetInfo(features=Features({"a": Value("int32"), "b": Value("int32")}))
    dataset = IterableDataset(ex_iterable, info=info)
    assert list(dataset) == [{"a": 1, "b": None}, {"b": 1, "a": None}]


def test_concatenate_datasets():
    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"label": 10})
    dataset1 = IterableDataset(ex_iterable1)
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {"label": 5})
    dataset2 = IterableDataset(ex_iterable2)
    concatenated_dataset = concatenate_datasets([dataset1, dataset2])
    assert list(concatenated_dataset) == list(dataset1) + list(dataset2)


def test_concatenate_datasets_resolves_features():
    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"label": 10})
    dataset1 = IterableDataset(ex_iterable1)
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {"label": 5})
    dataset2 = IterableDataset(ex_iterable2)
    concatenated_dataset = concatenate_datasets([dataset1, dataset2])
    assert concatenated_dataset.features is not None
    assert sorted(concatenated_dataset.features) == ["id", "label"]


def test_concatenate_datasets_with_different_columns():
    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"label": 10})
    dataset1 = IterableDataset(ex_iterable1)
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {})
    dataset2 = IterableDataset(ex_iterable2)
    # missing column "label" -> it should be replaced with nulls
    extended_dataset2_list = [{"label": None, **x} for x in dataset2]

    concatenated_dataset = concatenate_datasets([dataset1, dataset2])
    assert list(concatenated_dataset) == list(dataset1) + extended_dataset2_list
    # change order
    concatenated_dataset = concatenate_datasets([dataset2, dataset1])
    assert list(concatenated_dataset) == extended_dataset2_list + list(dataset1)


def test_concatenate_datasets_axis_1():
    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"label1": 10})
    dataset1 = IterableDataset(ex_iterable1)
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {"label2": 5})
    dataset2 = IterableDataset(ex_iterable2)
    with pytest.raises(ValueError):  # column "id" is duplicated -> raise an error
        concatenate_datasets([dataset1, dataset2], axis=1)
    concatenated_dataset = concatenate_datasets([dataset1, dataset2.remove_columns("id")], axis=1)
    assert list(concatenated_dataset) == [{**x, **y} for x, y in zip(dataset1, dataset2)]


def test_concatenate_datasets_axis_1_resolves_features():
    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"label1": 10})
    dataset1 = IterableDataset(ex_iterable1)
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {"label2": 5})
    dataset2 = IterableDataset(ex_iterable2).remove_columns("id")
    concatenated_dataset = concatenate_datasets([dataset1, dataset2], axis=1)
    assert concatenated_dataset.features is not None
    assert sorted(concatenated_dataset.features) == ["id", "label1", "label2"]


def test_concatenate_datasets_axis_1_with_different_lengths():
    n1 = 10
    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"label1": 10, "n": n1})
    dataset1 = IterableDataset(ex_iterable1)
    n2 = 5
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {"label2": 5, "n": n2})
    dataset2 = IterableDataset(ex_iterable2).remove_columns("id")
    # missing rows -> they should be replaced with nulls
    extended_dataset2_list = list(dataset2) + [{"label2": None}] * (n1 - n2)

    concatenated_dataset = concatenate_datasets([dataset1, dataset2], axis=1)
    assert list(concatenated_dataset) == [{**x, **y} for x, y in zip(dataset1, extended_dataset2_list)]
    # change order
    concatenated_dataset = concatenate_datasets([dataset2, dataset1], axis=1)
    assert list(concatenated_dataset) == [{**x, **y} for x, y in zip(extended_dataset2_list, dataset1)]


def test_concatenate_datasets_axis_1_arrow_format():
    # Regression test: the arrow fast-path (_iter_arrow) of horizontal concatenation must
    # accumulate every source's columns onto new_pa_table, exactly like the plain-Python
    # __iter__ path above. It previously appended onto the leaked outer-loop table variable,
    # dropping the first source's columns.
    ds1 = Dataset.from_dict({"a": [1, 2], "b": [3, 4]}).to_iterable_dataset()
    ds2 = Dataset.from_dict({"c": [5, 6]}).to_iterable_dataset()
    table = pa.concat_tables(concatenate_datasets([ds1, ds2], axis=1).with_format("arrow"))
    assert table.column_names == ["a", "b", "c"]
    assert table.to_pydict() == {"a": [1, 2], "b": [3, 4], "c": [5, 6]}


@require_torch
@require_tf
@require_jax
@pytest.mark.parametrize(
    "format_type", [None, "torch", "python", "tf", "tensorflow", "np", "numpy", "jax", "arrow", "pd", "pandas"]
)
def test_concatenate_datasets_with_format(dataset: IterableDataset, format_type):
    formatted_dataset = dataset.with_format(format_type)
    concatenated_dataset = concatenate_datasets([formatted_dataset])
    assert concatenated_dataset._formatting.format_type == get_format_type_from_alias(format_type)


@pytest.mark.parametrize(
    "probas, seed, expected_length, stopping_strategy",
    [
        (None, None, 3 * (DEFAULT_N_EXAMPLES - 1) + 1, "first_exhausted"),
        ([1, 0, 0], None, DEFAULT_N_EXAMPLES, "first_exhausted"),
        ([0, 1, 0], None, DEFAULT_N_EXAMPLES, "first_exhausted"),
        ([0.2, 0.5, 0.3], 42, None, "first_exhausted"),
        ([0.1, 0.1, 0.8], 1337, None, "first_exhausted"),
        ([0.5, 0.2, 0.3], 101010, None, "first_exhausted"),
        (None, None, 3 * DEFAULT_N_EXAMPLES, "all_exhausted"),
        ([0.2, 0.5, 0.3], 42, None, "all_exhausted"),
        ([0.1, 0.1, 0.8], 1337, None, "all_exhausted"),
        ([0.5, 0.2, 0.3], 101010, None, "all_exhausted"),
    ],
)
def test_interleave_datasets(dataset: IterableDataset, probas, seed, expected_length, stopping_strategy):
    d1 = dataset
    d2 = dataset.map(lambda x: {"id+1": x["id"] + 1, **x})
    d3 = dataset.with_format("python")
    datasets = [d1, d2, d3]

    merged_dataset = interleave_datasets(
        datasets, probabilities=probas, seed=seed, stopping_strategy=stopping_strategy
    )

    def fill_default(example):
        return {"id": None, "id+1": None, **example}

    # Check the examples iterable
    assert isinstance(
        merged_dataset._ex_iterable, (CyclingMultiSourcesExamplesIterable, RandomlyCyclingMultiSourcesExamplesIterable)
    )
    # Check that it is deterministic
    if seed is not None:
        merged_dataset2 = interleave_datasets(
            [d1, d2, d3], probabilities=probas, seed=seed, stopping_strategy=stopping_strategy
        )
        assert list(merged_dataset) == list(merged_dataset2)
    # Check features
    assert merged_dataset.features == Features({"id": Value("int64"), "id+1": Value("int64")})
    # Check first example
    if seed is not None:
        rng = np.random.default_rng(seed)
        i = next(iter(cycle(rng.choice(len(datasets), size=1000, p=probas))))
        assert next(iter(merged_dataset)) == fill_default(next(iter(datasets[i])))
    else:
        assert any(next(iter(merged_dataset)) == fill_default(next(iter(dataset))) for dataset in datasets)
    # Compute length it case it's random
    if expected_length is None:
        expected_length = 0
        counts = np.array([len(list(d)) for d in datasets])
        bool_strategy_func = np.all if stopping_strategy == "all_exhausted" else np.any
        rng = np.random.default_rng(seed)
        for i in cycle(rng.choice(len(datasets), size=1000, p=probas)):
            counts[i] -= 1
            expected_length += 1
            if bool_strategy_func(counts <= 0):
                break
    # Check length
    assert len(list(merged_dataset)) == expected_length


def test_interleave_datasets_with_features(
    dataset: IterableDataset,
):
    features = Features(
        {
            "id": Value("int64"),
            "label": ClassLabel(names=["negative", "positive"]),
        }
    )
    ex_iterable = ExamplesIterable(generate_examples_fn, {"label": 0})
    dataset_with_features = IterableDataset(ex_iterable, info=DatasetInfo(features=features))

    merged_dataset = interleave_datasets([dataset, dataset_with_features])
    assert merged_dataset.features == features


def test_interleave_datasets_with_oversampling():
    # Test hardcoded results
    d1 = IterableDataset(ExamplesIterable((lambda: (yield from [(i, {"a": i}) for i in [0, 1, 2]])), {}))
    d2 = IterableDataset(ExamplesIterable((lambda: (yield from [(i, {"a": i}) for i in [10, 11, 12, 13]])), {}))
    d3 = IterableDataset(ExamplesIterable((lambda: (yield from [(i, {"a": i}) for i in [20, 21, 22, 23, 24]])), {}))

    expected_values = [0, 10, 20, 1, 11, 21, 2, 12, 22, 0, 13, 23, 1, 10, 24]

    # Check oversampling strategy without probabilities
    assert [x["a"] for x in interleave_datasets([d1, d2, d3], stopping_strategy="all_exhausted")] == expected_values

    # Check oversampling strategy with probabilities
    expected_values = [20, 0, 21, 10, 1, 22, 23, 24, 2, 0, 1, 20, 11, 21, 2, 0, 12, 1, 22, 13]

    values = [
        x["a"]
        for x in interleave_datasets(
            [d1, d2, d3], probabilities=[0.5, 0.2, 0.3], seed=42, stopping_strategy="all_exhausted"
        )
    ]

    assert values == expected_values


@require_torch
def test_with_format_torch(dataset_with_several_columns: IterableDataset):
    import torch

    dset = dataset_with_several_columns.with_format(type="torch")
    example = next(iter(dset))
    batch = next(iter(dset.iter(batch_size=3)))
    assert len(example) == 3
    assert isinstance(example["id"], torch.Tensor)
    assert list(example["id"].shape) == []
    assert example["id"].item() == 0
    assert isinstance(batch["id"], torch.Tensor)
    assert isinstance(example["filepath"], list)
    assert isinstance(example["filepath"][0], str)
    assert example["filepath"][0] == "data0.txt"
    assert isinstance(batch["filepath"], list)
    assert isinstance(example["metadata"], dict)
    assert isinstance(example["metadata"]["sources"], list)
    assert isinstance(example["metadata"]["sources"][0], str)
    assert isinstance(batch["metadata"], list)


@require_tf
def test_with_format_tf(dataset_with_several_columns: IterableDataset):
    import tensorflow as tf

    dset = dataset_with_several_columns.with_format(type="tensorflow")
    example = next(iter(dset))
    batch = next(iter(dset.iter(batch_size=3)))
    assert isinstance(example["id"], tf.Tensor)
    assert list(example["id"].shape) == []
    assert example["id"].numpy().item() == 0
    assert isinstance(batch["id"], tf.Tensor)
    assert isinstance(example["filepath"], tf.Tensor)
    assert example["filepath"][0] == b"data0.txt"
    assert isinstance(batch["filepath"], tf.Tensor)
    assert isinstance(example["metadata"], dict)
    assert isinstance(example["metadata"]["sources"], tf.Tensor)
    assert isinstance(batch["metadata"], list)


def test_map_array_are_not_converted_back_to_lists(dataset: IterableDataset):
    def func(example):
        return {"array": np.array([1, 2, 3])}

    dset_test = dataset.map(func)
    example = next(iter(dset_test))
    # not aligned with Dataset.map because we don't convert back to lists after map()
    assert isinstance(example["array"], np.ndarray)


def test_formatted_map(dataset: IterableDataset):
    dataset = dataset.with_format("np")
    assert isinstance(next(dataset.iter(batch_size=3))["id"], np.ndarray)
    dataset = dataset.with_format(None)
    assert isinstance(next(dataset.iter(batch_size=3))["id"], list)

    def add_one_numpy(example):
        assert isinstance(example["id"], np.ndarray)
        return {"id": example["id"] + 1}

    dataset = dataset.with_format("np")
    dataset = dataset.map(add_one_numpy, batched=True)
    assert isinstance(next(dataset.iter(batch_size=3))["id"], np.ndarray)
    dataset = dataset.with_format(None)
    assert isinstance(next(dataset.iter(batch_size=3))["id"], list)


def test_format_from_arrow():
    python_arrow_extractor = Formatter.python_arrow_extractor
    numpy_arrow_extractor = Formatter.numpy_arrow_extractor

    with (
        patch.object(Formatter, "python_arrow_extractor") as mock_python_arrow_extractor,
        patch.object(Formatter, "numpy_arrow_extractor") as mock_numpy_arrow_extractor,
    ):
        mock_python_arrow_extractor.side_effect = python_arrow_extractor
        mock_numpy_arrow_extractor.side_effect = numpy_arrow_extractor

        def g():
            yield 0, pa.table({"a": range(10)})

        ds = IterableDataset(ArrowExamplesIterable(g, {}))
        ds = ds.with_format("np")
        ds = ds.map(lambda x: x, batched=True)
        next(iter(ds))

        # we do arrow -> numpy -> python
        mock_numpy_arrow_extractor.assert_called()
        # we don't do any arrow -> python
        mock_python_arrow_extractor.assert_not_called()


def test_format_arrow(dataset: IterableDataset):
    ds = dataset.with_format("arrow")
    assert isinstance(next(iter(ds)), pa.Table)
    assert isinstance(next(iter(ds.iter(batch_size=4))), pa.Table)
    assert len(next(iter(ds))) == 1
    assert len(next(iter(ds.iter(batch_size=4)))) == 4
    ds = ds.map(lambda t: t.append_column("new_col", pa.array([0] * len(t))))
    ds = ds.map(lambda t: t.append_column("new_col_batched", pa.array([1] * len(t))), batched=True)
    ds = ds.with_format(None)
    assert next(iter(ds)) == {**next(iter(dataset)), "new_col": 0, "new_col_batched": 1}


def test_format_pandas(dataset: IterableDataset):
    ds = dataset.with_format("pandas")
    assert isinstance(next(iter(ds)), pd.DataFrame)
    assert isinstance(next(iter(ds.iter(batch_size=4))), pd.DataFrame)
    assert len(next(iter(ds))) == 1
    assert len(next(iter(ds.iter(batch_size=4)))) == 4
    ds = ds.map(lambda df: df.assign(new_col=[0] * len(df)))
    ds = ds.map(lambda df: df.assign(new_col_batched=[1] * len(df)), batched=True)
    ds = ds.with_format(None)
    assert next(iter(ds)) == {**next(iter(dataset)), "new_col": 0, "new_col_batched": 1}


@require_polars
def test_format_polars(dataset: IterableDataset):
    import polars as pl

    ds = dataset.with_format("polars")
    assert isinstance(next(iter(ds)), pl.DataFrame)
    assert isinstance(next(iter(ds.iter(batch_size=4))), pl.DataFrame)
    assert len(next(iter(ds))) == 1
    assert len(next(iter(ds.iter(batch_size=4)))) == 4
    ds = ds.map(lambda df: df.with_columns(pl.Series([0] * len(df)).alias("new_col")))
    ds = ds.map(lambda df: df.with_columns(pl.Series([1] * len(df)).alias("new_col_batched")), batched=True)
    ds = ds.with_format(None)
    assert next(iter(ds)) == {**next(iter(dataset)), "new_col": 0, "new_col_batched": 1}


@pytest.mark.parametrize("num_shards1, num_shards2, num_workers", [(2, 1, 1), (2, 2, 2), (1, 3, 1), (4, 3, 3)])
def test_interleave_dataset_with_sharding(num_shards1, num_shards2, num_workers):
    from torch.utils.data import DataLoader

    ex_iterable1 = ExamplesIterable(generate_examples_fn, {"filepaths": [f"{i}-1.txt" for i in range(num_shards1)]})
    dataset1 = IterableDataset(ex_iterable1).with_format("torch")
    ex_iterable2 = ExamplesIterable(generate_examples_fn, {"filepaths": [f"{i}-2.txt" for i in range(num_shards2)]})
    dataset2 = IterableDataset(ex_iterable2).with_format("torch")

    dataset_merged = interleave_datasets([dataset1, dataset2], stopping_strategy="first_exhausted")
    assert dataset_merged.num_shards == min(num_shards1, num_shards2)
    dataloader = DataLoader(dataset_merged, batch_size=None, num_workers=num_workers)
    result = list(dataloader)
    expected_length = 2 * min(
        len([example for _, example in ex_iterable1]), len([example for _, example in ex_iterable2])
    )
    # some samples may be missing because the stopping strategy is applied per process
    assert expected_length - num_workers <= len(result) <= expected_length
    assert len(result) == len({str(x) for x in result})


def filter_func(batch):
    return batch["id"] == 4


def map_func(batch):
    batch["id"] *= 2
    return batch


def test_pickle_after_many_transforms(dataset_with_several_columns):
    dataset = dataset_with_several_columns
    dataset = dataset.remove_columns(["filepath"])
    dataset = dataset.take(5)
    dataset = dataset.map(map_func)
    dataset = dataset.shuffle()
    dataset = dataset.skip(1)
    dataset = dataset.filter(filter_func)
    dataset = dataset.add_column("additional_col", ["something"])
    dataset = dataset.rename_column("metadata", "metadata1")
    dataset = dataset.rename_columns({"id": "id1", "metadata1": "metadata2"})
    dataset = dataset.select_columns(["id1", "additional_col"])

    unpickled_dataset = pickle.loads(pickle.dumps(dataset))

    assert list(unpickled_dataset) == list(dataset)


@require_torchdata_stateful_dataloader
def test_resume_dataloader(dataset: IterableDataset):
    from torchdata.stateful_dataloader import StatefulDataLoader

    dl = StatefulDataLoader(dataset)
    remaining = []
    for i, x in enumerate(dl):
        if i == 2:
            state_dict = dl.state_dict()
        elif i > 2:
            remaining.append(x)
    dl = StatefulDataLoader(dataset)
    dl.load_state_dict(state_dict)
    assert remaining == list(dl)


@require_torchdata_stateful_dataloader
@pytest.mark.parametrize("num_workers", [0, 1, 2])
def test_resume_dataloader_twice(num_workers):
    from torchdata.stateful_dataloader import StatefulDataLoader

    ex_iterable = ExamplesIterable(generate_examples_fn, {"filepaths": [f"file{i}.txt" for i in range(4)]})
    dataset = IterableDataset(ex_iterable)

    def make_dataloader():
        return StatefulDataLoader(dataset, batch_size=None, num_workers=num_workers)

    all_examples = list(make_dataloader())

    # consume 2 examples, then checkpoint #1
    dl = make_dataloader()
    it = iter(dl)
    consumed = [next(it) for _ in range(2)]
    state_1 = dl.state_dict()

    # resume from #1, consume 2 more, then checkpoint #2 (taken from a resumed loader)
    dl = make_dataloader()
    dl.load_state_dict(state_1)
    it = iter(dl)
    consumed += [next(it) for _ in range(2)]
    state_2 = dl.state_dict()

    # resuming from #2 must continue from where it left off, not restart from the beginning
    dl = make_dataloader()
    dl.load_state_dict(state_2)
    remainder = list(dl)
    assert consumed + remainder == all_examples


@require_torchdata_stateful_dataloader
@pytest.mark.parametrize("num_workers", [0, 1])
def test_resume_dataloader_then_more_epochs(num_workers):
    from torchdata.stateful_dataloader import StatefulDataLoader

    ex_iterable = ExamplesIterable(generate_examples_fn, {"filepaths": [f"file{i}.txt" for i in range(4)]})

    def make_dataloader():
        return StatefulDataLoader(
            IterableDataset(ex_iterable), batch_size=None, num_workers=num_workers, persistent_workers=num_workers > 0
        )

    all_examples = list(make_dataloader())

    dl = make_dataloader()
    it = iter(dl)
    consumed = [next(it) for _ in range(2)]
    state_dict = dl.state_dict()
    del it

    dl = make_dataloader()
    dl.load_state_dict(state_dict)
    assert consumed + list(dl) == all_examples
    # the epochs after the resumed one start from the beginning
    assert list(dl) == all_examples
    assert list(dl) == all_examples


@require_torchdata_stateful_dataloader
@pytest.mark.parametrize("num_workers", [0, 2])
def test_resume_dataloader_shuffled(num_workers):
    from torchdata.stateful_dataloader import StatefulDataLoader

    ex_iterable = ExamplesIterable(generate_examples_fn, {"filepaths": [f"file{i}.txt" for i in range(4)]})
    dataset = IterableDataset(ex_iterable).shuffle(seed=42, buffer_size=10)

    def make_dataloader():
        return StatefulDataLoader(dataset, batch_size=None, num_workers=num_workers)

    dl = make_dataloader()
    it = iter(dl)
    consumed = [next(it) for _ in range(20)]
    state_dict = dl.state_dict()
    del it

    dl = make_dataloader()
    dl.load_state_dict(state_dict)
    remainder = list(dl)
    # examples in the shuffle buffers are lost when resuming, but nothing is yielded twice
    keys = [(x["filepath"], x["id"]) for x in consumed + remainder]
    assert len(remainder) > 0
    assert len(keys) == len(set(keys))


@pytest.mark.parametrize("consume", [1, 500, 1500])
@pytest.mark.parametrize("batched", [False, True])
def test_iterable_dataset_filter_resume_state_dict(consume, batched):
    # Resuming an arrow-backed `filter()` must not skip rows: the formatter reads one
    # example ahead instead of a whole arrow table, so state_dict() records the shard
    # position at the emitted example and resume replays every unemitted row exactly once.
    n = 2000
    filter_fn = (lambda batch: [True] * len(batch["a"])) if batched else (lambda example: True)
    ds = Dataset.from_dict({"a": list(range(n))}).to_iterable_dataset(num_shards=1).filter(filter_fn, batched=batched)
    it = iter(ds)
    seen = [next(it)["a"] for _ in range(consume)]
    state_dict = ds.state_dict()
    resumed = (
        Dataset.from_dict({"a": list(range(n))}).to_iterable_dataset(num_shards=1).filter(filter_fn, batched=batched)
    )
    resumed.load_state_dict(state_dict)
    rest = [example["a"] for example in resumed]
    assert seen + rest == list(range(n))


@pytest.mark.parametrize("num_shards", [1, 2, 3, 7])
def test_iterable_dataset_batch(num_shards: int):
    # Create a simple IterableDataset
    data = {"id": list(range(10)), "text": [f"Text {i}" for i in range(10)]}
    ds = IterableDataset.from_dict(data, num_shards=num_shards)

    # Test with batch_size=3, drop_last_batch=False
    batched_ds = ds.batch(batch_size=3, drop_last_batch=False)
    batches = list(batched_ds)

    assert len(batches) == 4  # 3 full batches and 1 partial batch
    for i, batch in enumerate(batches[:3]):  # Check full batches
        assert len(batch["id"]) == 3
        assert len(batch["text"]) == 3
        assert batch["id"] == [3 * i, 3 * i + 1, 3 * i + 2]
        assert batch["text"] == [f"Text {3 * i}", f"Text {3 * i + 1}", f"Text {3 * i + 2}"]

    # Check last partial batch
    assert len(batches[3]["id"]) == 1
    assert len(batches[3]["text"]) == 1
    assert batches[3]["id"] == [9]
    assert batches[3]["text"] == ["Text 9"]

    # Test with batch_size=3, drop_last_batch=True
    batched_ds = ds.batch(batch_size=3, drop_last_batch=True)
    batches = list(batched_ds)

    assert len(batches) == 3  # Only full batches
    for i, batch in enumerate(batches):
        assert len(batch["id"]) == 3
        assert len(batch["text"]) == 3
        assert batch["id"] == [3 * i, 3 * i + 1, 3 * i + 2]
        assert batch["text"] == [f"Text {3 * i}", f"Text {3 * i + 1}", f"Text {3 * i + 2}"]

    # Test with batch_size=4 (doesn't evenly divide dataset size)
    batched_ds = ds.batch(batch_size=4, drop_last_batch=False)
    batches = list(batched_ds)

    assert len(batches) == 3  # 2 full batches and 1 partial batch
    for i, batch in enumerate(batches[:2]):  # Check full batches
        assert len(batch["id"]) == 4
        assert len(batch["text"]) == 4
        assert batch["id"] == [4 * i, 4 * i + 1, 4 * i + 2, 4 * i + 3]
        assert batch["text"] == [f"Text {4 * i}", f"Text {4 * i + 1}", f"Text {4 * i + 2}", f"Text {4 * i + 3}"]

    # Check last partial batch
    assert len(batches[2]["id"]) == 2
    assert len(batches[2]["text"]) == 2
    assert batches[2]["id"] == [8, 9]
    assert batches[2]["text"] == ["Text 8", "Text 9"]

    # Test with features
    batched_ds = ds._resolve_features().batch(batch_size=3)
    batches = list(batched_ds)

    assert batched_ds.features is not None
    assert len(batches) == 4  # 3 full batches and 1 partial batch
    for i, batch in enumerate(batches[:1]):
        assert len(batch["id"]) == 3
        assert len(batch["text"]) == 3
        assert batch["id"] == [3 * i, 3 * i + 1, 3 * i + 2]
        assert batch["text"] == [f"Text {3 * i}", f"Text {3 * i + 1}", f"Text {3 * i + 2}"]


def test_iterable_dataset_batch_by_column_survives_resharding():
    # Re-creating the iterable (shard / shuffle / split_by_node, e.g. inside torch DataLoader
    # workers) must keep accumulating whole groups instead of crashing with a missing
    # tables_accumulator argument (regression test).
    data = {
        "id": list(range(10)),
        "category": ["A"] * 5 + ["B"] * 5,
    }
    ds = IterableDataset.from_dict(data, num_shards=2)
    batched_ds = ds.batch(by_column="category")

    sharded = [batch["category"][0] for i in range(2) for batch in batched_ds.shard(num_shards=2, index=i)]
    assert sorted(sharded) == ["A", "B"]

    shuffled = list(batched_ds.shuffle(seed=0, buffer_size=2))
    assert sorted(batch["category"][0] for batch in shuffled) == ["A", "B"]
    assert all(len(set(batch["category"])) == 1 for batch in shuffled)


@pytest.mark.parametrize("num_shards", [1, 2, 3, 7, 10])
def test_iterable_dataset_batch_by_column(num_shards: int):
    # Create a Dataset with a column to group by
    data = {
        "id": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
        "category": ["A", "A", "B", "B", "B", "C", "B", "B", "B", "B"],
        "value": [10, 20, 30, 40, 50, 60, 70, 80, 90, 100],
    }
    ds = IterableDataset.from_dict(data, num_shards=num_shards)

    # Test batching by a single column
    batched_ds = ds.batch(by_column="category")
    batches = list(batched_ds)

    # Should have 4 batches (one for each series of the same category)
    assert len(batches) == 4

    # Check first batch (category A)
    assert batches[0]["id"] == [1, 2]
    assert batches[0]["category"] == ["A", "A"]
    assert batches[0]["value"] == [10, 20]

    # Check second batch (category B)
    assert batches[1]["id"] == [3, 4, 5]
    assert batches[1]["category"] == ["B", "B", "B"]
    assert batches[1]["value"] == [30, 40, 50]

    # Check third batch (category C)
    assert batches[2]["id"] == [6]
    assert batches[2]["category"] == ["C"]
    assert batches[2]["value"] == [60]

    # Check fourth batch (category B again)
    assert batches[3]["id"] == [7, 8, 9, 10]
    assert batches[3]["category"] == ["B", "B", "B", "B"]
    assert batches[3]["value"] == [70, 80, 90, 100]

    # Test batching by multiple columns
    data_multi = {
        "id": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
        "category": ["A", "A", "B", "B", "B", "C", "B", "B", "B", "B"],
        "subcategory": ["X", "X", "Y", "Y", "Z", "X", "Y", "Y", "Y", "Y"],
        "value": [10, 20, 30, 40, 50, 60, 70, 80, 90, 100],
    }
    ds_multi = IterableDataset.from_dict(data_multi, num_shards=num_shards)

    # Batch by both category and subcategory
    batched_ds_multi = ds_multi.batch(by_column=["category", "subcategory"])
    batches_multi = list(batched_ds_multi)

    # Should have 4 batches (A-X, B-Y, B-Z, C-X, B-Y again)
    assert len(batches_multi) == 5

    # Check first batch (category A, subcategory X)
    assert batches_multi[0]["id"] == [1, 2]
    assert batches_multi[0]["category"] == ["A", "A"]
    assert batches_multi[0]["subcategory"] == ["X", "X"]
    assert batches_multi[0]["value"] == [10, 20]

    # Check second batch (category B, subcategory Y)
    assert batches_multi[1]["id"] == [3, 4]
    assert batches_multi[1]["category"] == ["B", "B"]
    assert batches_multi[1]["subcategory"] == ["Y", "Y"]
    assert batches_multi[1]["value"] == [30, 40]

    # Check third batch (category B, subcategory Z)
    assert batches_multi[2]["id"] == [5]
    assert batches_multi[2]["category"] == ["B"]
    assert batches_multi[2]["subcategory"] == ["Z"]
    assert batches_multi[2]["value"] == [50]

    # Check fourth batch (category C, subcategory X)
    assert batches_multi[3]["id"] == [6]
    assert batches_multi[3]["category"] == ["C"]
    assert batches_multi[3]["subcategory"] == ["X"]
    assert batches_multi[3]["value"] == [60]

    # Check fifth batch (category B, subcategory Y again)
    assert batches_multi[4]["id"] == [7, 8, 9, 10]
    assert batches_multi[4]["category"] == ["B", "B", "B", "B"]
    assert batches_multi[4]["subcategory"] == ["Y", "Y", "Y", "Y"]
    assert batches_multi[4]["value"] == [70, 80, 90, 100]

    # Test batching by column with batch_size parameter
    # Create a dataset where one category has more elements than batch_size
    data_with_large_category = {
        "id": list(range(1, 11)),  # 10 items
        "category": ["A"] * 7 + ["B"] * 3,  # 7 items in category A, 3 in category B
        "value": list(range(10, 20)),
    }
    ds_large_category = IterableDataset.from_dict(data_with_large_category, num_shards=num_shards)

    # Batch by category with a small batch_size
    # The batch_size should only be used for buffering, not for limiting the final batch sizes
    batched_ds_with_buffer = ds_large_category.batch(by_column="category", batch_size=3)
    batches_with_buffer = list(batched_ds_with_buffer)

    # Should still have 2 batches (one for each category), regardless of batch_size
    assert len(batches_with_buffer) == 2

    # Check first batch (category A) - should contain all 7 items despite batch_size=3
    assert batches_with_buffer[0]["id"] == list(range(1, 8))
    assert batches_with_buffer[0]["category"] == ["A"] * 7
    assert batches_with_buffer[0]["value"] == list(range(10, 17))

    # Check second batch (category B) - should contain all 3 items
    assert batches_with_buffer[1]["id"] == list(range(8, 11))
    assert batches_with_buffer[1]["category"] == ["B"] * 3
    assert batches_with_buffer[1]["value"] == list(range(17, 20))

    # Check that state_dict() / load_state_dict() works
    for batch_size in [1, 2, 3, 7, 10, 20]:
        assert_load_state_dict_resumes_arrow_iteration(
            batched_ds._prepare_ex_iterable_for_iteration(batch_size=batch_size)
        )
        assert_load_state_dict_resumes_arrow_iteration(
            batched_ds_multi._prepare_ex_iterable_for_iteration(batch_size=batch_size)
        )
        assert_load_state_dict_resumes_arrow_iteration(
            batched_ds_with_buffer._prepare_ex_iterable_for_iteration(batch_size=batch_size)
        )


@pytest.mark.parametrize("format_type", ["pyarrow", "pandas"])
@pytest.mark.parametrize("arrow_backed", [False, True])
def test_iterable_dataset_batch_with_table_format(format_type, arrow_backed):
    if arrow_backed:
        ds = IterableDataset.from_dict({"a": [1, 2, 3, 4]})
    else:
        ds = IterableDataset.from_generator(lambda: ({"a": i} for i in range(1, 5)))

    left = list(ds.with_format(format_type).batch(2))
    right = list(ds.batch(2).with_format(format_type))

    assert len(left) == len(right) == 2
    assert all(type(lhs) is type(rhs) for lhs, rhs in zip(left, right))
    assert [_normalize_batched_output(batch) for batch in left] == [
        _normalize_batched_output(batch) for batch in right
    ]


@require_polars
def test_iterable_dataset_batch_with_polars_format():
    ds = IterableDataset.from_dict({"a": [1, 2, 3, 4]})

    left = list(ds.with_format("polars").batch(2))
    right = list(ds.batch(2).with_format("polars"))

    assert len(left) == len(right) == 2
    assert [_normalize_batched_output(batch) for batch in left] == [
        _normalize_batched_output(batch) for batch in right
    ]


def _indexed_iterable(n=12, num_shards=3):
    return Dataset.from_dict(
        {
            "i": list(range(n)),
            "f": [j / 2 for j in range(n)],
            "s": [f"r{j}" for j in range(n)],
        }
    ).to_iterable_dataset(num_shards=num_shards)


@pytest.mark.parametrize("batch_size", [2, 5])
def test_iterable_dataset_batch_numpy_format_keeps_dtypes(batch_size):
    """`.batch(n)` must agree with `.iter(batch_size=n)`, which groups the same rows the same way.

    Batching through a Python transpose hands `NumpyFormatter._consolidate` a list of numpy
    scalars. Those are `np.number` rather than `np.ndarray`, so the `np.stack` branch never
    fires and every column came back as `dtype=object`.
    """
    ds = _indexed_iterable().with_format("numpy")

    batched = list(ds.batch(batch_size=batch_size))
    oracle = list(ds.iter(batch_size=batch_size))

    assert len(batched) == len(oracle)
    for got, want in zip(batched, oracle):
        assert sorted(got) == sorted(want)
        for column in ("i", "f"):
            assert got[column].dtype == want[column].dtype, column
            assert got[column].dtype != object, column
            assert got[column].shape == want[column].shape, column
            assert np.array_equal(got[column], want[column]), column


def test_iterable_dataset_batch_numpy_format_ragged_last_batch():
    ds = _indexed_iterable(n=10).with_format("numpy")

    batched = list(ds.batch(batch_size=4))

    assert [len(batch["i"]) for batch in batched] == [4, 4, 2]
    assert all(batch["i"].dtype != object for batch in batched)
    assert np.array_equal(np.concatenate([batch["i"] for batch in batched]), np.arange(10))


def test_iterable_dataset_batch_numpy_format_drop_last_batch():
    ds = _indexed_iterable(n=10).with_format("numpy")

    batched = list(ds.batch(batch_size=4, drop_last_batch=True))

    assert [len(batch["i"]) for batch in batched] == [4, 4]
    assert all(batch["i"].dtype != object for batch in batched)


@require_torch
@pytest.mark.parametrize("batch_size", [2, 5])
def test_iterable_dataset_batch_torch_format_matches_iter(batch_size):
    import torch

    ds = _indexed_iterable().with_format("torch")

    batched = list(ds.batch(batch_size=batch_size))
    oracle = list(ds.iter(batch_size=batch_size))

    assert len(batched) == len(oracle)
    for got, want in zip(batched, oracle):
        for column in ("i", "f"):
            assert got[column].dtype == want[column].dtype, column
            assert torch.equal(got[column], want[column]), column


def test_iterable_dataset_batch_without_format_is_unchanged():
    """An unformatted dataset has no formatter to mistype, so it keeps the Python transpose."""
    ds = _indexed_iterable(n=6, num_shards=2)

    batched = list(ds.batch(batch_size=2))

    assert len(batched) == 3
    assert all(isinstance(batch["i"], list) for batch in batched)
    assert [batch["i"] for batch in batched] == [[0, 1], [2, 3], [4, 5]]


def test_iterable_dataset_batch_numpy_format_survives_state_dict_roundtrip():
    ds = _indexed_iterable(n=12).with_format("numpy").batch(batch_size=4)

    it = iter(ds)
    next(it)
    state = ds.state_dict()

    resumed = _indexed_iterable(n=12).with_format("numpy").batch(batch_size=4)
    resumed.load_state_dict(state)
    rest = list(resumed)

    assert [len(batch["i"]) for batch in rest] == [4, 4]
    assert all(batch["i"].dtype != object for batch in rest)
    assert np.array_equal(np.concatenate([batch["i"] for batch in rest]), np.arange(4, 12))


def test_iterable_dataset_batch_numpy_format_after_python_map_keeps_dtypes():
    ds = _indexed_iterable(n=6).with_format("numpy").map(lambda x: {"i": x["i"] + 1, "b": x["i"] > 2})

    batched = list(ds.batch(batch_size=3))
    oracle = list(ds.iter(batch_size=3))

    assert len(batched) == len(oracle) == 2
    for got, want in zip(batched, oracle):
        for column in ("i", "b"):
            assert got[column].dtype == want[column].dtype, column
            assert got[column].dtype != object, column
            assert np.array_equal(got[column], want[column]), column


@pytest.mark.parametrize("fmt", ["numpy", "torch"])
def test_iterable_dataset_batch_formatted_python_iterable_nullable_and_empty_lists(fmt):
    if fmt == "torch" and not config.TORCH_AVAILABLE:
        pytest.skip("requires torch")
    data = [
        {"x": None, "lst": [], "y": 1},
        {"x": 10, "lst": [1, 2], "y": 2},
    ]
    ds = IterableDataset.from_generator(lambda: (r for r in data)).with_format(fmt)

    batched = list(ds.batch(batch_size=2))
    oracle = list(ds.iter(batch_size=2))

    assert len(batched) == len(oracle) == 1
    assert batched[0]["x"][0] is None
    assert int(batched[0]["x"][1]) == 10
    assert list(batched[0]["lst"][0]) == []
    assert [int(v) for v in batched[0]["lst"][1]] == [1, 2]


@dataclass
class DecodableFeature:
    decode_example_num_calls = 0

    def __init__(self):
        self.decode = True

    def decode_example(self, example, token_per_repo_id=None):
        type(self).decode_example_num_calls += 1
        return "decoded" if self.decode else example

    def __call__(self):
        return pa.string()


def test_decode():
    data = [{"i": str(i)} for i in range(10)]
    features = Features({"i": DecodableFeature()})
    ds = IterableDataset.from_generator(lambda: (x for x in data), features=features)
    assert next(iter(ds)) == {"i": "decoded"}
    assert DecodableFeature.decode_example_num_calls == 1
    ds = ds.decode(False)
    assert next(iter(ds)) == {"i": "0"}
    assert DecodableFeature.decode_example_num_calls == 1
    ds = ds.decode(True)
    assert next(iter(ds)) == {"i": "decoded"}
    assert DecodableFeature.decode_example_num_calls == 2
    calls_before_threaded = DecodableFeature.decode_example_num_calls
    ds = ds.decode(num_threads=1)
    assert next(iter(ds)) == {"i": "decoded"}
    # the yielded example is decoded once, and the thread pool may also have decoded the next example in advance
    assert calls_before_threaded + 1 <= DecodableFeature.decode_example_num_calls <= calls_before_threaded + 2


@dataclass
class SlowDecodableFeature:
    """Decodable feature whose decoding gets faster with the example index, so examples finish out of order."""

    decoded_indexes: ClassVar[list[int]] = []

    def __init__(self):
        self.decode = True

    def decode_example(self, example, token_per_repo_id=None):
        index = int(example)
        # the first examples take the longest to decode: they are yielded last among the ones in flight
        time.sleep(max(0.0, (10 - index)) / 100)
        SlowDecodableFeature.decoded_indexes.append(index)
        return f"decoded-{index}"

    def __call__(self):
        return pa.string()


def test_decode_num_threads():
    SlowDecodableFeature.decoded_indexes.clear()
    features = Features({"i": SlowDecodableFeature()})
    ds = IterableDataset.from_generator(lambda: ({"i": str(i)} for i in range(20)), features=features)
    expected = [f"decoded-{i}" for i in range(20)]
    # multithreaded decoding must not reorder examples, even though they finish out of order
    assert [x["i"] for x in ds.decode(num_threads=8)] == expected
    assert [x["i"] for x in ds.decode(num_threads=0)] == expected
    assert SlowDecodableFeature.decoded_indexes != list(range(20)), "the test data must decode out of order"


def test_decode_num_threads_can_be_reconfigured():
    features = Features({"i": DecodableFeature()})
    ds = IterableDataset.from_generator(lambda: ({"i": str(i)} for i in range(10)), features=features)
    expected = [{"i": "decoded"} for _ in range(10)]
    not_decoded = [{"i": str(i)} for i in range(10)]
    # decoding is configured once: calling `.decode()` again replaces the previous decoding configuration
    assert list(ds.decode(num_threads=2)) == expected
    assert list(ds.decode(num_threads=2).decode(num_threads=4)) == expected
    assert list(ds.decode(num_threads=2).decode()) == expected
    # a reconfiguration from threaded to sequential decoding must keep decoding the examples
    assert list(ds.decode(num_threads=2).decode(num_threads=0)) == expected
    assert list(ds.decode(num_threads=2).decode(False)) == not_decoded
    assert list(ds.decode(False).decode(num_threads=2)) == expected


@pytest.mark.parametrize("decode_kwargs", [{"enable": False}, {"num_threads": 4}])
def test_decode_reconfiguration_preserves_active_iterator(monkeypatch, decode_kwargs):
    started = {"1": Event(), "2": Event()}
    release = Event()

    def decode_example(self, example, token_per_repo_id=None):
        if example in started:
            started[example].set()
            assert release.wait(timeout=10), "decoding workers were not released"
        return f"decoded-{example}"

    monkeypatch.setattr(DecodableFeature, "decode_example", decode_example)
    features = Features({"i": DecodableFeature()})
    ds = IterableDataset.from_generator(lambda: ({"i": str(i)} for i in range(6)), features=features)
    ds = ds.decode(num_threads=2)
    iterator = iter(ds)
    reconfigured = None
    try:
        assert next(iterator) == {"i": "decoded-0"}
        # Hold both workers while another example waits in the decoding queue.
        assert all(event.wait(timeout=10) for event in started.values())
        reconfigured = ds.decode(**decode_kwargs)
        release.set()
        assert list(iterator) == [{"i": f"decoded-{i}"} for i in range(1, 6)]
        expected = [{"i": str(i) if decode_kwargs.get("enable") is False else f"decoded-{i}"} for i in range(6)]
        assert list(reconfigured) == expected
    finally:
        release.set()
        iterator.close()
        ds._ex_iterable.decoding_pool.shutdown()
        if reconfigured is not None and isinstance(reconfigured._ex_iterable, MappedExamplesIterable):
            reconfigured._ex_iterable.decoding_pool.shutdown()


def _gen_decodable_examples():
    yield from ({"i": str(i)} for i in range(10))


def test_decode_num_threads_is_picklable():
    # threaded decoding must not make the dataset unpicklable, e.g. for `to_torch(num_workers=...)`
    features = Features({"i": DecodableFeature()})
    ds = IterableDataset.from_generator(_gen_decodable_examples, features=features)
    ds = pickle.loads(pickle.dumps(ds.decode(num_threads=2)))
    assert [x["i"] for x in ds] == ["decoded"] * 10


@dataclass
class TokenRecordingDecodableFeature:
    """Decodable feature that records the `token_per_repo_id` it is decoded with."""

    seen_token_per_repo_id: ClassVar[list] = []

    def __init__(self):
        self.decode = True

    def decode_example(self, example, token_per_repo_id=None):
        TokenRecordingDecodableFeature.seen_token_per_repo_id.append(token_per_repo_id)
        return example

    def __call__(self):
        return pa.string()


def test_decode_num_threads_passes_token_per_repo_id():
    # media files of private or gated repositories can only be read with the token that was used to load the dataset
    TokenRecordingDecodableFeature.seen_token_per_repo_id.clear()
    features = Features({"i": TokenRecordingDecodableFeature()})
    ds = IterableDataset.from_generator(_gen_decodable_examples, features=features)
    ds._token_per_repo_id = {"repo_id": "token"}
    next(iter(ds.decode(num_threads=2)))
    assert TokenRecordingDecodableFeature.seen_token_per_repo_id[0] == {"repo_id": "token"}


@dataclass
class CachingRecordingDecodableFeature:
    """Decodable feature that records the `caching` value it is decoded with."""

    seen_caching: ClassVar[list] = []

    def __init__(self):
        self.decode = True

    def decode_example(self, example, token_per_repo_id=None, caching=None):
        CachingRecordingDecodableFeature.seen_caching.append(caching)
        return "decoded" if self.decode else example

    def __call__(self):
        return pa.string()


def test_decode_caching_passes_caching_to_decode_example():
    # files shared by many examples (e.g. one video file read at different timestamps by many rows) are read
    # through the shared block cache, so each block is downloaded only once
    CachingRecordingDecodableFeature.seen_caching.clear()
    features = Features({"i": CachingRecordingDecodableFeature()})
    ds = IterableDataset.from_generator(_gen_decodable_examples, features=features)
    assert next(iter(ds.decode(num_threads=2, caching="sharedblockcache"))) == {"i": "decoded"}
    assert CachingRecordingDecodableFeature.seen_caching[0] == "sharedblockcache"


def test_decode_caching_without_threads_passes_caching_to_decode_example():
    CachingRecordingDecodableFeature.seen_caching.clear()
    features = Features({"i": CachingRecordingDecodableFeature()})
    ds = IterableDataset.from_generator(_gen_decodable_examples, features=features)
    assert next(iter(ds.decode(num_threads=0, caching="sharedblockcache"))) == {"i": "decoded"}
    assert CachingRecordingDecodableFeature.seen_caching[0] == "sharedblockcache"


def test_decode_caching_reconfiguration_replaces_the_caching_step():
    # examples must be decoded exactly once: reconfiguring decoding must drop a previous caching step, threaded or not
    CachingRecordingDecodableFeature.seen_caching.clear()
    features = Features({"i": CachingRecordingDecodableFeature()})
    ds = IterableDataset.from_generator(_gen_decodable_examples, features=features)
    ds = ds.decode(num_threads=0, caching="sharedblockcache").decode(num_threads=0)
    assert [x["i"] for x in ds] == ["decoded"] * 10
    assert CachingRecordingDecodableFeature.seen_caching == [None] * 10


def test_decode_caching_invalid():
    features = Features({"i": CachingRecordingDecodableFeature()})
    ds = IterableDataset.from_generator(_gen_decodable_examples, features=features)
    with pytest.raises(ValueError, match="Unknown caching filesystem"):
        ds.decode(caching="simplecache")
    with pytest.raises(ValueError, match="only useful when decoding is enabled"):
        ds.decode(False, caching="sharedblockcache")


############################
#
#   IterableColumn tests
#
############################


class TestIterableColumn:
    def test_simple_getitem(self):
        def gen():
            yield {"text": "Good", "label": 0}
            yield {"text": "Bad", "label": 1}

        ds = IterableDataset.from_generator(gen)
        texts = ds["text"]
        assert isinstance(texts, IterableColumn)

        first_pass = list(texts)
        assert first_pass == ["Good", "Bad"]
        second_pass = list(texts)
        assert second_pass == ["Good", "Bad"]

    def test_chained_getitem(self):
        def gen():
            yield {"sample": {"text": "Good", "label": 0}}
            yield {"sample": {"text": "Bad", "label": 1}}

        ds = IterableDataset.from_generator(gen)
        texts = ds["sample"]["text"]
        assert isinstance(texts, IterableColumn)

        first_pass = list(texts)
        assert first_pass == ["Good", "Bad"]
        second_pass = list(texts)
        assert second_pass == ["Good", "Bad"]

    def test_getitem_for_batched_dataset(self):
        data = [
            {"text": "Good", "label": 0},
            {"text": "Bad", "label": 1},
            {"text": "Good again", "label": 0},
            {"text": "Bad again", "label": 1},
        ]

        def gen():
            yield from data

        ds = IterableDataset.from_generator(gen).batch(batch_size=2)
        texts = ds["text"]
        assert isinstance(texts, IterableColumn)
        assert list(texts) == [["Good", "Bad"], ["Good again", "Bad again"]]


def _gen_order_depends_on_process(shards):
    # Yields its rows in a different order outside the test's own process, like a source whose order depends on
    # per-process state (hash randomization, scheduling).
    for shard in shards:
        rows = list(range(shard * 10, shard * 10 + 10))
        if os.getpid() != int(os.environ["DATASETS_TEST_PARENT_PID"]):
            rows.reverse()
        yield from ({"id": i} for i in rows)


def test_iterable_dataset_push_to_hub_more_shards_with_process_dependent_order(offline_parquet_uploads, monkeypatch):
    # Every input shard is read once by a single process, so the order it is read in cannot lead to rows being
    # duplicated or dropped.
    monkeypatch.setenv("DATASETS_TEST_PARENT_PID", str(os.getpid()))
    dataset = IterableDataset.from_generator(
        _gen_order_depends_on_process, gen_kwargs={"shards": list(range(4))}, features=Features({"id": Value("int64")})
    )
    push_parquet_shards_offline(dataset, num_shards=8, num_proc=2)
    files = sorted(offline_parquet_uploads.glob("*.parquet"))
    rows = [i for file in files for i in pq.read_table(file)["id"].to_pylist()]
    assert len(files) == 8 and sorted(rows) == list(range(40))


def test_iterable_dataset_push_to_hub_more_shards_keeps_iteration_state(offline_parquet_uploads):
    dataset = IterableDataset.from_generator(
        lambda: ({"id": i} for i in range(10)), features=Features({"id": Value("int64")})
    ).skip(1)
    iterator = iter(dataset)
    assert next(iterator)["id"] == 1
    push_parquet_shards_offline(dataset, num_shards=3)
    assert next(iterator)["id"] == 2
    dataset.load_state_dict(dataset.state_dict())
    assert next(iter(dataset))["id"] == 3


def test_iterable_dataset_push_to_hub_more_shards_with_unpicklable_source(offline_parquet_uploads, tmp_path):
    path = tmp_path / "x.txt"
    path.write_text("0\n1\n2\n3\n4\n5\n")
    with open(path) as file_handle:
        dataset = IterableDataset.from_generator(
            _gen_lines_from_handle, gen_kwargs={"fh": file_handle}, features=Features({"id": Value("int64")})
        )
        push_parquet_shards_offline(dataset, num_shards=2)
    files = sorted(offline_parquet_uploads.glob("*.parquet"))
    assert [pq.read_table(file)["id"].to_pylist() for file in files] == [[0, 2, 4], [1, 3, 5]]


def _gen_lines_from_handle(fh):
    for line in fh:
        yield {"id": int(line)}


def _push_iterable_parquet_shards_with_threads(dataset, num_shards, num_threads, embed_external_files=False):
    return dataset._push_parquet_shards_to_hub(
        resolved_output_path=HfFileSystemResolvedRepositoryPath(
            repo_type="dataset", repo_id="user/dataset", revision="main", path_in_repo=""
        ),
        data_dir="data",
        split="train",
        token=None,
        create_pr=False,
        max_shard_size=None,
        num_shards=num_shards,
        embed_external_files=embed_external_files,
        num_proc=None,
        num_threads=num_threads,
    )


@pytest.mark.parametrize(
    "source_shards, num_shards, expected_max_concurrent",
    [(1, 3, 1), (3, 7, 3), (4, 2, 2), (4, 4, 3), (2, 7, 2), (5, 3, 3)],
)
def test_iterable_dataset_push_to_hub_with_threads_uploads_the_same_shards(
    recorded_parquet_uploads, source_shards, num_shards, expected_max_concurrent
):
    dataset = Dataset.from_dict({"id": list(range(20))}).to_iterable_dataset(num_shards=source_shards)
    uploads, max_concurrent = {}, {}
    for num_threads in (0, 3):
        recorded_parquet_uploads.files.clear()
        recorded_parquet_uploads.max_concurrent = 0
        additions, _, _, split_info, _ = _push_iterable_parquet_shards_with_threads(dataset, num_shards, num_threads)
        uploads[num_threads] = dict(recorded_parquet_uploads.files)
        max_concurrent[num_threads] = recorded_parquet_uploads.max_concurrent
        assert sorted(addition.path_in_repo for addition in additions) == sorted(uploads[num_threads])
        assert split_info.num_examples == 20
    assert sorted(uploads[0]) == [f"data/train-{i:05d}-of-{num_shards:05d}.parquet" for i in range(num_shards)]
    assert uploads[3] == uploads[0]
    assert max_concurrent[0] == 1
    # each thread handles whole input shards
    assert max_concurrent[3] == expected_max_concurrent


def test_iterable_dataset_push_to_hub_with_threads_embeds_image_and_audio_files(recorded_parquet_uploads, tmp_path):
    data_dir = Path(__file__).parent / "features" / "data"
    image_files = [data_dir / "test_image_rgb.jpg", data_dir / "test_image_rgba.png"]
    audio_files = [
        data_dir / "test_audio_44100.wav",
        data_dir / "test_audio_16000.mp3",
        data_dir / "test_audio_44100.mp3",
    ]
    num_rows = 6
    features = Features({"image": Image(), "audio": Audio()})
    dataset = (
        Dataset.from_dict(
            {
                "image": [str(image_files[i % len(image_files)]) for i in range(num_rows)],
                "audio": [str(audio_files[i % len(audio_files)]) for i in range(num_rows)],
            }
        )
        .cast(features)  # casting the paths doesn't need Pillow or torchcodec, unlike encoding them
        .to_iterable_dataset(num_shards=3)
    )
    uploads = {}
    for num_threads in (0, 3):
        recorded_parquet_uploads.files.clear()
        _push_iterable_parquet_shards_with_threads(
            dataset, num_shards=3, num_threads=num_threads, embed_external_files=True
        )
        uploads[num_threads] = dict(recorded_parquet_uploads.files)
    assert uploads[3] == uploads[0]

    # load the uploaded shards back: each row has the bytes of its own image and audio file
    paths = []
    for path_in_repo, content in sorted(uploads[3].items()):
        paths.append(tmp_path / os.path.basename(path_in_repo))
        paths[-1].write_bytes(content)
    reloaded = Dataset.from_parquet([str(path) for path in paths], cache_dir=str(tmp_path / "cache"))
    assert reloaded.features == features
    reloaded = reloaded.cast(Features({"image": Image(decode=False), "audio": Audio(decode=False)}))
    assert len(reloaded) == num_rows
    for i, row in enumerate(reloaded):
        image_file, audio_file = image_files[i % len(image_files)], audio_files[i % len(audio_files)]
        assert row["image"] == {"bytes": image_file.read_bytes(), "path": image_file.name}
        assert row["audio"] == {"bytes": audio_file.read_bytes(), "path": audio_file.name}
