"""Loader for BIDS (Brain Imaging Data Structure) datasets: one row per recording."""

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
# CTF `.ds` directories are found through the `.res4` file they contain.
EXTENSIONS = [".vhdr", ".edf", ".bdf", ".set", ".fif", ".con", ".sqd", ".res4", ".nwb", ".snirf"]


@dataclass
class BidsConfig(datasets.BuilderConfig):
    """BuilderConfig for BIDS datasets.

    Args:
        filters (`dict`, *optional*):
            Keyword arguments of `mne_bids.find_matching_paths` that select the recordings, e.g.
            `{"subjects": "01", "tasks": ["rest"]}`. By default, all the recordings in BIDS datatype directories.
        features ([`Features`], *optional*):
            Explicit features schema override.
    """

    filters: Optional[dict] = None
    features: Optional[datasets.Features] = None


class Bids(datasets.ArrowBasedBuilder):
    """One row per recording: a [`Biosignal`] or [`Nifti`] column, the BIDS entities, and a `metadata` column with
    the `participants.tsv` row."""

    BUILDER_CONFIG_CLASS = BidsConfig

    def _info(self):
        return datasets.DatasetInfo(features=self.config.features)

    def _split_generators(self, dl_manager):
        if not datasets.config.MNE_BIDS_AVAILABLE:
            raise ImportError("To load BIDS datasets, please install 'mne-bids'.")
        from mne_bids import find_matching_paths, read_participants
        from mne_bids.config import _BIDS_DATATYPES, ALLOWED_DATATYPE_EXTENSIONS, EPHY_ALLOWED_DATATYPES

        # `open` and `os.path` are patched to also work on remote files; mne-bids only gets paths and bytes
        recordings = {ext for datatype in EPHY_ALLOWED_DATATYPES for ext in ALLOWED_DATATYPE_EXTENSIONS[datatype]}
        extensions = [ext for e in (*recordings, ".nii", ".nii.gz") for ext in (e, e.upper())]
        filters = {"datatypes": _BIDS_DATATYPES, "extensions": extensions}
        filters |= self.config.filters or {}
        participants = {}
        splits = {}
        for split, files in self.config.data_files.items():
            fnames_by_root = defaultdict(list)  # BIDS root -> relative paths inside it
            for filepath in files:
                split_path = _split_bids_path(filepath)
                if split_path is not None:
                    root, rel_path = split_path
                    fnames_by_root[root].append(rel_path)

            rows = []
            for root, root_fnames in fnames_by_root.items():
                if root not in participants:
                    tsv = os.path.join(root, "participants.tsv")
                    try:
                        with open(tsv, "rb") as f:
                            participants[root] = read_participants(tsv, content=f.read())
                    except FileNotFoundError:
                        participants[root] = {}

                for bids_path in find_matching_paths(root, **filters, fnames=root_fnames):
                    is_split_continuation = bids_path.split not in (None, "01")
                    is_meg_crosstalk = bids_path.datatype == "meg" and bids_path.acquisition == "crosstalk"
                    if is_split_continuation or is_meg_crosstalk:
                        continue
                    rel_parts = bids_path.fpath.relative_to(bids_path.root).parts
                    media_col = "biosignal" if bids_path.datatype in EPHY_ALLOWED_DATATYPES else "nifti"
                    entities = {k: v for k, v in bids_path.entities.items() if v is not None and k != "split"}
                    rows.append(
                        {
                            media_col: {"path": os.path.join(root, *rel_parts)},
                            **entities,
                            "datatype": bids_path.datatype,
                            "suffix": bids_path.suffix,
                            "extension": bids_path.extension,
                            "metadata": json.dumps(
                                {"participant": participants[root].get(bids_path.subject)}, default=str
                            ),
                        }
                    )
            splits[split] = rows

        if self.info.features is None:
            feature_types = {"biosignal": datasets.Biosignal(), "nifti": datasets.Nifti(), "metadata": datasets.Json()}
            columns = dict.fromkeys(col for rows in splits.values() for row in rows for col in row)
            columns.setdefault("metadata", None)
            self.info.features = datasets.Features(
                {col: feature_types.get(col, datasets.Value("string")) for col in columns}
            )
        return [datasets.SplitGenerator(name=split, gen_kwargs={"rows": rows}) for split, rows in splits.items()]

    def _generate_shards(self, rows: list[dict[str, Any]]) -> Iterator[str]:
        for row in rows:
            yield (row.get("biosignal") or row["nifti"])["path"]

    def _generate_tables(self, rows: list[dict[str, Any]]) -> Iterator[tuple[Key, pa.Table]]:
        schema = self.info.features.arrow_schema
        for i, row in enumerate(rows):
            yield Key(i, 0), pa.Table.from_pylist([row], schema=schema)
        if not rows:
            yield Key(0, 0), schema.empty_table()
