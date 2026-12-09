"""Tests for the packaged BIDS dataset builder."""

import io
import shutil
from fnmatch import fnmatch
from itertools import islice
from pathlib import Path

import fsspec
import numpy as np
import pytest

import datasets
from datasets import Biosignal, load_dataset
from datasets.data_files import get_data_patterns
from datasets.download.download_config import DownloadConfig
from datasets.load import infer_module_for_data_files_list


require_mne_bids = pytest.mark.skipif(
    not (datasets.config.MNE_AVAILABLE and datasets.config.MNE_BIDS_AVAILABLE),
    reason="mne and mne_bids are not installed",
)


@pytest.fixture(scope="module")
def bids_root(tmp_path_factory):
    import mne
    import mne_bids

    root = tmp_path_factory.mktemp("bids_dataset")
    info = mne.create_info(["Fp1", "Fp2"], sfreq=100.0, ch_types="eeg")
    data = np.ones((2, 100), dtype=np.float64) * 1e-5

    for sub, ses, task, run, line_freq in [
        ("01", "01", "rest", "01", 50.0),
        ("01", "01", "motor", "01", 50.0),
        ("02", "01", "rest", "01", 60.0),
    ]:
        raw = mne.io.RawArray(data.copy(), info.copy(), verbose="ERROR")
        raw.info["line_freq"] = line_freq
        raw.set_annotations(mne.Annotations(onset=[0.1], duration=[0.2], description=[f"ev_{task}"]))
        bp = mne_bids.BIDSPath(
            subject=sub, session=ses, task=task, run=run, datatype="eeg", suffix="eeg", extension=".vhdr", root=root
        )
        mne_bids.write_raw_bids(raw, bp, allow_preload=True, format="BrainVision", overwrite=True, verbose="ERROR")

    (root / "participants.tsv").write_text(
        "participant_id\tage\tsex\tmmse\nsub-01\t24\tF\t29\nsub-02\t31\tM\tn/a\n", encoding="utf-8"
    )
    return root


@pytest.mark.parametrize(
    "remote,description,expected",
    [
        pytest.param(False, None, False, id="missing"),
        pytest.param(False, "not json", False, id="malformed"),
        pytest.param(False, "[]", False, id="not-an-object"),
        pytest.param(False, "{}", False, id="missing-version"),
        pytest.param(False, '{"BIDSVersion": 1}', False, id="non-string-version"),
        pytest.param(False, '{"BIDSVersion": " "}', False, id="blank-version"),
        pytest.param(False, '{"BIDSVersion": "1.9.0"}', True, id="local"),
        pytest.param(True, '{"BIDSVersion": "1.9.0"}', True, id="remote"),
    ],
)
def test_bids_description_required(tmp_path, tmpfs, remote, description, expected):
    root = "tmp://bids" if remote else str(tmp_path)
    fs = tmpfs if remote else fsspec.filesystem("file")
    recording = root + "/sub-01/ses-01/eeg/sub-01_ses-01_task-rest_eeg.edf"
    fs.makedirs(root + "/sub-01/ses-01/eeg", exist_ok=True)
    fs.touch(recording)
    with fs.open(root + "/participants.tsv", "w") as f:
        f.write("participant_id\nsub-01\n")
    if description is not None:
        with fs.open(root + "/dataset_description.json", "w", encoding="utf-8-sig") as f:
            f.write(description)
    assert get_data_patterns(root) == {"train": ["sub-*/**/sub-*"] if expected else ["**"]}
    assert infer_module_for_data_files_list([recording]) == ("bids" if expected else None, {})


@pytest.mark.parametrize(
    "root",
    ["hf://datasets/private/bids@refs%2Fpr%2F1", "https://huggingface.co/datasets/private/bids/resolve/main"],
)
def test_bids_description_authentication(monkeypatch, root):
    download_config = DownloadConfig(token="private-token")
    recording = root + "/sub-01/meg/sub-01_task-rest_meg.ds/sub-01_task-rest_meg.res4"

    def resolve(pattern, *, base_path, download_config):
        if pattern == "dataset_description.json":
            return [root + "/dataset_description.json"]
        if pattern == "sub-*/**/sub-*":
            return [recording]
        raise FileNotFoundError

    def open_description(path, mode, *, download_config):
        assert path == root + "/dataset_description.json"
        assert mode == "rb" and download_config.token == "private-token"
        return io.BytesIO(b'{"BIDSVersion": "1.9.0"}')

    monkeypatch.setattr("datasets.data_files.resolve_pattern", resolve)
    monkeypatch.setattr("datasets.data_files.xopen", open_description)
    assert get_data_patterns(root, download_config=download_config) == {"train": ["sub-*/**/sub-*"]}
    assert infer_module_for_data_files_list([recording], download_config=download_config) == ("bids", {})


def test_bids_pdf_uses_pdf_loader(tmp_path):
    (tmp_path / "dataset_description.json").write_text('{"BIDSVersion": "1.9.0"}')
    recording = tmp_path / "sub-01" / "meg" / "sub-01_task-rest_meg.pdf"
    assert infer_module_for_data_files_list([str(recording)]) == ("pdffolder", {})


@require_mne_bids
@pytest.mark.parametrize("streaming", [False, True], ids=["materialized", "streaming"])
def test_load_bids_recordings(bids_root, streaming):
    rows = list(load_dataset(str(bids_root), split="train", streaming=streaming))
    assert [(row["subject"], row["task"], row["metadata"]["participant"]["mmse"]) for row in rows] == [
        ("01", "motor", "29"),
        ("01", "rest", "29"),
        ("02", "rest", None),
    ]
    for row, line_freq in zip(rows, (50.0, 50.0, 60.0)):
        raw = row["biosignal"]
        assert raw.info["line_freq"] == line_freq
        assert list(raw.annotations.description) == [f"ev_{row['task']}"]


@require_mne_bids
@pytest.mark.parametrize("task,subjects", [("rest", ["01"]), ("missing", [])])
def test_bids_partial_tree_filters(tmp_path, task, subjects):
    for subject, name in [("01", "motor"), ("01", "rest"), ("02", "rest")]:
        directory = tmp_path / f"sub-{subject}" / "eeg"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"sub-{subject}_task-{name}_eeg.edf").touch()
    ds = load_dataset(
        "bids",
        data_dir=str(tmp_path),
        filters={"subjects": "01", "tasks": [task]},
        split="train",
        streaming=True,
        decode=False,
    )
    assert [row["subject"] for row in ds] == subjects


@require_mne_bids
def test_bids_stream_only_reads_sidecars_for_requested_rows(bids_root, tmp_path):
    root = tmp_path / "bids"
    shutil.copytree(bids_root, root)
    next((root / "sub-02").rglob("*_eeg.json")).write_text("invalid JSON")

    ds = load_dataset(str(root), streaming=True, split="train", decode=False)
    assert [row["task"] for row in islice(ds, 2)] == ["motor", "rest"]


@require_mne_bids
@pytest.mark.parametrize(
    "files,recording,extension",
    [
        pytest.param(
            ["sub-01_task-rest_split-01_meg.fif", "sub-01_task-rest_split-02_meg.fif", "sub-01_acq-crosstalk_meg.fif"],
            "sub-01_task-rest_split-01_meg.fif",
            ".fif",
            id="split-fif",
        ),
        pytest.param(
            ["sub-01_task-rest_meg.ds/sub-01_task-rest_meg.res4", "sub-01_task-rest_meg.ds/sub-01_task-rest_meg.meg4"],
            "sub-01_task-rest_meg.ds",
            ".ds",
            id="ctf-directory",
        ),
    ],
)
def test_bids_meg_recording_paths(tmp_path, files, recording, extension):
    (tmp_path / "dataset_description.json").write_text('{"BIDSVersion": "1.9.0"}')
    meg = tmp_path / "sub-01" / "meg"
    for filename in files:
        path = meg / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    rows = list(load_dataset(str(tmp_path), split="train", decode=False))
    assert len(rows) == 1
    assert rows[0]["extension"] == extension
    assert Path(rows[0]["biosignal"]["path"]) == meg / recording


@require_mne_bids
@pytest.mark.skipif(not datasets.config.NIBABEL_AVAILABLE, reason="nibabel is not installed")
def test_bids_mixed_recordings_and_sidecar_inheritance(bids_root, tmp_path):
    import nibabel as nib

    shutil.copytree(bids_root, tmp_path, dirs_exist_ok=True)
    func = tmp_path / "sub-01/ses-01/func"
    func.mkdir()
    path = func / "sub-01_ses-01_task-rest_acq-high_echo-1_bold.nii.gz"
    nib.Nifti1Image(np.zeros((2, 2, 2, 3), dtype=np.int16), np.eye(4)).to_filename(path)
    for rel in ("derivatives/sub-01/func", "sourcedata/sub-01/func", "sub-01/eye_tracker"):
        ignored = tmp_path / rel / "sub-01_task-rest_bold.nii.gz"
        ignored.parent.mkdir(parents=True)
        ignored.touch()

    (tmp_path / "task-rest_bold.json").write_text('{"TaskName": "rest", "RepetitionTime": 2.0}')
    (tmp_path / "task-rest_acq-high_bold.json").write_text('{"TaskName": "high"}')
    (func / "sub-01_ses-01_task-rest_acq-high_echo-1_bold.json").write_text('{"RepetitionTime": 1.5}')
    (func / "sub-01_ses-01_bold.json").write_text("[]")

    rows = list(load_dataset(str(tmp_path), split="train"))
    assert sorted(row["datatype"] for row in rows) == ["eeg", "eeg", "eeg", "func"]
    bold = next(row for row in rows if row["datatype"] == "func")
    assert bold["nifti"].shape == (2, 2, 2, 3) and bold["biosignal"] is None
    assert bold["echo"] == "1" and bold["metadata"]["participant"]["age"] == 24.0
    assert bold["metadata"]["sidecar"] == {"TaskName": "high", "RepetitionTime": 1.5}
    assert all(row["nifti"] is None for row in rows if row["datatype"] == "eeg")


@require_mne_bids
@pytest.mark.parametrize(
    "url,extension",
    [
        pytest.param("hf://datasets/test/bids@refs%2Fpr%2F1/", ".vhdr", id="brainvision-with-companion"),
        pytest.param("https://huggingface.co/datasets/test/bids/resolve/refs%2Fpr%2F1/", ".edf", id="single-edf"),
    ],
)
def test_biosignal_hub_snapshot(bids_root, tmp_path, monkeypatch, url, extension):
    import huggingface_hub
    import mne

    source = tmp_path / "source"
    shutil.copytree(bids_root, source)
    recording = f"sub-01/ses-01/eeg/sub-01_ses-01_task-rest_run-01_eeg{extension}"
    header = source / recording
    if extension == ".vhdr":
        # Companion names need not match the header's stem.
        data = header.with_suffix(".eeg")
        header.write_text(header.read_text().replace(data.name, "signal.eeg"))
        data.rename(data.with_name("signal.eeg"))
    else:
        mne.io.read_raw_brainvision(header.with_suffix(".vhdr"), verbose="ERROR").export(header, verbose="ERROR")
        scans = header.parents[1] / "sub-01_ses-01_scans.tsv"
        scans.write_text(scans.read_text().replace(header.with_suffix(".vhdr").name, header.name))
    (source / "task-rest_eeg.json").write_text('{"PowerLineFrequency": 50}')
    snapshot = tmp_path / "snapshot"

    def ls(self, path, *, revision):
        assert revision == "refs/pr/1" and self.token == "private-token"
        prefix = "datasets/test/bids"
        directory = source / path.removeprefix(prefix + "/")
        return [
            {
                "name": f"{prefix}@{revision}/{entry.relative_to(source).as_posix()}",
                "type": "file" if entry.is_file() else "directory",
            }
            for entry in directory.iterdir()
        ]

    def download(repo_id, *, repo_type, revision, allow_patterns, token, endpoint, local_files_only):
        assert (repo_id, repo_type, revision, token, endpoint) == (
            "test/bids",
            "dataset",
            "refs/pr/1",
            "private-token",
            datasets.config.HF_ENDPOINT,
        )
        assert not local_files_only
        for path in source.rglob("*"):
            relative = path.relative_to(source)
            if path.is_file() and any(fnmatch(relative.as_posix(), pattern) for pattern in allow_patterns):
                target = snapshot / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
        return str(snapshot)

    monkeypatch.setattr(huggingface_hub.HfFileSystem, "ls", ls)
    monkeypatch.setattr(huggingface_hub, "snapshot_download", download)
    raw = Biosignal().decode_example(url + recording, token_per_repo_id={"test/bids": "private-token"})
    np.testing.assert_allclose(raw.get_data(), 1e-5, atol=1e-8)
    assert raw.info["line_freq"] == 50.0 and list(raw.annotations.description) == ["ev_rest"]
    assert (snapshot / "task-rest_eeg.json").is_file()
    assert not (snapshot / "sub-02").exists()
