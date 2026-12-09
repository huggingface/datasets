import io
import shutil
from fnmatch import fnmatch
from itertools import islice

import numpy as np
import pytest

from datasets import Biosignal, load_dataset
from datasets.data_files import get_data_patterns
from datasets.download.download_config import DownloadConfig
from datasets.load import infer_module_for_data_files_list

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
        bids_path = mne_bids.BIDSPath(subject=subject, session="01", task=task, datatype="eeg", root=root)
        mne_bids.write_raw_bids(raw, bids_path, allow_preload=True, format="BrainVision", verbose="ERROR")
    return root


def _recording(root, extension=".vhdr", **entities):
    import mne_bids

    entities = {"subject": "01", "session": "01", "task": "rest", "datatype": "eeg", "suffix": "eeg", **entities}
    return mne_bids.BIDSPath(root=root, extension=extension, **entities).fpath


@pytest.mark.parametrize(
    "description,expected",
    [(None, False), ("not json", False), ("[]", False), ("{}", False), ('{"BIDSVersion": 1}', False)]
    + [('{"BIDSVersion": " "}', False), ('{"BIDSVersion": "1.9.0"}', True)],
)
def test_bids_detection(tmp_path, description, expected):
    recording = tmp_path / "sub-01" / "eeg" / "sub-01_task-rest_eeg.edf"
    recording.parent.mkdir(parents=True)
    recording.touch()
    if description is not None:
        (tmp_path / "dataset_description.json").write_text(description, encoding="utf-8-sig")
    assert get_data_patterns(str(tmp_path)) == {"train": ["sub-*/**/sub-*"] if expected else ["**"]}
    assert infer_module_for_data_files_list([str(recording)]) == ("bids" if expected else None, {})


@pytest.mark.parametrize(
    "root", ["hf://datasets/a/b@refs%2Fpr%2F1", "https://huggingface.co/datasets/a/b/resolve/main"]
)
def test_bids_detection_remote(monkeypatch, root):
    recording = root + "/sub-01/meg/sub-01_task-rest_meg.ds/sub-01_task-rest_meg.res4"

    def open_description(path, mode, *, download_config):
        assert (path, download_config.token) == (root + "/dataset_description.json", "token")
        return io.BytesIO(b'{"BIDSVersion": "1.9.0"}')

    def resolve(pattern, *, base_path, download_config):
        if pattern in ("dataset_description.json", "sub-*/**/sub-*"):
            return [root + "/dataset_description.json" if pattern == "dataset_description.json" else recording]
        raise FileNotFoundError

    monkeypatch.setattr("datasets.data_files.xopen", open_description)
    monkeypatch.setattr("datasets.data_files.resolve_pattern", resolve)
    download_config = DownloadConfig(token="token")
    assert get_data_patterns(root, download_config=download_config) == {"train": ["sub-*/**/sub-*"]}
    assert infer_module_for_data_files_list([recording], download_config=download_config) == ("bids", {})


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
        assert row["metadata"]["sidecar"]["PowerLineFrequency"] == row["biosignal"].info["line_freq"] == line_freq
        assert list(row["biosignal"].annotations.description) == [f"ev_{row['task']}"]


@require_mne_bids
@pytest.mark.parametrize("filters,tasks", [({"subjects": "01"}, ["motor", "rest"]), ({"tasks": "missing"}, [])])
def test_bids_filters_on_partial_tree(bids_root, tmp_path, filters, tasks):
    shutil.copytree(bids_root, tmp_path, dirs_exist_ok=True)
    (tmp_path / "dataset_description.json").unlink()
    ds = load_dataset("bids", data_dir=str(tmp_path), filters=filters, split="train", streaming=True, decode=False)
    assert [row["task"] for row in ds] == tasks


@require_mne_bids
def test_bids_streaming_reads_sidecars_lazily(bids_root, tmp_path):
    shutil.copytree(bids_root, tmp_path, dirs_exist_ok=True)
    _recording(tmp_path, ".json", subject="02").write_text("invalid JSON")
    ds = load_dataset(str(tmp_path), streaming=True, split="train", decode=False)
    assert [row["task"] for row in islice(ds, 2)] == ["motor", "rest"]


@require_mne_bids
@pytest.mark.parametrize(
    "files,recording",
    [
        (
            ["task-rest_split-01_meg.fif", "task-rest_split-02_meg.fif", "acq-crosstalk_meg.fif"],
            "task-rest_split-01_meg.fif",
        ),
        (
            ["task-rest_meg.ds/sub-01_task-rest_meg.res4", "task-rest_meg.ds/sub-01_task-rest_meg.meg4"],
            "task-rest_meg.ds",
        ),
    ],
    ids=["split-fif", "ctf-directory"],
)
def test_bids_meg_recordings(tmp_path, files, recording):
    (tmp_path / "dataset_description.json").write_text('{"BIDSVersion": "1.9.0"}')
    meg = tmp_path / "sub-01" / "meg"
    for name in files:
        (meg / f"sub-01_{name}").parent.mkdir(parents=True, exist_ok=True)
        (meg / f"sub-01_{name}").touch()
    assert [row["biosignal"]["path"] for row in load_dataset(str(tmp_path), split="train", decode=False)] == [
        str(meg / f"sub-01_{recording}")
    ]


@require_mne_bids
@require_nibabel
def test_bids_nifti_and_sidecar_inheritance(bids_root, tmp_path):
    import nibabel as nib

    shutil.copytree(bids_root, tmp_path, dirs_exist_ok=True)
    bold = _recording(tmp_path, ".nii.gz", acquisition="high", echo="1", datatype="func", suffix="bold")
    bold.parent.mkdir()
    nib.Nifti1Image(np.zeros((2, 2, 2, 3), dtype=np.int16), np.eye(4)).to_filename(bold)
    ignored = tmp_path / "sub-01" / "eye_tracker" / "sub-01_task-rest_eeg.edf"  # not a BIDS datatype
    ignored.parent.mkdir()
    ignored.touch()
    (tmp_path / "task-rest_bold.json").write_text('{"TaskName": "rest", "RepetitionTime": 2.0}')
    (tmp_path / "task-rest_acq-high_bold.json").write_text('{"TaskName": "high"}')
    (bold.parent / "sub-01_ses-01_bold.json").write_text("[]")  # invalid, skipped
    bold.with_name(bold.name.replace(".nii.gz", ".json")).write_text('{"RepetitionTime": 1.5}')

    rows = list(load_dataset(str(tmp_path), split="train"))
    assert [row["datatype"] for row in rows] == ["eeg", "eeg", "func", "eeg"]
    assert all(row["nifti"] is None for row in rows if row["datatype"] == "eeg")
    assert rows[2]["nifti"].shape == (2, 2, 2, 3) and rows[2]["biosignal"] is None
    assert rows[2]["metadata"]["sidecar"] == {"TaskName": "high", "RepetitionTime": 1.5}


@require_mne_bids
@pytest.mark.parametrize(
    "url",
    ["hf://datasets/test/bids@refs%2Fpr%2F1/", "https://huggingface.co/datasets/test/bids/resolve/refs%2Fpr%2F1/"],
)
def test_biosignal_hub_download(bids_root, tmp_path, monkeypatch, url):
    import huggingface_hub

    source, snapshot = tmp_path / "source", tmp_path / "snapshot"
    shutil.copytree(bids_root, source)
    header = _recording(source)
    data = header.with_suffix(".eeg")  # companion names need not match the header's
    header.write_text(header.read_text().replace(data.name, "signal.eeg"))
    data.rename(data.with_name("signal.eeg"))

    def ls(self, path, *, revision):
        assert (revision, self.token) == ("refs/pr/1", "token")
        directory = source / path.removeprefix("datasets/test/bids/")
        return [
            {"name": f"{path}/{p.name}", "type": "file" if p.is_file() else "directory"} for p in directory.iterdir()
        ]

    def snapshot_download(repo_id, *, revision, allow_patterns, token, **kwargs):
        assert (repo_id, revision, token) == ("test/bids", "refs/pr/1", "token")
        for path in source.rglob("*"):
            if path.is_file() and any(fnmatch(path.relative_to(source).as_posix(), p) for p in allow_patterns):
                (snapshot / path.relative_to(source)).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, snapshot / path.relative_to(source))
        return str(snapshot)

    monkeypatch.setattr(huggingface_hub.HfFileSystem, "ls", ls)
    monkeypatch.setattr(huggingface_hub, "snapshot_download", snapshot_download)
    recording = header.relative_to(source).as_posix()
    raw = Biosignal().decode_example(url + recording, token_per_repo_id={"test/bids": "token"})
    assert raw.info["line_freq"] == 50.0 and list(raw.annotations.description) == ["ev_rest"]
    np.testing.assert_allclose(raw.get_data(), 1e-5, atol=1e-8)
    assert (snapshot / "participants.tsv").is_file() and not (snapshot / "sub-02").exists()
