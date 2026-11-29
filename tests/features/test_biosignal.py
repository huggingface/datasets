"""Tests for the Biosignal feature type."""

import shutil
from types import SimpleNamespace

import numpy as np
import pytest

import datasets
from datasets import Biosignal, Dataset, Features, Value


require_mne = pytest.mark.skipif(not datasets.config.MNE_AVAILABLE, reason="mne is not installed")
require_mne_bids = pytest.mark.skipif(
    not (datasets.config.MNE_AVAILABLE and datasets.config.MNE_BIDS_AVAILABLE),
    reason="mne and mne_bids are not installed",
)


def _make_raw(ch_type: str = "eeg", sfreq: float = 100.0):
    import mne

    info = mne.create_info(["Ch1", "Ch2"], sfreq=sfreq, ch_types=ch_type)
    data = np.array([[1e-5, -1e-5] * 50, [-2e-5, 2e-5] * 50], dtype=np.float64)
    raw = mne.io.RawArray(data, info, verbose="ERROR")
    raw.info["line_freq"] = 50.0
    return raw


def test_biosignal_storage_and_schema(tmp_path, monkeypatch):
    feature = Biosignal(decode=False)
    features = Features({"signal": feature})
    assert Features.from_dict(features.to_dict()) == features
    assert feature.flatten() == {"bytes": Value("binary"), "path": Value("string")}

    path = tmp_path / "recording.edf"
    path.touch()
    dataset = Dataset.from_dict({"signal": [path, bytearray(b"raw")]}, features=features)
    assert list(dataset["signal"]) == [{"path": str(path), "bytes": None}, {"path": None, "bytes": b"raw"}]
    with pytest.raises(ValueError, match="should have one of 'path' or 'bytes'"):
        feature.encode_example({"path": None, "bytes": None})

    monkeypatch.setattr(datasets.config, "MNE_AVAILABLE", False)
    with pytest.raises(ImportError, match="install 'mne'"):
        Biosignal().decode_example(str(path))


@require_mne
@pytest.mark.parametrize("storage", ["standalone-fif", "edf-bytes"])
def test_biosignal_decode_and_map(tmp_path, storage):
    import mne

    raw = _make_raw()
    if storage == "standalone-fif":
        path = tmp_path / "sub-01_task-rest_eeg.fif"
        raw.save(path, verbose="ERROR")
        value = str(path)
    else:
        path = tmp_path / "sample.edf"
        mne.export.export_raw(path, raw, fmt="edf", verbose="ERROR")
        value = {"path": path.name, "bytes": path.read_bytes()}

    ds = Dataset.from_dict({"biosignal": [value]}, features=Features({"biosignal": Biosignal()}))
    loaded = ds[0]["biosignal"]
    assert isinstance(loaded, mne.io.BaseRaw)
    assert loaded.preload == (storage == "edf-bytes")
    np.testing.assert_allclose(loaded.get_data(), raw.get_data(), atol=1e-7)

    mapped = ds.map(lambda x: {"biosignal": x["biosignal"].load_data().pick(["Ch1"])})
    assert mapped[0]["biosignal"].ch_names == ["Ch1"]


@require_mne
@pytest.mark.parametrize(
    "path", ["", "../../private.fif", "/private.fif", r"C:\private.fif", "C:private.fif", r"sub-01\..\private.fif"]
)
def test_biosignal_rejects_unsafe_hub_paths(monkeypatch, path):
    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "parse_hf_uri", lambda *args, **kwargs: SimpleNamespace(path_in_repo=path))
    with pytest.raises(ValueError, match="must stay inside"):
        Biosignal().decode_example("hf://datasets/test/bids/recording.fif")


@require_mne_bids
@pytest.mark.parametrize(
    "fmt,ext,datatype",
    [
        ("BrainVision", ".vhdr", "eeg"),
        ("EDF", ".edf", "eeg"),
        ("FIF", ".fif", "meg"),
    ],
)
def test_biosignal_bids_round_trip(tmp_path, fmt, ext, datatype):
    import mne
    import mne_bids

    raw = _make_raw(ch_type="eeg" if datatype == "eeg" else "mag")
    raw.set_annotations(mne.Annotations(onset=[0.1], duration=[0.2], description=["stimulus"]))
    bids_root = tmp_path / "bids_root"
    bp = mne_bids.BIDSPath(
        subject="01",
        session="01",
        task="rest",
        run="01",
        datatype=datatype,
        suffix=datatype,
        extension=ext,
        root=bids_root,
    )
    mne_bids.write_raw_bids(raw, bp, allow_preload=True, format=fmt, verbose="ERROR")

    ds = Dataset.from_dict({"biosignal": [str(bp.fpath)]}, features=Features({"biosignal": Biosignal()}))
    decoded = ds[0]["biosignal"]
    assert decoded.info["line_freq"] == 50.0 and list(decoded.annotations.description) == ["stimulus"]

    saved_path = tmp_path / "saved_dataset"
    ds.save_to_disk(str(saved_path))
    if fmt == "BrainVision":
        channels = bp.copy().update(suffix="channels", extension=".tsv").fpath
        channels.write_text(channels.read_text().replace("\ttype\t", "\tinvalid_type\t", 1))
        with pytest.raises(KeyError, match="type"):
            _ = ds[0]["biosignal"]
    shutil.rmtree(bids_root)
    reloaded = datasets.load_from_disk(str(saved_path))
    assert reloaded.cast_column("biosignal", Biosignal(decode=False))[0]["biosignal"]["path"].endswith(".fif")
    reloaded_raw = reloaded[0]["biosignal"]
    assert reloaded_raw.info["line_freq"] == 50.0 and list(reloaded_raw.annotations.description) == ["stimulus"]
    np.testing.assert_allclose(reloaded_raw.get_data(), raw.get_data(), atol=1e-4)
