from datasets.inspect import get_dataset_split_names


def test_get_dataset_split_names_uses_builder_when_card_splits_are_empty(tmp_path):
    (tmp_path / "train.csv").write_text("text\nhello\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "---\n"
        "dataset_info:\n"
        "  config_name: default\n"
        "  splits: []\n"
        "---\n",
        encoding="utf-8",
    )

    assert get_dataset_split_names(str(tmp_path)) == ["train"]
