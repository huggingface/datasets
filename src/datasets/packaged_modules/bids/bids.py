"""Loader for BIDS (Brain Imaging Data Structure) datasets: one row per recording."""

import functools
import glob
import json
import os
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Optional

import pyarrow as pa

import datasets
from datasets.builder import Key
from datasets.data_files import _split_bids_path


# Recording extensions that data files resolution would otherwise drop, since it runs before mne-bids is imported.
# CTF `.ds` and MEF3 `.mefd` directories are found through the files they contain (`.res4`, `.mef`).
EXTENSIONS = [".vhdr", ".edf", ".bdf", ".set", ".fif", ".con", ".sqd", ".res4", ".mef", ".nwb", ".snirf"]


@dataclass
class BidsConfig(datasets.BuilderConfig):
    """BuilderConfig for BIDS datasets.

    Args:
        filters (`dict`, *optional*):
            Keyword arguments of `mne_bids.find_matching_paths` that select the recordings, e.g.
            `{"subjects": "01", "tasks": ["rest"]}`. `datatypes` defaults to the BIDS datatypes.
        decode (`bool`, defaults to `True`):
            Whether to decode the [`Biosignal`] and [`Nifti`] columns.
        features ([`Features`], *optional*):
            Explicit features schema override.
    """

    filters: Optional[dict] = None
    decode: bool = True
    features: Optional[datasets.Features] = None


class Bids(datasets.ArrowBasedBuilder):
    """One row per recording: a [`Biosignal`] or [`Nifti`] column, the BIDS entities, and a `metadata` column with
    the inherited JSON sidecars and the `participants.tsv` row."""

    BUILDER_CONFIG_CLASS = BidsConfig

    def _info(self):
        return datasets.DatasetInfo(features=self.config.features)

    def _split_generators(self, dl_manager):
        if not datasets.config.MNE_BIDS_AVAILABLE:
            raise ImportError("To load BIDS datasets, please install 'mne-bids'.")
        from mne_bids import find_matching_paths, read_participants
        from mne_bids.config import _BIDS_DATATYPES, ALLOWED_DATATYPE_EXTENSIONS, EPHY_ALLOWED_DATATYPES

        # `open`, `glob` and `os.path` are patched to also work on remote files; mne-bids only gets path strings
        json_glob = functools.cache(lambda pattern: glob.glob(pattern, recursive=True))
        recordings = {ext for datatype in EPHY_ALLOWED_DATATYPES for ext in ALLOWED_DATATYPE_EXTENSIONS[datatype]}
        filters = {
            "datatypes": _BIDS_DATATYPES,
            "extensions": [*recordings, ".nii", ".nii.gz"],
            **(self.config.filters or {}),
        }
        participants = {}  # BIDS root -> subject -> participants.tsv row
        splits = {}
        for split, files in self.config.data_files.items():
            fnames = defaultdict(list)  # BIDS root -> data files relative to it
            for root, fname in filter(None, map(_split_bids_path, files)):
                fnames[root].append(fname)
            splits[split] = []
            for root, root_fnames in fnames.items():
                if root not in participants:
                    tsv = os.path.join(root, "participants.tsv")
                    participants[root] = {}
                    if os.path.exists(tsv):
                        with open(tsv, "rb") as f:
                            participants[root] = read_participants(tsv, content=f.read())
                for bids_path in find_matching_paths(root, **filters, ignore_json=True, fnames=root_fnames):
                    if bids_path.split not in (None, "01") or bids_path.acquisition == "crosstalk":
                        continue  # a split FIF continuation (the recording is read from split-01), or MEG crosstalk
                    path = os.path.join(root, *bids_path.fpath.relative_to(bids_path.root).parts)
                    sidecars = json_glob(os.path.join(root, "*.json")) + json_glob(
                        os.path.join(root, f"sub-{bids_path.subject}", "**", "*.json")
                    )
                    splits[split].append(
                        {
                            "biosignal" if bids_path.datatype in EPHY_ALLOWED_DATATYPES else "nifti": {
                                "path": path,
                                "bytes": None,
                            },
                            **{
                                key: value
                                for key, value in bids_path.entities.items()
                                if value is not None and key != "split"
                            },
                            "datatype": bids_path.datatype,
                            "suffix": bids_path.suffix,
                            "extension": bids_path.extension,
                            "sidecars": bids_path.find_matching_sidecar(
                                extension=".json", inherit=True, candidates=sidecars, on_error="ignore"
                            ),
                            "participant": participants[root].get(bids_path.subject),
                        }
                    )

        if self.info.features is None:
            typed = {
                "biosignal": datasets.Biosignal(decode=self.config.decode),
                "nifti": datasets.Nifti(decode=self.config.decode),
            }
            columns = dict.fromkeys(col for rows in splits.values() for row in rows for col in row)
            columns = [col for col in columns if col not in ("sidecars", "participant")]
            self.info.features = datasets.Features(
                {**{col: typed.get(col, datasets.Value("string")) for col in columns}, "metadata": datasets.Json()}
            )
        return [datasets.SplitGenerator(name=split, gen_kwargs={"rows": rows}) for split, rows in splits.items()]

    def _generate_shards(self, rows: list[dict[str, Any]]) -> Iterator[str]:
        for row in rows:
            yield (row.get("biosignal") or row["nifti"])["path"]

    def _generate_tables(self, rows: list[dict[str, Any]]) -> Iterator[tuple[Key, pa.Table]]:
        schema = self.info.features.arrow_schema
        sidecar_json = {}
        for i, row in enumerate(rows):
            for path in row["sidecars"]:
                if path not in sidecar_json:
                    with open(path, "rb") as f:
                        sidecar_json[path] = json.load(f)
            # lower-level sidecars override higher ones; BIDS sidecars are JSON objects, but real datasets also ship
            # invalid ones such as `[]`, which are skipped
            objects = [sidecar_json[path] for path in row["sidecars"] if isinstance(sidecar_json[path], dict)]
            # same keys as mne_bids.BIDSPath.read_metadata()
            metadata = {
                "sidecar": {k: v for obj in objects for k, v in obj.items()},
                "participant": row["participant"],
            }
            table_row = {col: row.get(col) for col in schema.names} | {"metadata": json.dumps(metadata, default=str)}
            yield Key(i, 0), pa.Table.from_pylist([table_row], schema=schema)
        if not rows:
            yield Key(0, 0), schema.empty_table()
