import tempfile
from dataclasses import dataclass, field
from glob import escape
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, ClassVar, Optional, Union

import pyarrow as pa

from .. import config
from ..download.download_config import DownloadConfig
from ..utils.file_utils import is_local_path, xbasename, xopen
from .bio_sequence import _cast_to_bytes_path_struct, _resolve_token


if TYPE_CHECKING:
    import mne

    from .features import FeatureType


@dataclass
class Biosignal:
    """
    **Experimental.**
    Biosignal [`Feature`] to read electrophysiology recordings (EEG, MEG, iEEG, EMG, fNIRS) with MNE-Python.

    Input: a `str` or `pathlib.Path` path or URL, `bytes`, or a `dict` with the keys `path` and `bytes`.
    A recording inside a BIDS dataset is read with `mne_bids.read_raw_bids`, so its sidecars are applied.
    Recordings are read lazily (`preload=False`).

    Args:
        decode (`bool`, defaults to `True`):
            Whether to decode the recording. If `False`, returns `{"path": path, "bytes": bytes}`.

    Example:

    ```py
    >>> from datasets import load_dataset
    >>> ds = load_dataset("bids", data_dir="path/to/bids", split="train")
    >>> ds[0]["biosignal"]
    <RawBrainVision | sub-01_task-rest_eeg.vhdr, 64 x 10000 (40.0 s), ~35 kB, data not loaded>
    ```
    """

    decode: bool = True
    id: Optional[str] = field(default=None, repr=False)

    # Automatically constructed
    dtype: ClassVar[str] = "mne.io.BaseRaw"
    pa_type: ClassVar[Any] = pa.struct({"bytes": pa.binary(), "path": pa.string()})
    _type: str = field(default="Biosignal", init=False, repr=False)

    def __call__(self):
        return self.pa_type

    def encode_example(self, value: Union[str, Path, bytes, bytearray, dict]) -> dict:
        """Encode example into a format for Arrow."""
        if isinstance(value, (str, Path)):
            return {"path": str(value), "bytes": None}
        elif isinstance(value, (bytes, bytearray)):
            return {"path": None, "bytes": bytes(value)}
        elif isinstance(value, dict) and (value.get("path") is not None or value.get("bytes") is not None):
            return {"path": value.get("path"), "bytes": value.get("bytes")}
        raise ValueError(f"A biosignal sample should have one of 'path' or 'bytes', but got {value}.")

    def decode_example(self, value: Union[str, dict], token_per_repo_id=None) -> "mne.io.BaseRaw":
        """Decode example biosignal file into an `mne.io.BaseRaw` object."""
        if not self.decode:
            raise RuntimeError("Decoding is disabled for this feature. Please use Biosignal(decode=True) instead.")
        if not config.MNE_AVAILABLE:
            raise ImportError("To support decoding biosignal files, please install 'mne'.")
        import mne

        path, bytes_ = (value, None) if isinstance(value, str) else (value["path"], value["bytes"])
        if path is None and bytes_ is None:
            raise ValueError(f"A biosignal should have one of 'path' or 'bytes' but both are None in {value}.")
        if bytes_ is None and not is_local_path(path):
            download_config = DownloadConfig(token=_resolve_token(path, token_per_repo_id or {}))
            if path.startswith(("hf://datasets/", config.HF_ENDPOINT + "/datasets/")):
                from huggingface_hub import HfFileSystem, parse_hf_uri, snapshot_download

                resolved = parse_hf_uri(path, endpoint=config.HF_ENDPOINT)
                recording = PurePosixPath(resolved.path_in_repo)
                if (
                    not recording.parts
                    or recording.is_absolute()
                    or ".." in recording.parts
                    or "\\" in str(recording)
                    or PureWindowsPath(recording).drive
                ):
                    raise ValueError("A Hub recording path must stay inside its repository.")
                # The recording directory holds the recording and its companion files, whatever their names. The
                # directories above it hold the sidecars it inherits and participants.tsv.
                allow_patterns = [f"{escape(recording.parent.as_posix())}/*"]
                if not config.HF_HUB_OFFLINE:
                    fs = HfFileSystem(token=download_config.token, endpoint=config.HF_ENDPOINT)
                    for directory in recording.parents[1:]:
                        for entry in fs.ls(
                            f"datasets/{resolved.id}/{directory.as_posix()}", revision=resolved.revision
                        ):
                            name = PurePosixPath(entry["name"]).name
                            if entry["type"] == "file" and name.endswith((".json", ".tsv")):
                                allow_patterns.append(escape((directory / name).as_posix()))
                snapshot = snapshot_download(
                    resolved.id,
                    repo_type=resolved.type,
                    revision=resolved.revision,
                    allow_patterns=allow_patterns,
                    token=download_config.token,
                    endpoint=config.HF_ENDPOINT,
                    local_files_only=config.HF_HUB_OFFLINE,
                )
                path = str(Path(snapshot) / recording)
            else:
                with xopen(path, "rb", download_config=download_config) as f:
                    bytes_ = f.read()

        if bytes_ is not None:
            # tempfile until mne>=1.14 supports BytesIO across readers (mne-tools/mne-python#14516, #14517)
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_path = Path(tmpdir) / (xbasename(path) if path else "raw.fif")
                tmp_path.write_bytes(bytes_)
                return mne.io.read_raw(tmp_path, preload=True, verbose="ERROR")
        fname = xbasename(path)
        if (
            config.MNE_BIDS_AVAILABLE
            and fname.startswith("sub-")
            and fname.split("_", 1)[0] in Path(path).parent.parts
        ):
            import mne_bids

            return mne_bids.read_raw_bids(path, verbose="ERROR")
        return mne.io.read_raw(path, verbose="ERROR")

    def flatten(self) -> Union["FeatureType", dict[str, "FeatureType"]]:
        """If in the decodable state, return the feature itself, otherwise flatten the feature into a dictionary."""
        from .features import Value

        return self if self.decode else {"bytes": Value("binary"), "path": Value("string")}

    def cast_storage(self, storage: Union[pa.StringArray, pa.BinaryArray, pa.StructArray]) -> pa.StructArray:
        """Cast an Arrow array to the Biosignal arrow storage type."""
        return _cast_to_bytes_path_struct(storage, self.pa_type)
