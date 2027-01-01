import json
import os

import pytest
import yaml
from huggingface_hub import DatasetCard

from datasets.features.features import Features, Value
from datasets.info import DatasetInfo, DatasetInfosDict
from datasets.utils.py_utils import asdict


@pytest.mark.parametrize(
    "files",
    [
        ["full:README.md", "dataset_infos.json"],
        ["empty:README.md", "dataset_infos.json"],
        ["dataset_infos.json"],
        ["full:README.md"],
    ],
)
def test_from_dir(files, tmp_path_factory):
    dataset_infos_dir = tmp_path_factory.mktemp("dset_infos_dir")
    if "full:README.md" in files:
        with open(dataset_infos_dir / "README.md", "w") as f:
            f.write("---\ndataset_info:\n  dataset_size: 42\n---")
    if "empty:README.md" in files:
        with open(dataset_infos_dir / "README.md", "w") as f:
            f.write("")
    # we want to support dataset_infos.json for backward compatibility
    if "dataset_infos.json" in files:
        with open(dataset_infos_dir / "dataset_infos.json", "w") as f:
            f.write('{"default": {"dataset_size": 42}}')
    dataset_infos = DatasetInfosDict.from_directory(dataset_infos_dir)
    assert dataset_infos
    assert dataset_infos["default"].dataset_size == 42


@pytest.mark.parametrize(
    "dataset_info",
    [
        DatasetInfo(),
        DatasetInfo(
            description="foo",
            features=Features({"a": Value("int32")}),
            builder_name="builder",
            config_name="config",
            version="1.0.0",
            splits=[{"name": "train"}],
            download_size=42,
        ),
    ],
)
def test_dataset_info_dump_and_reload(tmp_path, dataset_info: DatasetInfo):
    tmp_path = str(tmp_path)
    dataset_info.write_to_directory(tmp_path)
    reloaded = DatasetInfo.from_directory(tmp_path)
    assert dataset_info == reloaded
    assert os.path.exists(os.path.join(tmp_path, "dataset_info.json"))


def test_dataset_info_to_yaml_dict():
    dataset_info = DatasetInfo(
        description="foo",
        citation="bar",
        homepage="https://foo.bar",
        license="CC0",
        features=Features({"a": Value("int32")}),
        post_processed={},
        supervised_keys=(),
        builder_name="builder",
        config_name="config",
        version="1.0.0",
        splits=[{"name": "train", "num_examples": 42}],
        download_checksums={},
        download_size=1337,
        post_processing_size=442,
        dataset_size=1234,
        size_in_bytes=1337 + 442 + 1234,
    )
    dataset_info_yaml_dict = dataset_info._to_yaml_dict()
    assert sorted(dataset_info_yaml_dict) == sorted(DatasetInfo._INCLUDED_INFO_IN_YAML)
    for key in DatasetInfo._INCLUDED_INFO_IN_YAML:
        assert key in dataset_info_yaml_dict
        assert isinstance(dataset_info_yaml_dict[key], (list, dict, int, str))
    dataset_info_yaml = yaml.safe_dump(dataset_info_yaml_dict)
    reloaded = yaml.safe_load(dataset_info_yaml)
    assert dataset_info_yaml_dict == reloaded


def test_dataset_info_to_yaml_dict_empty():
    dataset_info = DatasetInfo()
    dataset_info_yaml_dict = dataset_info._to_yaml_dict()
    assert dataset_info_yaml_dict == {}


@pytest.mark.parametrize(
    "dataset_infos_dict",
    [
        DatasetInfosDict(),
        DatasetInfosDict({"default": DatasetInfo()}),
        DatasetInfosDict({"my_config_name": DatasetInfo()}),
        DatasetInfosDict(
            {
                "default": DatasetInfo(
                    description="foo",
                    features=Features({"a": Value("int32")}),
                    builder_name="builder",
                    config_name="config",
                    version="1.0.0",
                    splits=[{"name": "train"}],
                    download_size=42,
                )
            }
        ),
        DatasetInfosDict(
            {
                "v1": DatasetInfo(dataset_size=42),
                "v2": DatasetInfo(dataset_size=1337),
            }
        ),
    ],
)
def test_dataset_infos_dict_dump_and_reload(tmp_path, dataset_infos_dict: DatasetInfosDict):
    tmp_path = str(tmp_path)
    dataset_infos_dict.write_to_directory(tmp_path)
    reloaded = DatasetInfosDict.from_directory(tmp_path)

    # the config_name of the dataset_infos_dict take over the attribute
    for config_name, dataset_info in dataset_infos_dict.items():
        dataset_info.config_name = config_name
        # the yaml representation doesn't include fields like description or citation
        # so we just test that we can recover what we can from the yaml
        dataset_infos_dict[config_name] = DatasetInfo._from_yaml_dict(dataset_info._to_yaml_dict())
    assert dataset_infos_dict == reloaded

    if dataset_infos_dict:
        assert os.path.exists(os.path.join(tmp_path, "README.md"))


@pytest.mark.parametrize(
    "dataset_info",
    [
        None,
        DatasetInfo(),
        DatasetInfo(
            description="foo",
            features=Features({"a": Value("int32")}),
            builder_name="builder",
            config_name="config",
            version="1.0.0",
            splits=[{"name": "train"}],
            download_size=42,
            dataset_name="dataset_name",
        ),
    ],
)
def test_from_merge_same_dataset_infos(dataset_info):
    num_elements = 3
    if dataset_info is not None:
        dataset_info_list = [dataset_info.copy() for _ in range(num_elements)]
    else:
        dataset_info_list = [None] * num_elements
    dataset_info_merged = DatasetInfo.from_merge(dataset_info_list)
    if dataset_info is not None:
        assert dataset_info == dataset_info_merged
    else:
        assert DatasetInfo() == dataset_info_merged


def test_dataset_info_from_dict_with_large_list():
    dataset_info_dict = {
        "citation": "",
        "description": "",
        "features": {"col_1": {"feature": {"dtype": "int64", "_type": "Value"}, "_type": "LargeList"}},
        "homepage": "",
        "license": "",
    }
    dataset_info = DatasetInfo.from_dict(dataset_info_dict)
    assert asdict(dataset_info) == dataset_info_dict


def test_dataset_infos_dict_write_to_directory_overwrite(tmp_path):
    readme_path = tmp_path / "README.md"
    readme_path.write_text(
        "---\n"
        "license: mit\n"
        "dataset_info:\n"
        "- config_name: stale\n"
        "  dataset_size: 10\n"
        "- config_name: shared\n"
        "  dataset_size: 20\n"
        "---\n\n"
        "# Dataset Card\n\n"
        "Body text.\n",
        encoding="utf-8",
    )
    infos_json_path = tmp_path / "dataset_infos.json"
    infos_json_path.write_text(
        json.dumps({"stale": {"dataset_size": 10}, "shared": {"dataset_size": 20}}),
        encoding="utf-8",
    )

    DatasetInfosDict(
        {"shared": DatasetInfo(dataset_size=99), "fresh": DatasetInfo(dataset_size=123)}
    ).write_to_directory(str(tmp_path), overwrite=True)

    reloaded = DatasetInfosDict.from_directory(str(tmp_path))
    assert set(reloaded.keys()) == {"shared", "fresh"}
    assert reloaded["shared"].dataset_size == 99
    assert reloaded["fresh"].dataset_size == 123

    json_data = json.loads(infos_json_path.read_text(encoding="utf-8"))
    assert set(json_data.keys()) == {"shared", "fresh"}

    card = DatasetCard.load(readme_path)
    assert card.data["license"] == "mit"
    assert "Body text." in card.content

    DatasetInfosDict().write_to_directory(str(tmp_path), overwrite=True)
    assert DatasetInfosDict.from_directory(str(tmp_path)) == {}
    cleared_card = DatasetCard.load(readme_path)
    assert "dataset_info" not in cleared_card.data
    assert cleared_card.data["license"] == "mit"
    assert "Body text." in cleared_card.content


def test_dataset_infos_dict_write_to_directory_merge(tmp_path):
    DatasetInfosDict({"first": DatasetInfo(dataset_size=10)}).write_to_directory(str(tmp_path))
    DatasetInfosDict({"second": DatasetInfo(dataset_size=20)}).write_to_directory(str(tmp_path), overwrite=False)

    reloaded = DatasetInfosDict.from_directory(str(tmp_path))
    assert set(reloaded.keys()) == {"first", "second"}
    assert reloaded["first"].dataset_size == 10
    assert reloaded["second"].dataset_size == 20
