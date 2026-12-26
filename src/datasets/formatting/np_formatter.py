# Copyright 2020 The HuggingFace Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import sys
from collections.abc import Mapping

import numpy as np
import pyarrow as pa

from .. import config
from .formatting import TensorFormatter


_DEFAULT_INT_DTYPE = np.asarray(0).dtype
_DEFAULT_INT_MIN = int(np.iinfo(_DEFAULT_INT_DTYPE).min)
_DEFAULT_INT_MAX = int(np.iinfo(_DEFAULT_INT_DTYPE).max)
_INT64_DTYPE = np.dtype(np.int64)
_FLOAT32_DTYPE = np.dtype(np.float32)
_PASSTHROUGH_SCALAR_TYPES = frozenset((str, bytes, type(None)))


def _sequence_types(seq) -> set[type] | None:
    try:
        return set(map(type, seq))
    except TypeError:
        return None


class NumpyFormatter(TensorFormatter[Mapping, np.ndarray, Mapping]):
    def __init__(self, features=None, token_per_repo_id=None, **np_array_kwargs):
        super().__init__(features=features, token_per_repo_id=token_per_repo_id)
        self.np_array_kwargs = np_array_kwargs

    def _can_use_uniform_list_fast_path(self) -> bool:
        if not self.np_array_kwargs:
            return True
        if "like" in self.np_array_kwargs:
            return False
        if self.np_array_kwargs.get("order") not in (None, "C", "K", "A"):
            return False
        dtype = self.np_array_kwargs.get("dtype")
        if dtype is not None:
            try:
                resolved_dtype = np.dtype(dtype)
            except (TypeError, ValueError):
                return False
            if (
                resolved_dtype.itemsize == 0
                or resolved_dtype.fields is not None
                or resolved_dtype.subdtype is not None
                or resolved_dtype.kind == "V"
            ):
                return False
        return True

    @classmethod
    def _get_uniform_primitive_spec(cls, data_struct, elem_types=None):
        if not data_struct:
            return None
        if elem_types is None:
            elem_types = _sequence_types(data_struct)
        if elem_types is None or len(elem_types) != 1:
            return None
        first_type = next(iter(elem_types))
        if first_type is int:
            if min(data_struct) >= _DEFAULT_INT_MIN and max(data_struct) <= _DEFAULT_INT_MAX:
                return ((len(data_struct),), int)
            return None
        if first_type is float or first_type is bool:
            return ((len(data_struct),), first_type)
        if first_type is list or first_type is tuple:
            first_spec = cls._get_uniform_primitive_spec(data_struct[0])
            if first_spec is None:
                return None
            for item in data_struct[1:]:
                if cls._get_uniform_primitive_spec(item) != first_spec:
                    return None
            return ((len(data_struct),) + first_spec[0], first_spec[1])
        return None

    def _consolidate(self, column):
        if isinstance(column, list):
            if column:
                first = column[0]
                if isinstance(first, (np.ndarray, np.number, np.bool_)):
                    first_shape = first.shape
                    first_dtype = first.dtype
                    if all(
                        isinstance(x, (np.ndarray, np.number, np.bool_))
                        and x.shape == first_shape
                        and x.dtype == first_dtype
                        for x in column
                    ):
                        return np.stack(column)
            # don't use np.array(column, dtype=object)
            # since it fails in certain cases
            # see https://stackoverflow.com/q/51005699
            out = np.empty(len(column), dtype=object)
            out[:] = column
            return out
        return column

    def _tensorize_sequence(self, seq):
        return self._consolidate(
            [
                self.recursive_tensorize(substruct)
                if isinstance(substruct, dict)
                else self._recursive_tensorize(substruct)
                for substruct in seq
            ]
        )

    def _tensorize(self, value):
        if type(value) is np.ndarray:
            kind = value.dtype.kind
            if kind in ("S", "U"):
                return value
            if not self.np_array_kwargs:
                if kind in ("i", "u", "m"):
                    return value if value.dtype == _INT64_DTYPE else np.asarray(value, dtype=np.int64)
                if kind == "f":
                    return value if value.dtype == _FLOAT32_DTYPE else np.asarray(value, dtype=np.float32)
                return value
            if "dtype" in self.np_array_kwargs:
                return np.asarray(value, **self.np_array_kwargs)
            if kind in ("i", "u", "m"):
                return np.asarray(value, dtype=np.int64, **self.np_array_kwargs)
            if kind == "f":
                return np.asarray(value, dtype=np.float32, **self.np_array_kwargs)
            return np.asarray(value, **self.np_array_kwargs)

        if isinstance(value, (str, bytes, type(None), np.number, np.character)):
            return value

        default_dtype = {}
        if isinstance(value, np.ndarray):
            kind = value.dtype.kind
            if kind in ("S", "U"):
                return value
            if kind in ("i", "u", "m"):
                default_dtype = {"dtype": np.int64}
            elif kind == "f":
                default_dtype = {"dtype": np.float32}

        if config.PIL_AVAILABLE and "PIL" in sys.modules:
            import PIL.Image

            if isinstance(value, PIL.Image.Image):
                return np.asarray(value, **self.np_array_kwargs)
        if config.TORCHVISION_AVAILABLE and "torchvision" in sys.modules:
            try:
                from torchvision.io import VideoReader

                if isinstance(value, VideoReader):
                    return value  # TODO(QL): set output to np arrays ?
            except ImportError:
                pass
        if config.TORCHCODEC_AVAILABLE and "torchcodec" in sys.modules:
            from torchcodec.decoders import AudioDecoder, VideoDecoder

            if isinstance(value, (VideoDecoder, AudioDecoder)):
                return value  # TODO(QL): set output to np arrays ?

        if default_dtype or self.np_array_kwargs:
            return np.asarray(value, **{**default_dtype, **self.np_array_kwargs})
        return np.asarray(value)

    def _recursive_tensorize(self, data_struct):
        data_type = type(data_struct)
        if data_type is np.ndarray:
            if data_struct.dtype.kind == "O":
                if data_struct.ndim == 1 and len(data_struct):
                    elem_types = _sequence_types(data_struct)
                    if elem_types is not None and elem_types <= _PASSTHROUGH_SCALAR_TYPES:
                        return data_struct.copy()
                return self._tensorize_sequence(data_struct)
            return self._tensorize(data_struct)
        if data_type in _PASSTHROUGH_SCALAR_TYPES:
            return data_struct
        if data_type is list or data_type is tuple:
            if data_struct:
                elem_types = _sequence_types(data_struct)
                if elem_types is not None:
                    if len(elem_types) == 1:
                        first_type = next(iter(elem_types))
                        if (
                            first_type in (int, float, bool, list, tuple)
                            and self._can_use_uniform_list_fast_path()
                            and self._get_uniform_primitive_spec(data_struct, elem_types=elem_types) is not None
                        ):
                            return self._tensorize(data_struct)
                        if issubclass(first_type, np.number) and first_type is not np.timedelta64:
                            return np.asarray(data_struct, dtype=first_type)
                    if elem_types <= _PASSTHROUGH_SCALAR_TYPES:
                        out = np.empty(len(data_struct), dtype=object)
                        out[:] = data_struct
                        return out
            return self._tensorize_sequence(data_struct)

        # support for torch, tf, jax etc.
        if config.TORCH_AVAILABLE and "torch" in sys.modules:
            import torch

            if isinstance(data_struct, torch.Tensor):
                return self._tensorize(data_struct.detach().cpu().numpy()[()])
        if hasattr(data_struct, "__array__") and not isinstance(data_struct, (np.ndarray, np.character, np.number)):
            data_struct = data_struct.__array__()
        # support for nested types like struct of list of struct
        if isinstance(data_struct, np.ndarray):
            if data_struct.dtype == object:
                return self._tensorize_sequence(data_struct)
            return self._tensorize(data_struct)
        if isinstance(data_struct, (list, tuple)):
            return self._tensorize_sequence(data_struct)
        return self._tensorize(data_struct)

    def recursive_tensorize(self, data_struct: dict):
        if isinstance(data_struct, dict):
            return {k: self.recursive_tensorize(v) for k, v in data_struct.items()}
        return self._recursive_tensorize(data_struct)

    def format_row(self, pa_table: pa.Table) -> Mapping:
        row = self.numpy_arrow_extractor().extract_row(pa_table)
        row = self.python_features_decoder.decode_row(row)
        return self.recursive_tensorize(row)

    def format_column(self, pa_table: pa.Table) -> np.ndarray:
        column = self.numpy_arrow_extractor().extract_column(pa_table)
        column = self.python_features_decoder.decode_column(column, pa_table.column_names[0])
        column = self.recursive_tensorize(column)
        column = self._consolidate(column)
        return column

    def format_batch(self, pa_table: pa.Table) -> Mapping:
        batch = self.numpy_arrow_extractor().extract_batch(pa_table)
        batch = self.python_features_decoder.decode_batch(batch)
        batch = self.recursive_tensorize(batch)
        for column_name in batch:
            batch[column_name] = self._consolidate(batch[column_name])
        return batch
