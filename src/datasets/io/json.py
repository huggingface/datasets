import json
import multiprocessing
import os
from functools import partial
from typing import BinaryIO, List, Optional, Union

import fsspec
import pyarrow as pa

from .. import Dataset, Features, NamedSplit, config
from ..formatting import query_table
from ..packaged_modules.json.json import Json
from ..utils import tqdm as hf_tqdm
from ..utils.json import get_json_field_paths_from_feature, json_decode_field
from ..utils.typing import NestedDataStructureLike, PathLike
from .abc import AbstractDatasetReader


class JsonDatasetReader(AbstractDatasetReader):
    def __init__(
        self,
        path_or_paths: NestedDataStructureLike[PathLike],
        split: Optional[NamedSplit] = None,
        features: Optional[Features] = None,
        cache_dir: str = None,
        keep_in_memory: bool = False,
        streaming: bool = False,
        field: Optional[str] = None,
        num_proc: Optional[int] = None,
        **kwargs,
    ):
        super().__init__(
            path_or_paths,
            split=split,
            features=features,
            cache_dir=cache_dir,
            keep_in_memory=keep_in_memory,
            streaming=streaming,
            num_proc=num_proc,
            **kwargs,
        )
        self.field = field
        path_or_paths = path_or_paths if isinstance(path_or_paths, dict) else {self.split: path_or_paths}
        self.builder = Json(
            cache_dir=cache_dir,
            data_files=path_or_paths,
            features=features,
            field=field,
            **kwargs,
        )

    def read(self):
        # Build iterable dataset
        if self.streaming:
            dataset = self.builder.as_streaming_dataset(split=self.split)
        # Build regular (map-style) dataset
        else:
            download_config = None
            download_mode = None
            verification_mode = None
            base_path = None

            self.builder.download_and_prepare(
                download_config=download_config,
                download_mode=download_mode,
                verification_mode=verification_mode,
                base_path=base_path,
                num_proc=self.num_proc,
            )
            dataset = self.builder.as_dataset(split=self.split, in_memory=self.keep_in_memory)
        return dataset


class JsonDatasetWriter:
    def __init__(
        self,
        dataset: Dataset,
        path_or_buf: Union[PathLike, BinaryIO],
        batch_size: Optional[int] = None,
        num_proc: Optional[int] = None,
        storage_options: Optional[dict] = None,
        **to_json_kwargs,
    ):
        if num_proc is not None and num_proc <= 0:
            raise ValueError(f"num_proc {num_proc} must be an integer > 0.")

        self.dataset = dataset
        self.path_or_buf = path_or_buf
        self.batch_size = batch_size if batch_size else config.DEFAULT_MAX_BATCH_SIZE
        self.num_proc = num_proc
        self.encoding = "utf-8"
        self.storage_options = storage_options or {}
        self.to_json_kwargs = to_json_kwargs

    def write(self) -> int:
        _ = self.to_json_kwargs.pop("path_or_buf", None)
        orient = self.to_json_kwargs.pop("orient", "records")
        lines = self.to_json_kwargs.pop("lines", True if orient == "records" else False)
        if "index" not in self.to_json_kwargs and orient in ["split", "table"]:
            self.to_json_kwargs["index"] = False

        # Determine the default compression value based on self.path_or_buf type
        default_compression = "infer" if isinstance(self.path_or_buf, (str, bytes, os.PathLike)) else None
        compression = self.to_json_kwargs.pop("compression", default_compression)

        if compression not in [None, "infer", "gzip", "bz2", "xz"]:
            raise NotImplementedError(f"`datasets` currently does not support {compression} compression")

        if isinstance(self.path_or_buf, (str, bytes, os.PathLike)):
            with fsspec.open(
                self.path_or_buf, "wb", compression=compression, **(self.storage_options or {})
            ) as buffer:
                written = self._write(file_obj=buffer, orient=orient, lines=lines, **self.to_json_kwargs)
        else:
            if compression:
                raise NotImplementedError(
                    f"The compression parameter is not supported when writing to a buffer, but compression={compression}"
                    " was passed. Please provide a local path instead."
                )
            written = self._write(file_obj=self.path_or_buf, orient=orient, lines=lines, **self.to_json_kwargs)
        return written

    def _batch_json(self, args):
        offset, orient, lines, to_json_kwargs = args

        batch = query_table(
            table=self.dataset.data,
            key=slice(offset, offset + self.batch_size),
            indices=self.dataset._indices,
        )
        if self.dataset._indices is not None:
            # Gathering creates one-row chunks, which are expensive to convert to pandas.
            # Combine only the selected batch, not the potentially much larger source table.
            try:
                batch = batch.combine_chunks()
            except (pa.ArrowInvalid, pa.ArrowNotImplementedError, pa.ArrowCapacityError, pa.ArrowMemoryError):
                # Nested string/binary payloads can overflow 32-bit offsets (ArrowInvalid).
                # Older Arrow builds also lacked extension concatenation support, and
                # concatenation can hit capacity/memory limits. Leave the batch chunked
                # so to_pandas can still convert it without this optional concatenation.
                pass
        batch = batch.to_pandas(integer_object_nulls=True)
        for json_field_path in get_json_field_paths_from_feature(self.dataset.features):
            col, *json_field_subpath = json_field_path
            batch[col] = batch[col].apply(partial(json_decode_field, json_field_path=json_field_subpath))
        json_str = batch.to_json(path_or_buf=None, orient=orient, lines=lines, **to_json_kwargs)
        if not json_str.endswith("\n"):
            json_str += "\n"
        return json_str.encode(self.encoding)

    def _write(
        self,
        file_obj: BinaryIO,
        orient,
        lines,
        **to_json_kwargs,
    ) -> int:
        """Writes the pyarrow table as JSON or JSON Lines to a binary file handle.

        Caller is responsible for opening and closing the handle.
        """
        if len(self.dataset) == 0:
            if not lines:
                return file_obj.write(self._batch_json((0, orient, lines, to_json_kwargs)))
            return 0

        # Collect batch results first
        if self.num_proc is None or self.num_proc == 1:
            batch_results: List[bytes] = []
            for offset in hf_tqdm(
                range(0, len(self.dataset), self.batch_size),
                unit="ba",
                desc="Creating json from Arrow format",
            ):
                batch_results.append(self._batch_json((offset, orient, lines, to_json_kwargs)))
        else:
            num_rows, batch_size = len(self.dataset), self.batch_size
            offsets = list(range(0, num_rows, batch_size))
            with multiprocessing.Pool(self.num_proc) as pool:
                batch_results = list(
                    hf_tqdm(
                        pool.imap(
                            self._batch_json,
                            [(offset, orient, lines, to_json_kwargs) for offset in offsets],
                        ),
                        total=len(offsets),
                        unit="ba",
                        desc="Creating json from Arrow format",
                    )
                )

        # Write the results
        if lines:
            # JSON Lines format: each batch is already valid JSON Lines
            written = 0
            for batch_json in batch_results:
                written += file_obj.write(batch_json)
            return written
        else:
            # JSON array format: merge all batch outputs into one valid JSON
            merged = self._merge_json_batches(batch_results, orient)
            return file_obj.write(merged)

    def _merge_json_batches(self, batch_results: List[bytes], orient) -> bytes:
        """
        Merge multiple pandas.to_json(lines=False) batch outputs into a single valid JSON.

        Each batch output is a complete JSON structure produced by pandas.to_json().
        For array-formatted orients (records, values), the content between [ and ]
        is extracted and joined with commas, preserving pandas's original formatting.
        For object-formatted orients (split, table, index, columns), batches are
        parsed as JSON and the internal arrays are merged before re-serialization.
        """
        if len(batch_results) == 1:
            return batch_results[0]

        if orient in ("records", "values"):
            # Array-format orients: extract content between outer [ and ]
            contents = []
            for batch in batch_results:
                stripped = batch.rstrip(b"\n\r")
                start = stripped.find(b"[")
                end = stripped.rfind(b"]")
                if start >= 0 and end > start:
                    content = stripped[start + 1 : end].strip()
                else:
                    content = stripped.strip()
                contents.append(content)
            return b"[" + b",".join(contents) + b"]\n"
        else:
            # Object-format orients (split, table, index, columns)
            # Parse each batch, merge internal arrays, re-serialize
            parsed_batches = []
            for batch_bytes in batch_results:
                batch_str = batch_bytes.rstrip(b"\n\r").decode(self.encoding)
                parsed_batches.append(json.loads(batch_str))

            if orient == "split":
                merged = parsed_batches[0]
                for p in parsed_batches[1:]:
                    merged["index"].extend(p["index"])
                    merged["data"].extend(p["data"])
            elif orient == "table":
                merged = parsed_batches[0]
                for p in parsed_batches[1:]:
                    merged["data"].extend(p["data"])
            else:
                # "index" or "columns" - dict of dicts, just merge
                merged = {}
                for p in parsed_batches:
                    merged.update(p)

            return json.dumps(merged).encode(self.encoding) + b"\n"

