from types import SimpleNamespace

import numpy as np
import pytest

import datasets
from datasets import Biosignal, Dataset, Features, List, Value

from ..utils import require_mne, require_mne_bids


def test_biosignal_storage_and_schema(tmp_path, monkeypatch):
    features = Features({"signal": Biosignal(decode=False)})
    assert Features.from_dict(features.to_dict()) == features
    assert features["signal"].flatten() == {
        "bytes": Value("binary"),
        "path": Value("string"),
        "files": List(Value("string")),
    }
    path = tmp_path / "recording.vhdr"
    files = [str(path), str(path.with_suffix(".eeg"))]
    dataset = Dataset.from_dict(
        {"signal": [path, bytearray(b"raw"), {"path": str(path), "files": files}]}, features=features
    )
    assert list(dataset["signal"]) == [
        {"path": str(path), "bytes": None, "files": None},
        {"path": None, "bytes": b"raw", "files": None},
        {"path": str(path), "bytes": None, "files": files},
    ]
    with pytest.raises(ValueError, match="should have one of 'path' or 'bytes'"):
        Biosignal().encode_example({"path": None, "bytes": None})
    monkeypatch.setattr(datasets.config, "MNE_AVAILABLE", False)
    with pytest.raises(ImportError, match="install 'mne'"):
        Biosignal().decode_example(str(path))


@require_mne
@pytest.mark.parametrize("from_bytes", [False, True])
def test_biosignal_decode(tmp_path, from_bytes):
    import mne

    raw = mne.io.RawArray(np.full((2, 100), 1e-5), mne.create_info(2, 100.0, "eeg"), verbose="ERROR")
    path = tmp_path / "sub-07" / "misc" / "recording_raw.fif"  # below a subject directory, but not a BIDS recording
    path.parent.mkdir(parents=True)
    raw.save(path, verbose="ERROR")
    value = {"path": path.name, "bytes": path.read_bytes()} if from_bytes else str(path)
    loaded = Dataset.from_dict({"biosignal": [value]}, features=Features({"biosignal": Biosignal()}))[0]["biosignal"]
    assert loaded.preload == from_bytes
    np.testing.assert_allclose(loaded.get_data(), raw.get_data())


@require_mne_bids
@pytest.mark.parametrize("path", ["sub-01/../../x.edf", "/sub-01/eeg/x.edf", r"C:\sub-01\eeg\x.edf"])
def test_biosignal_rejects_unsafe_hub_paths(monkeypatch, path):
    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "parse_hf_uri", lambda *args, **kwargs: SimpleNamespace(path_in_repo=path))
    url = "hf://datasets/test/bids/sub-01/eeg/sub-01_task-rest_eeg.edf"
    with pytest.raises(ValueError, match="must stay inside"):
        Biosignal().decode_example({"path": url, "bytes": None, "files": [url]})
