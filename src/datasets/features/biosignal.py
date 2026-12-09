import functools
import tempfile
from dataclasses import dataclass, field
from glob import escape
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, ClassVar, Optional, Union

import pyarrow as pa

from .. import config
from ..data_files import _split_bids_path
from ..download.download_config import DownloadConfig
from ..utils.file_utils import is_local_path, xbasename, xopen
from .bio_sequence import _cast_to_bytes_path_struct, _resolve_token


if TYPE_CHECKING:
    import mne

    from .features import FeatureType


@dataclass
class Biosignal:
    """**Experimental.** [`Feature`] to read electrophysiology recordings (EEG, MEG, iEEG, EMG, fNIRS) with MNE.

    Input: a `str` or `Path` path/URL, `bytes`, or `{"path": ..., "bytes": ...}`. Recordings inside a BIDS tree are
    read lazily (`preload=False`) with `mne_bids.read_raw_bids` so BIDS sidecars are applied.

    Args:
        decode (`bool`, defaults to `True`):
            Whether to decode the recording. If `False`, returns `{"path": path, "bytes": bytes}`.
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
        if isinstance(value, (str, Path)):
            return {"path": str(value.absolute()) if isinstance(value, Path) else value, "bytes": None}
        if isinstance(value, (bytes, bytearray)):
            return {"path": None, "bytes": bytes(value)}
        if isinstance(value, dict) and (value.get("path") is not None or value.get("bytes") is not None):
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
        bids = config.MNE_BIDS_AVAILABLE and path is not None and _split_bids_path(path) is not None
        if bytes_ is None and not is_local_path(path):
            token = _resolve_token(path, token_per_repo_id or {})
            if bids and path.startswith(("hf://datasets/", config.HF_ENDPOINT + "/datasets/")):
                path = _download_bids_recording(path, token)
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
        from .features import Value

        return self if self.decode else {"bytes": Value("binary"), "path": Value("string")}

    def cast_storage(self, storage: Union[pa.StringArray, pa.BinaryArray, pa.StructArray]) -> pa.StructArray:
        """Cast an Arrow array to the Biosignal arrow storage type."""
        return _cast_to_bytes_path_struct(storage, self.pa_type)


@functools.lru_cache(maxsize=128)
def _list_hub_sidecars(
    repo_id: str, revision: Optional[str], parent: str, token: Optional[Union[bool, str]], endpoint: str
) -> tuple[str, ...]:
    from huggingface_hub import HfFileSystem

    fs = HfFileSystem(token=token, endpoint=endpoint)
    path = f"datasets/{repo_id}" if parent == "." else f"datasets/{repo_id}/{parent}"
    patterns = []
    for entry in fs.ls(path, revision=revision):
        if entry["type"] != "file":
            continue
        name = PurePosixPath(entry["name"]).name
        if name.endswith((".json", ".tsv")):
            patterns.append(escape(name if parent == "." else f"{parent}/{name}"))
    return tuple(patterns)


def _download_bids_recording(url: str, token) -> str:
    """Download a BIDS recording from the Hub with the files that share its name and the sidecars it inherits."""
    from huggingface_hub import parse_hf_uri, snapshot_download
    from mne_bids import get_bids_path_from_fname

    resolved = parse_hf_uri(url, endpoint=config.HF_ENDPOINT)
    recording = PurePosixPath(resolved.path_in_repo)
    if (
        ".." in recording.parts
        or recording.is_absolute()
        or "\\" in str(recording)
        or PureWindowsPath(recording).drive
    ):
        raise ValueError("A Hub recording path must stay inside its repository.")
    # BIDS names the companion files (`.eeg`, `.fdt`, FIF splits, ...) and per-recording sidecars with this stem
    stem = get_bids_path_from_fname(recording.name, check=False).update(split=None, suffix=None, extension=None)
    directory = escape(recording.parent.as_posix())
    allow_patterns = [
        f"{directory}/{escape(stem.basename)}_*",
        *(f"{directory}/*{suffix}.*" for suffix in ("electrodes", "coordsystem", "optodes", "markers", "headshape")),
    ]
    if not config.HF_HUB_OFFLINE:  # the sidecars above the recording directory
        for parent in recording.parents[1:]:
            allow_patterns.extend(
                _list_hub_sidecars(resolved.id, resolved.revision, parent.as_posix(), token, config.HF_ENDPOINT)
            )
    snapshot = snapshot_download(
        resolved.id,
        repo_type=resolved.type,
        revision=resolved.revision,
        allow_patterns=allow_patterns,
        token=token,
        endpoint=config.HF_ENDPOINT,
        local_files_only=config.HF_HUB_OFFLINE,
    )
    return str(Path(snapshot) / recording)
