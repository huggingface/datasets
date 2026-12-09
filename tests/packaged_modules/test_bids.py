import io
import shutil
from fnmatch import fnmatch
from pathlib import Path

import numpy as np
import pytest

from datasets import Biosignal, load_dataset
from datasets.data_files import get_data_patterns
from datasets.download.download_config import DownloadConfig
from datasets.load import infer_module_for_data_files_list
from datasets.packaged_modules.bids.bids import EXTENSIONS

from ..utils import require_mne_bids, require_nibabel


@pytest.fixture(scope="module")
def bids_root(tmp_path_factory):
    import mne
    import mne_bids

    root = tmp_path_factory.mktemp("bids")
    for subject, task, sex, line_freq in [("01", "rest", 2, 50.0), ("01", "motor", 2, 50.0), ("02", "rest", 1, 60.0)]:
        raw = mne.io.RawArray(np.full((2, 100), 1e-5), mne.create_info(2, 100.0, "eeg"), verbose="ERROR")
        raw.info["line_freq"], raw.info["subject_info"] = line_freq, {"sex": sex}
        raw.set_annotations(mne.Annotations([0.1], [0.2], [f"ev_{task}"]))
        bp = mne_bids.BIDSPath(subject=subject, session="01", task=task, datatype="eeg", root=root)
        mne_bids.write_raw_bids(raw, bp, allow_preload=True, format="BrainVision", verbose="ERROR")
    return root


def _touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    return path


@pytest.mark.parametrize(
    "description,ext,expected",
    [
        (None, ".edf", None),
        ("not json", ".edf", None),
        ('{"BIDSVersion": "1.9"}', ".EDF", "bids"),
        ('{"BIDSVersion": "1.9"}', ".pdf", "pdffolder"),
    ],
)
def test_bids_detection(tmp_path, description, ext, expected):
    recording = _touch(tmp_path / "sub-01" / "eeg" / f"sub-01_task-rest_eeg{ext}")
    if description is not None:
        (tmp_path / "dataset_description.json").write_text(description)
    valid = description == '{"BIDSVersion": "1.9"}'
    assert get_data_patterns(str(tmp_path)) == {"train": ["sub-*/**/sub-*"] if valid else ["**"]}
    assert infer_module_for_data_files_list([str(recording)]) == (expected, {})


def test_bids_detection_remote(monkeypatch):
    root = "hf://datasets/a/b@refs%2Fpr%2F1"
    recording = f"{root}/sub-01/meg/sub-01_task-rest_meg.ds/sub-01_task-rest_meg.res4"

    def open_desc(path, mode, *, download_config):
        assert (path, download_config.token) == (f"{root}/dataset_description.json", "token")
        return io.BytesIO(b'{"BIDSVersion": "1.9.0"}')

    monkeypatch.setattr("datasets.data_files.xopen", open_desc)
    assert infer_module_for_data_files_list([recording], download_config=DownloadConfig(token="token")) == ("bids", {})


@require_mne_bids
def test_bids_extensions_match_mne_bids():
    from mne_bids.config import ALLOWED_DATATYPE_EXTENSIONS, EPHY_ALLOWED_DATATYPES

    recordings = {ext for dt in EPHY_ALLOWED_DATATYPES for ext in ALLOWED_DATATYPE_EXTENSIONS[dt]}
    assert recordings - {".ds", ".mefd", ".pdf"} | {".res4"} == set(EXTENSIONS)


@require_mne_bids
@pytest.mark.parametrize("streaming", [False, True])
def test_load_bids(bids_root, streaming):
    rows = list(load_dataset(str(bids_root), split="train", streaming=streaming))
    assert [(r["subject"], r["task"], r["metadata"]["participant"]["sex"]) for r in rows] == [
        ("01", "motor", "F"),
        ("01", "rest", "F"),
        ("02", "rest", "M"),
    ]
    for row, line_freq in zip(rows, (50.0, 50.0, 60.0)):
        assert row["biosignal"].info["line_freq"] == line_freq
        assert list(row["biosignal"].annotations.description) == [f"ev_{row['task']}"]


@require_mne_bids
@pytest.mark.parametrize("filters,tasks", [({"subjects": "01"}, ["motor", "rest"]), ({"tasks": "missing"}, [])])
def test_bids_filters_on_partial_tree(bids_root, tmp_path, filters, tasks):
    shutil.copytree(bids_root, tmp_path, dirs_exist_ok=True)
    (tmp_path / "dataset_description.json").unlink()
    ds = load_dataset("bids", data_dir=str(tmp_path), filters=filters, split="train", streaming=True)
    assert [row["task"] for row in ds.cast_column("biosignal", Biosignal(decode=False))] == tasks


@require_mne_bids
@pytest.mark.parametrize(
    "files,recording",
    [
        (["split-01_meg.fif", "split-02_meg.fif", "acq-crosstalk_meg.fif"], "split-01_meg.fif"),
        (["meg.ds/sub-01_meg.res4", "meg.ds/sub-01_meg.meg4"], "meg.ds"),
    ],
    ids=["split-fif", "ctf-directory"],
)
def test_bids_meg_recordings(tmp_path, files, recording):
    (tmp_path / "dataset_description.json").write_text('{"BIDSVersion": "1.9.0"}')
    for name in files:
        _touch(tmp_path / "sub-01" / "meg" / f"sub-01_{name}")
    rows = load_dataset(str(tmp_path), split="train").cast_column("biosignal", Biosignal(decode=False))
    assert [Path(r["biosignal"]["path"]) for r in rows] == [tmp_path / "sub-01" / "meg" / f"sub-01_{recording}"]
    assert rows[0]["metadata"] == {"participant": None}


@require_mne_bids
@require_nibabel
def test_bids_nifti_and_non_bids_dir(bids_root, tmp_path):
    import nibabel as nib

    shutil.copytree(bids_root, tmp_path, dirs_exist_ok=True)
    bold = _touch(tmp_path / "sub-01" / "ses-01" / "func" / "sub-01_ses-01_task-rest_bold.nii.gz")
    nib.Nifti1Image(np.zeros((2, 2, 2, 3), dtype=np.int16), np.eye(4)).to_filename(bold)
    _touch(tmp_path / "sub-01" / "eye_tracker" / "sub-01_task-rest_eeg.edf")
    rows = list(load_dataset(str(tmp_path), split="train"))
    assert [r["datatype"] for r in rows] == ["eeg", "eeg", "func", "eeg"]
    assert rows[2]["nifti"].shape == (2, 2, 2, 3) and rows[2]["biosignal"] is None and rows[0]["nifti"] is None


@require_mne_bids
def test_biosignal_hub_download(bids_root, tmp_path, monkeypatch):
    import huggingface_hub

    source, snapshot = tmp_path / "source", tmp_path / "snapshot"
    shutil.copytree(bids_root, source)
    recording = "sub-01/ses-01/eeg/sub-01_ses-01_task-rest_eeg.vhdr"

    def ls(self, path, *, revision):
        assert (revision, self.token) == ("refs/pr/1", "token")
        d = source / path.removeprefix("datasets/test/bids").lstrip("/")
        return [{"name": f"{path}/{p.name}", "type": "file" if p.is_file() else "directory"} for p in d.iterdir()]

    def snapshot_download(repo_id, *, revision, allow_patterns, token, **kwargs):
        assert (repo_id, revision, token) == ("test/bids", "refs/pr/1", "token")
        for p in source.rglob("*"):
            rel = p.relative_to(source)
            if p.is_file() and any(fnmatch(rel.as_posix(), pat) for pat in allow_patterns):
                _touch(snapshot / rel).write_bytes(p.read_bytes())
        return str(snapshot)

    monkeypatch.setattr(huggingface_hub.HfFileSystem, "ls", ls)
    monkeypatch.setattr(huggingface_hub, "snapshot_download", snapshot_download)
    raw = Biosignal().decode_example(f"hf://datasets/test/bids@refs%2Fpr%2F1/{recording}", {"test/bids": "token"})
    assert raw.info["line_freq"] == 50.0 and list(raw.annotations.description) == ["ev_rest"]
    downloaded = {p.name for p in snapshot.rglob("*") if p.is_file()}
    assert {"participants.tsv", "sub-01_ses-01_task-rest_eeg.eeg"} <= downloaded
    assert not any("motor" in name or "sub-02" in name for name in downloaded)
