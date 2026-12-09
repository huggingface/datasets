import tempfile
from dataclasses import dataclass, field
from glob import escape
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, ClassVar, Optional, Union

import pyarrow as pa

from .. import config
from ..data_files import _split_bids_path
from ..download.download_config import DownloadConfig
from ..table import array_cast
from ..utils.file_utils import is_local_path, xbasename, xopen
from .bio_sequence import _cast_to_bytes_path_struct, _resolve_token


if TYPE_CHECKING:
    import mne

    from .features import FeatureType


@dataclass
class Biosignal:
    """**Experimental.** [`Feature`] to read electrophysiology recordings (EEG, MEG, iEEG, EMG, fNIRS) with MNE.

    Input: a `str` or `Path` path/URL, `bytes`, or `{"path": ..., "bytes": ..., "files": ...}`, where the optional
    `files` lists every file the recording needs: the recording, its companions (e.g. BrainVision `.eeg` and `.vmrk`)
    and, for BIDS, its sidecars. Recordings are read lazily (`preload=False`) with `mne.io.read_raw`, or with
    `mne_bids.read_raw_bids` inside a BIDS tree so that BIDS sidecars are applied.

    Args:
        decode (`bool`, defaults to `True`):
            Whether to decode the recording. If `False`, returns `{"path": path, "bytes": bytes, "files": files}`.
    """

    decode: bool = True
    id: Optional[str] = field(default=None, repr=False)

    # Automatically constructed
    dtype: ClassVar[str] = "mne.io.BaseRaw"
    pa_type: ClassVar[Any] = pa.struct({"bytes": pa.binary(), "path": pa.string(), "files": pa.list_(pa.string())})
    _type: str = field(default="Biosignal", init=False, repr=False)

    def __call__(self):
        return self.pa_type

    def encode_example(self, value: Union[str, Path, bytes, bytearray, dict]) -> dict:
        if isinstance(value, (str, Path)):
            return {"path": str(value.absolute()) if isinstance(value, Path) else value, "bytes": None, "files": None}
        if isinstance(value, (bytes, bytearray)):
            return {"path": None, "bytes": bytes(value), "files": None}
        if isinstance(value, dict) and (value.get("path") is not None or value.get("bytes") is not None):
            return {"path": value.get("path"), "bytes": value.get("bytes"), "files": value.get("files")}
        raise ValueError(f"A biosignal sample should have one of 'path' or 'bytes', but got {value}.")

    def decode_example(self, value: Union[str, dict], token_per_repo_id=None) -> "mne.io.BaseRaw":
        """Decode example biosignal file into an `mne.io.BaseRaw` object."""
        if not self.decode:
            raise RuntimeError("Decoding is disabled for this feature. Please use Biosignal(decode=True) instead.")
        if not config.MNE_AVAILABLE:
            raise ImportError("To support decoding biosignal files, please install 'mne'.")
        import mne

        path, bytes_, files = (
            (value, None, None) if isinstance(value, str) else (value["path"], value["bytes"], value.get("files"))
        )
        if path is None and bytes_ is None:
            raise ValueError(f"A biosignal should have one of 'path' or 'bytes' but both are None in {value}.")
        bids = config.MNE_BIDS_AVAILABLE and path is not None and _split_bids_path(path) is not None
        if bytes_ is None and not is_local_path(path):
            token = _resolve_token(path, token_per_repo_id or {})
            if files and path.startswith(("hf://datasets/", config.HF_ENDPOINT + "/datasets/")):
                path = _download_hub_files(path, files, token)
            else:
                with xopen(path, "rb", download_config=DownloadConfig(token=token)) as f:
                    bytes_ = f.read()
        if bytes_ is not None:
            # tempfile until mne>=1.14 supports BytesIO across readers (mne-tools/mne-python#14516, #14517)
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_path = Path(tmpdir) / (xbasename(path) if path else "raw.fif")
                tmp_path.write_bytes(bytes_)
                return mne.io.read_raw(tmp_path, preload=True, verbose="ERROR")
        if bids:
            import mne_bids

            return mne_bids.read_raw_bids(path, verbose="ERROR")
        return mne.io.read_raw(path, verbose="ERROR")

    def flatten(self) -> Union["FeatureType", dict[str, "FeatureType"]]:
        """If in the decodable state, return the feature itself, otherwise flatten the feature into a dictionary."""
        from .features import List, Value

        return (
            self
            if self.decode
            else {"bytes": Value("binary"), "path": Value("string"), "files": List(Value("string"))}
        )

    def cast_storage(self, storage: Union[pa.StringArray, pa.BinaryArray, pa.StructArray]) -> pa.StructArray:
        """Cast an Arrow array to the Biosignal arrow storage type."""
        has_files = pa.types.is_struct(storage.type) and storage.type.get_field_index("files") >= 0
        files = storage.field("files") if has_files else pa.nulls(len(storage), self.pa_type.field("files").type)
        base = _cast_to_bytes_path_struct(storage, pa.struct({"bytes": pa.binary(), "path": pa.string()}))
        arrays = [base.field("bytes"), base.field("path"), files]
        return array_cast(
            pa.StructArray.from_arrays(arrays, ["bytes", "path", "files"], mask=base.is_null()), self.pa_type
        )


def _download_hub_files(url: str, files: list[str], token) -> str:
    """Download the listed files of a Hub recording (e.g. its companions and BIDS sidecars) and return its local path."""
    from huggingface_hub import parse_hf_uri, snapshot_download

    resolved = parse_hf_uri(url, endpoint=config.HF_ENDPOINT)
    recording = PurePosixPath(resolved.path_in_repo)
    if (
        ".." in recording.parts
        or recording.is_absolute()
        or "\\" in str(recording)
        or PureWindowsPath(recording).drive
    ):
        raise ValueError("A Hub recording path must stay inside its repository.")
    snapshot = snapshot_download(
        resolved.id,
        repo_type=resolved.type,
        revision=resolved.revision,
        allow_patterns=[escape(parse_hf_uri(f, endpoint=config.HF_ENDPOINT).path_in_repo) for f in files],
        token=token,
        endpoint=config.HF_ENDPOINT,
        local_files_only=config.HF_HUB_OFFLINE,
    )
    return str(Path(snapshot) / recording)
