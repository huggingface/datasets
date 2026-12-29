import os
import textwrap

import pyarrow as pa
import pytest
from packaging import version

import datasets.config
from datasets import ClassLabel, Features, Image, load_dataset
from datasets.builder import InvalidConfigName
from datasets.data_files import DataFilesList
from datasets.packaged_modules.csv.csv import Csv, CsvConfig

from ..utils import require_pil


@pytest.fixture
def csv_file(tmp_path):
    filename = tmp_path / "file.csv"
    data = textwrap.dedent(
        """\
        header1,header2
        1,2
        10,20
        """
    )
    with open(filename, "w") as f:
        f.write(data)
    return str(filename)


@pytest.fixture
def malformed_csv_file(tmp_path):
    filename = tmp_path / "malformed_file.csv"
    data = textwrap.dedent(
        """\
        header1,header2
        1,2
        10,20,
        """
    )
    with open(filename, "w") as f:
        f.write(data)
    return str(filename)


@pytest.fixture
def csv_file_with_image(tmp_path, image_file):
    filename = tmp_path / "csv_with_image.csv"
    data = textwrap.dedent(
        f"""\
        image
        {image_file}
        """
    )
    with open(filename, "w") as f:
        f.write(data)
    return str(filename)


@pytest.fixture
def csv_file_with_label(tmp_path):
    filename = tmp_path / "csv_with_label.csv"
    data = textwrap.dedent(
        """\
        label
        good
        bad
        good
        """
    )
    with open(filename, "w") as f:
        f.write(data)
    return str(filename)


@pytest.fixture
def csv_file_with_int_list(tmp_path):
    filename = tmp_path / "csv_with_int_list.csv"
    data = textwrap.dedent(
        """\
        int_list
        1 2 3
        4 5 6
        7 8 9
        """
    )
    with open(filename, "w") as f:
        f.write(data)
    return str(filename)


def test_config_raises_when_invalid_name() -> None:
    with pytest.raises(InvalidConfigName, match="Bad characters"):
        _ = CsvConfig(name="name-with-*-invalid-character")


@pytest.mark.parametrize("data_files", ["str_path", ["str_path"], DataFilesList(["str_path"], [()])])
def test_config_raises_when_invalid_data_files(data_files) -> None:
    with pytest.raises(ValueError, match="Expected a DataFilesDict"):
        _ = CsvConfig(name="name", data_files=data_files)


def test_csv_generate_tables_raises_error_with_malformed_csv(csv_file, malformed_csv_file, caplog):
    csv = Csv()
    base_files = [csv_file, malformed_csv_file]
    files_iterables = [[file] for file in base_files]
    generator = csv._generate_tables(base_files=base_files, files_iterables=files_iterables)
    with pytest.raises(ValueError, match="Error tokenizing data"):
        for _ in generator:
            pass
    assert any(
        record.levelname == "ERROR"
        and "Failed to read file" in record.message
        and os.path.basename(malformed_csv_file) in record.message
        for record in caplog.records
    )


@require_pil
def test_csv_cast_image(csv_file_with_image):
    with open(csv_file_with_image, encoding="utf-8") as f:
        image_file = f.read().splitlines()[1]
    csv = Csv(encoding="utf-8", features=Features({"image": Image()}))
    base_files = [csv_file_with_image]
    files_iterables = [[file] for file in base_files]
    generator = csv._generate_tables(base_files=base_files, files_iterables=files_iterables)
    pa_table = pa.concat_tables([table for _, table in generator])
    assert pa_table.schema.field("image").type == Image()()
    generated_content = pa_table.to_pydict()["image"]
    assert generated_content == [{"path": image_file, "bytes": None}]


def test_csv_cast_label(csv_file_with_label):
    with open(csv_file_with_label, encoding="utf-8") as f:
        labels = f.read().splitlines()[1:]
    csv = Csv(encoding="utf-8", features=Features({"label": ClassLabel(names=["good", "bad"])}))
    base_files = [csv_file_with_label]
    files_iterables = [[file] for file in base_files]
    generator = csv._generate_tables(base_files=base_files, files_iterables=files_iterables)
    pa_table = pa.concat_tables([table for _, table in generator])
    assert pa_table.schema.field("label").type == ClassLabel(names=["good", "bad"])()
    generated_content = pa_table.to_pydict()["label"]
    assert generated_content == [ClassLabel(names=["good", "bad"]).str2int(label) for label in labels]


def test_csv_convert_int_list(csv_file_with_int_list):
    csv = Csv(encoding="utf-8", sep=",", converters={"int_list": lambda x: [int(i) for i in x.split()]})
    base_files = [csv_file_with_int_list]
    files_iterables = [[file] for file in base_files]
    generator = csv._generate_tables(base_files=base_files, files_iterables=files_iterables)
    pa_table = pa.concat_tables([table for _, table in generator])
    assert pa.types.is_list(pa_table.schema.field("int_list").type)
    generated_content = pa_table.to_pydict()["int_list"]
    assert generated_content == [[1, 2, 3], [4, 5, 6], [7, 8, 9]]


@pytest.mark.parametrize("pandas_version", ["2.0.3", "2.1.4", "2.2.3"])
def test_csv_pd_read_csv_kwargs_keeps_new_1_3_0_params_on_pandas_2x(monkeypatch, pandas_version):
    # pandas 2.x supports encoding_errors / on_bad_lines (added in 1.3.0), so they must be
    # forwarded to pd.read_csv. Regression for the ">= 1.3" guard that compared major and minor
    # independently, wrongly dropping them on pandas 2.0-2.2 (minor 0/1/2 fails minor >= 3).
    monkeypatch.setattr(datasets.config, "PANDAS_VERSION", version.parse(pandas_version))
    kwargs = CsvConfig(encoding_errors="replace", on_bad_lines="skip").pd_read_csv_kwargs
    assert kwargs["encoding_errors"] == "replace"
    assert kwargs["on_bad_lines"] == "skip"


@pytest.mark.parametrize("pandas_version", ["1.1.5", "1.2.5"])
def test_csv_pd_read_csv_kwargs_drops_new_1_3_0_params_below_pandas_1_3(monkeypatch, pandas_version):
    # The other half of the invariant: pandas < 1.3 lacks these params, so they must still be dropped.
    monkeypatch.setattr(datasets.config, "PANDAS_VERSION", version.parse(pandas_version))
    kwargs = CsvConfig(encoding_errors="replace", on_bad_lines="skip").pd_read_csv_kwargs
    assert "encoding_errors" not in kwargs
    assert "on_bad_lines" not in kwargs


@pytest.mark.skipif(
    datasets.config.PANDAS_VERSION.release < (1, 3),
    reason="on_bad_lines requires pandas >= 1.3",
)
def test_csv_generate_tables_skips_malformed_row_with_on_bad_lines_skip(csv_file, malformed_csv_file):
    # End-to-end on the installed pandas: on_bad_lines="skip" must reach pd.read_csv, so the
    # malformed row is skipped instead of raising. On pandas 2.0-2.2 the buggy guard dropped it
    # and this raised "Error tokenizing data".
    csv = Csv(on_bad_lines="skip")
    base_files = [malformed_csv_file]
    files_iterables = [[file] for file in base_files]
    generator = csv._generate_tables(base_files=base_files, files_iterables=files_iterables)
    pa_table = pa.concat_tables([table for _, table in generator])
    assert pa_table.num_rows == 1
    assert pa_table.to_pydict() == {"header1": [1], "header2": [2]}


def test_csv_generate_tables_keeps_string_column_across_chunks(tmp_path):
    # pandas infers dtypes per chunk, so a string column could be parsed as numbers in a later chunk
    # and lose its leading zeros before being cast to the string type of the first chunk
    filename = tmp_path / "codes.csv"
    filename.write_text("code\nA12\n007\n007\n1.50\n")
    csv = Csv(chunksize=2)
    generator = csv._generate_tables(base_files=[str(filename)], files_iterables=[[str(filename)]])
    pa_tables = [table for _, table in generator]
    assert [pa_table.to_pydict()["code"] for pa_table in pa_tables] == [["A12", "007"], ["007", "1.50"]]


@pytest.mark.parametrize("streaming,num_proc", [(False, None), (True, None), (False, 2)])
def test_csv_keeps_string_column_across_files(tmp_path, streaming, num_proc):
    first, second = tmp_path / "a.csv", tmp_path / "b.csv"
    first.write_text("zip\nA1\n02139\n")
    second.write_text("zip\n02139\n")
    dataset = load_dataset(
        "csv", data_files=[str(first), str(second)], split="train", streaming=streaming, num_proc=num_proc
    )
    assert list(dataset["zip"]) == ["A1", "02139", "02139"]


@pytest.mark.parametrize("column", ["city", 1])
def test_csv_does_not_call_converters_during_inference(tmp_path, column):
    filename = tmp_path / "cities.csv"
    filename.write_text("zip,city\nA1,Boston\n02139,Cambridge\n02138,Cambridge\n")
    calls = []

    def convert(value):
        calls.append(value)
        return len(calls)

    csv = Csv(chunksize=2, converters={column: convert})
    tables = csv._generate_tables(base_files=[str(filename)], files_iterables=[[str(filename)]])
    result = pa.concat_tables([table for _, table in tables])
    assert calls == ["Boston", "Cambridge", "Cambridge"]
    assert result.to_pydict() == {"zip": ["A1", "02139", "02138"], "city": [1, 2, 3]}


@pytest.mark.parametrize("streaming", [False, True])
def test_csv_keeps_string_column_across_splits(tmp_path, streaming):
    train, validation = tmp_path / "train.csv", tmp_path / "validation.csv"
    train.write_text("zip,count\nA1,1\n02138,2\n")
    validation.write_text("zip,count\n02139,3\n")
    dataset = load_dataset("csv", data_files={"train": str(train), "validation": str(validation)}, streaming=streaming)
    assert list(dataset["validation"]) == [{"zip": "02139", "count": 3}]
