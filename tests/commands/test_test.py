import os
from collections import namedtuple
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from datasets import BuilderConfig, ClassLabel, Features, List, Value
from datasets.commands.test import TestCommand
from datasets.info import DatasetInfo, DatasetInfosDict


_TestCommandArgs = namedtuple(
    "_TestCommandArgs",
    [
        "dataset",
        "name",
        "cache_dir",
        "data_dir",
        "all_configs",
        "save_infos",
        "ignore_verifications",
        "force_redownload",
        "clear_cache",
        "num_proc",
    ],
    defaults=[None, None, None, False, False, False, False, False, None],
)


def is_1percent_close(source, target):
    return (abs(source - target) / target) < 0.01


@pytest.mark.integration
def test_test_command(dataset_dir):
    args = _TestCommandArgs(dataset=dataset_dir, all_configs=True, save_infos=True)
    test_command = TestCommand(*args)
    test_command.run()
    dataset_readme_path = os.path.join(dataset_dir, "README.md")
    assert os.path.exists(dataset_readme_path)
    dataset_infos = DatasetInfosDict.from_directory(dataset_dir)
    expected_dataset_infos = DatasetInfosDict(
        {
            "default": DatasetInfo(
                features=Features(
                    {
                        "tokens": List(Value("string")),
                        "ner_tags": List(
                            ClassLabel(names=["O", "B-PER", "I-PER", "B-ORG", "I-ORG", "B-LOC", "I-LOC"])
                        ),
                        "langs": List(Value("string")),
                        "spans": List(Value("string")),
                    }
                ),
                splits=[
                    {
                        "name": "train",
                        "num_bytes": 2351563,
                        "num_examples": 10000,
                    },
                    {
                        "name": "validation",
                        "num_bytes": 238418,
                        "num_examples": 1000,
                    },
                ],
                download_size=3940680,
                dataset_size=2589981,
            )
        }
    )
    assert dataset_infos.keys() == expected_dataset_infos.keys()
    for key in DatasetInfo._INCLUDED_INFO_IN_YAML:
        result, expected = getattr(dataset_infos["default"], key), getattr(expected_dataset_infos["default"], key)
        if key == "num_bytes":
            assert is_1percent_close(result, expected)
        elif key == "splits":
            assert list(result) == list(expected)
            for split in result:
                assert result[split].name == expected[split].name
                assert result[split].num_examples == expected[split].num_examples
                assert is_1percent_close(result[split].num_bytes, expected[split].num_bytes)
        else:
            result == expected


def _make_fake_builder_cls(tmp_path, infos_by_config):
    class _FakeBuilder:
        BUILDER_CONFIGS = [BuilderConfig(name=name) for name in infos_by_config]

        def __init__(self, config_name=None, cache_dir=None, data_dir=None, **kwargs):
            name = config_name or self.BUILDER_CONFIGS[0].name
            self.config = BuilderConfig(name=name)
            self.info = infos_by_config[name]
            self._cache_dir = str(tmp_path / "cache" / name)
            self._record_checksums = False

        def get_imported_module_dir(self):
            return str(tmp_path)

        def download_and_prepare(self, **kwargs):
            return None

        def as_dataset(self):
            return {}

    return _FakeBuilder


def test_test_command_save_infos_all_configs_overwrites_stale_configs(tmp_path):
    dataset_dir = tmp_path / "demo_dataset"
    dataset_dir.mkdir()
    DatasetInfosDict({"stale_config": DatasetInfo(dataset_size=1)}).write_to_directory(str(dataset_dir))

    infos_by_config = {
        "cfg_a": DatasetInfo(features=Features({"text": Value("string"), "label": ClassLabel(names=["neg", "pos"])})),
        "cfg_b": DatasetInfo(features=Features({"text": Value("string")})),
    }
    builder_cls = _make_fake_builder_cls(dataset_dir, infos_by_config)
    fake_module = SimpleNamespace(builder_kwargs={})

    args = _TestCommandArgs(dataset=str(dataset_dir), all_configs=True, save_infos=True)
    with (
        patch("datasets.commands.test.dataset_module_factory", return_value=fake_module),
        patch("datasets.commands.test.get_dataset_builder_class", return_value=builder_cls),
    ):
        TestCommand(*args).run()

    saved = DatasetInfosDict.from_directory(str(dataset_dir))
    assert set(saved.keys()) == {"cfg_a", "cfg_b"}
    assert isinstance(saved["cfg_a"].features["label"], ClassLabel)
    assert set(saved["cfg_b"].features.keys()) == {"text"}


def test_test_command_save_infos_single_config_preserves_other_configs(tmp_path):
    dataset_dir = tmp_path / "demo_dataset"
    dataset_dir.mkdir()
    DatasetInfosDict({"existing": DatasetInfo(dataset_size=42)}).write_to_directory(str(dataset_dir))

    infos_by_config = {
        "cfg_a": DatasetInfo(dataset_size=100),
        "cfg_b": DatasetInfo(dataset_size=200),
    }
    builder_cls = _make_fake_builder_cls(dataset_dir, infos_by_config)
    fake_module = SimpleNamespace(builder_kwargs={})

    args = _TestCommandArgs(dataset=str(dataset_dir), name="cfg_a", all_configs=False, save_infos=True)
    with (
        patch("datasets.commands.test.dataset_module_factory", return_value=fake_module),
        patch("datasets.commands.test.get_dataset_builder_class", return_value=builder_cls),
    ):
        TestCommand(*args).run()

    saved = DatasetInfosDict.from_directory(str(dataset_dir))
    assert set(saved.keys()) == {"existing", "cfg_a"}
    assert saved["existing"].dataset_size == 42
    assert saved["cfg_a"].dataset_size == 100
