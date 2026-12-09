from types import SimpleNamespace

import numpy as np
import pytest

import datasets
from datasets import Biosignal, Dataset, Features, Value

from ..utils import require_mne, require_mne_bids


def _make_raw(ch_type="eeg"):
    import mne

    raw = mne.io.RawArray(np.array([[1e-5, -1e-5] * 50] * 2), mne.create_info(2, 100.0, ch_type), verbose="ERROR")
    raw.info["line_freq"] = 50.0
    raw.set_annotations(mne.Annotations([0.1], [0.2], ["stimulus"]))
    return raw


def test_biosignal_storage_and_schema(tmp_path, monkeypatch):
    features = Features({"signal": Biosignal(decode=False)})
    assert Features.from_dict(features.to_dict()) == features
    assert features["signal"].flatten() == {"bytes": Value("binary"), "path": Value("string")}
    path = tmp_path / "recording.edf"
    dataset = Dataset.from_dict({"signal": [path, bytearray(b"raw")]}, features=features)
    assert list(dataset["signal"]) == [{"path": str(path), "bytes": None}, {"path": None, "bytes": b"raw"}]
    with pytest.raises(ValueError, match="should have one of 'path' or 'bytes'"):
        Biosignal().encode_example({"path": None, "bytes": None})
    monkeypatch.setattr(datasets.config, "MNE_AVAILABLE", False)
    with pytest.raises(ImportError, match="install 'mne'"):
        Biosignal().decode_example(str(path))


@require_mne
@pytest.mark.parametrize("from_bytes", [False, True])
def test_biosignal_decode(tmp_path, from_bytes):
    raw = _make_raw()
    path = tmp_path / "sub-01_task-rest_eeg.edf"  # not inside a BIDS tree, so read with mne alone
    raw.export(path, verbose="ERROR")
    value = {"path": path.name, "bytes": path.read_bytes()} if from_bytes else str(path)
    loaded = Dataset.from_dict({"biosignal": [value]}, features=Features({"biosignal": Biosignal()}))[0]["biosignal"]
    assert loaded.preload == from_bytes
    np.testing.assert_allclose(loaded.get_data(), raw.get_data(), atol=1e-7)


@require_mne
@pytest.mark.parametrize("path", ["", "../x.fif", "/x.fif", r"C:\x.fif", "C:x.fif", r"sub-01\..\x.fif"])
def test_biosignal_rejects_unsafe_hub_paths(monkeypatch, path):
    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "parse_hf_uri", lambda *args, **kwargs: SimpleNamespace(path_in_repo=path))
    with pytest.raises(ValueError, match="must stay inside"):
        Biosignal().decode_example("hf://datasets/test/bids/recording.fif")


@require_mne_bids
@pytest.mark.parametrize("fmt,datatype", [("BrainVision", "eeg"), ("EDF", "eeg"), ("FIF", "meg")])
def test_biosignal_reads_bids_sidecars(tmp_path, fmt, datatype):
    import mne_bids

    bids_path = mne_bids.BIDSPath(subject="01", task="rest", datatype=datatype, root=tmp_path)
    bids_path = mne_bids.write_raw_bids(
        _make_raw("eeg" if datatype == "eeg" else "mag"), bids_path, allow_preload=True, format=fmt, verbose="ERROR"
    )
    ds = Dataset.from_dict({"biosignal": [str(bids_path.fpath)]}, features=Features({"biosignal": Biosignal()}))
    assert ds[0]["biosignal"].info["line_freq"] == 50.0
    assert list(ds[0]["biosignal"].annotations.description) == ["stimulus"]
    channels = bids_path.copy().update(suffix="channels", extension=".tsv").fpath
    channels.write_text(channels.read_text().replace("\ttype\t", "\tinvalid_type\t", 1))
    with pytest.raises(KeyError, match="type"):  # the sidecars are read
        ds[0]["biosignal"]
