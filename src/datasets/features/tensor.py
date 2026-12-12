# Copyright 2026 The HuggingFace Datasets Authors.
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

"""NumPy tensors backed by the Arrow fixed shape tensor extension type."""

import base64
from dataclasses import dataclass, field

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
from pandas.api.extensions import ExtensionDtype


def _normalize_shape(shape):
    if not isinstance(shape, (tuple, list, np.ndarray)):
        raise ValueError(f"Invalid Tensor shape: {shape!r}")
    if any(dim is None for dim in shape):
        # Arrow defines a variable shape tensor type, but pyarrow has no Python API for it yet
        raise ValueError(f"Invalid Tensor shape: {shape!r}; Tensor doesn't support variable dimensions")
    if any(
        isinstance(dim, (bool, np.bool_)) or not isinstance(dim, (int, np.integer)) or not 0 < dim <= 2**31 - 1
        for dim in shape
    ):
        raise ValueError(f"Invalid Tensor shape: {shape!r}; dimensions must be positive integers")
    return tuple(int(dim) for dim in shape)


def is_tensor_type(arrow_type):
    return isinstance(arrow_type, pa.FixedShapeTensorType)


def tensor_array_to_numpy(array):
    """Read the rows of a tensor array as one `(num_rows, *shape)` NumPy array, from its values buffer.

    Returns `None` when a row or a value is null, since a numeric array can't hold them, or for scalar
    tensors, whose rows would come out of the array as NumPy scalars instead of 0-d arrays:
    the caller then decodes the rows one by one.
    """
    shape = tuple(array.type.shape)
    if not shape:
        return None
    chunks = array.chunks if isinstance(array, pa.ChunkedArray) else [array]
    parts = []
    for chunk in chunks:
        if chunk.null_count:
            return None
        # `flatten` follows the offset of a sliced chunk
        values = chunk.storage.flatten()
        if values.null_count:
            return None
        # one copy, so that the result is writable like the other features' arrays
        parts.append(values.to_numpy(zero_copy_only=False, writable=True).reshape(len(chunk), *shape))
    if not parts:
        return np.empty((0, *shape), dtype=array.type.value_type.to_pandas_dtype())
    return parts[0] if len(parts) == 1 else np.concatenate(parts)


def contains_tensor_type(arrow_type):
    """Whether an Arrow field contains tensors at any nesting depth."""
    if is_tensor_type(arrow_type):
        return True
    if pa.types.is_struct(arrow_type):
        return any(contains_tensor_type(field.type) for field in arrow_type)
    if pa.types.is_list(arrow_type) or pa.types.is_large_list(arrow_type) or pa.types.is_fixed_size_list(arrow_type):
        return contains_tensor_type(arrow_type.value_type)
    return False


def _values_without_offset(values):
    """The same values as an array with offset 0, still over the same memory, or `None` if that needs a copy.

    A sliced column leaves an offset on its values child. Arrow's own tensor conversions, such as
    `FixedShapeTensorArray.to_numpy_ndarray`, ignore that offset (pyarrow 25), so the values are re-based
    on a slice of their buffer instead. Bit-packed booleans cannot be sliced at a bit offset.
    """
    if values.offset == 0:
        return values
    if values.type.bit_width % 8:
        return None
    width = values.type.bit_width // 8
    data = values.buffers()[1].slice(values.offset * width, len(values) * width)
    return pa.Array.from_buffers(values.type, len(values), [None, data])


def _share_nested_list_storage(storage, shape, dtype, arrow_type):
    """Rebuild `list<...<T>>` storage as tensor storage over the same values buffer.

    This is the layout of an `Array2D`..`Array5D` column: `len(shape)` nested lists around one contiguous
    row-major values array. Tensors only wrap the values in a `fixed_size_list`, so the values are never copied.

    Returns `None` when the storage cannot be reused as is (nulls anywhere, a different dtype, lists that
    do not follow `shape`, or sliced booleans), and the caller then takes the validating path that copies.
    """
    if isinstance(storage, pa.ChunkedArray) or len(shape) == 0 or len(storage) == 0:
        return None
    value_type = pa.from_numpy_dtype(np.dtype(dtype))
    current = storage
    for dim in shape:
        if not (pa.types.is_list(current.type) or pa.types.is_large_list(current.type)) or current.null_count:
            return None
        if not pc.all(pc.equal(pc.list_value_length(current), dim)).as_py():
            return None
        current = current.flatten()
    if current.type != value_type or current.null_count:
        return None
    current = _values_without_offset(current)
    if current is None:
        return None
    row_size = int(np.prod(shape, dtype=np.int64))
    if len(current) != len(storage) * row_size:
        return None
    return pa.ExtensionArray.from_storage(arrow_type, pa.FixedSizeListArray.from_arrays(current, row_size))


@dataclass
class Tensor:
    """An array with the same shape in every row, stored as an Arrow fixed shape tensor.

    Args:
        shape (tuple of int):
            Size of each dimension. Every row has this shape.
        dtype (str, defaults to "float32"):
            NumPy boolean, integer, or floating-point dtype. Values are converted
            to this dtype; invalid values and lossy integer conversions raise
            ValueError.

    Examples:
        >>> from datasets import Dataset, Features, Tensor
        >>> features = Features({"x": Tensor(shape=(2, 3), dtype="uint8")})
        >>> dataset = Dataset.from_dict({"x": [[[0, 1, 2], [3, 4, 5]]]}, features=features)
        >>> dataset[0]["x"].shape
        (2, 3)
    """

    shape: tuple[int, ...]
    dtype: str = "float32"
    _type: str = field(default="Tensor", init=False, repr=False)

    def __post_init__(self):
        self.shape = _normalize_shape(self.shape)
        try:
            dtype = np.dtype(self.dtype)
            if dtype.kind not in "biuf" or not dtype.isnative:
                raise ValueError
            pa.from_numpy_dtype(dtype)
        except (TypeError, ValueError, pa.ArrowNotImplementedError) as e:
            raise ValueError(
                f"Invalid Tensor dtype: {self.dtype!r}; expected a boolean, integer or floating dtype"
            ) from e
        self.dtype = dtype.name

    def __call__(self):
        return pa.fixed_shape_tensor(pa.from_numpy_dtype(np.dtype(self.dtype)), self.shape)

    def _validate_shape(self, shape):
        if tuple(shape) != self.shape:
            raise ValueError(f"Tensor shape {tuple(shape)} does not match expected shape {self.shape}")

    def encode_example(self, value):
        from .features import cast_to_python_objects

        if value is None:
            return None
        value = cast_to_python_objects(value, optimize_list_casting=False)
        try:
            python_integers = np.dtype(self.dtype).kind in "iu" and not isinstance(value, np.ndarray)
            array = np.asarray(value, dtype=object if python_integers else None)
            if python_integers:
                # NumPy infers float64 for Python integers mixing small values
                # and values above int64's maximum. Validate before conversion
                # so these inputs cannot silently lose uint64 precision.
                bounds = np.iinfo(self.dtype)
                integers = []
                for item in array.flat:
                    if not isinstance(item, (bool, int, float, np.bool_, np.integer, np.floating)):
                        raise ValueError("expected numeric or boolean values")
                    integer = int(item)
                    if integer != item or not bounds.min <= integer <= bounds.max:
                        raise ValueError(f"value {item!r} cannot be represented as {self.dtype}")
                    integers.append(integer)
                array = np.asarray(integers, dtype=self.dtype).reshape(array.shape)
            if array.dtype.kind not in "biuf":
                raise ValueError("expected numeric or boolean values")
            self._validate_shape(array.shape)
            if self.dtype == "bool" and not np.all((array == 0) | (array == 1)):
                raise ValueError("values must be exactly 0 or 1 to be represented as bool")
            target_type = pa.from_numpy_dtype(np.dtype(self.dtype))
            if np.dtype(self.dtype).kind in "iu":
                # Arrow's safe cast rejects fractional values and integer overflow.
                data = pa.array(array.reshape(-1)).cast(target_type).to_numpy(zero_copy_only=False)
            else:
                with np.errstate(over="raise", invalid="raise"):
                    data = array.astype(self.dtype).reshape(-1)
        except (KeyError, TypeError, ValueError, OverflowError, FloatingPointError, pa.ArrowException) as e:
            raise ValueError(f"Cannot encode Tensor with dtype {self.dtype} and shape {self.shape}: {e}") from e
        # Preserve rank until the writer builds Arrow storage. A flat user
        # value must never be mistaken for an already encoded tensor.
        return data.reshape(array.shape)

    def decode_example(self, value, token_per_repo_id=None):
        if value is None:
            return None
        try:
            data = np.asarray(value, dtype=self.dtype)
            # Tensor storage is flattened; decoded arrays already carry their shape.
            shape = self.shape if data.ndim == 1 else data.shape
            self._validate_shape(shape)
            return tensor_to_backend(data.reshape(shape))
        except (KeyError, TypeError, ValueError, OverflowError) as e:
            raise ValueError(f"Cannot decode Tensor with dtype {self.dtype} and shape {self.shape}: {e}") from e

    def cast_storage(self, storage):
        from .features import _ArrayXDExtensionType, generate_from_arrow_type

        arrow_type = self()
        if isinstance(storage, pa.ExtensionArray) and isinstance(storage.type, _ArrayXDExtensionType):
            storage = storage.storage
        if isinstance(storage, pa.ExtensionArray):
            if storage.type == arrow_type:
                return storage
            source = generate_from_arrow_type(storage.type)
            values = [source.decode_example(value) for value in storage.to_pylist()]
        else:
            shared = _share_nested_list_storage(storage, self.shape, self.dtype, arrow_type)
            if shared is not None:
                return shared
            values = storage.to_pylist()
            if (
                (pa.types.is_list(storage.type) or pa.types.is_fixed_size_list(storage.type))
                and not pa.types.is_nested(storage.type.value_type)
                # an all-empty column infers list<null>, whose values carry no dtype to reshape with
                and not pa.types.is_null(storage.type.value_type)
            ):
                # Reshape storage without converting dtype before validation.
                values = [
                    np.asarray(value, dtype=storage.type.value_type.to_pandas_dtype()).reshape(self.shape)
                    if value is not None
                    else None
                    for value in values
                ]
        values = [encode_tensor_storage(self, value) for value in values]
        return pa.array(values, type=arrow_type)


class TensorPandasDtype(ExtensionDtype):
    """Use the existing pandas array container after restoring tensor shapes."""

    type = np.ndarray
    kind = "O"
    name = "tensor"

    def __from_arrow__(self, array):
        from .features import PandasArrayExtensionArray, generate_from_arrow_type

        data = tensor_array_to_numpy(array) if is_tensor_type(array.type) else None
        if data is not None:
            return PandasArrayExtensionArray(data)
        feature = generate_from_arrow_type(array.type)
        # Restore only Tensor leaves here. The pandas feature decoder uses
        # the original metadata to decode siblings, including Json(decode=False).
        # Null rows, scalar tensors and nested tensors keep one object per row.
        values = [_map_nested_tensor(feature, value, Tensor.decode_example) for value in array.to_pylist()]
        data = np.empty(len(values), dtype=object)
        data[:] = values
        return PandasArrayExtensionArray(data)


# The Parquet reader of pyarrow 24 and 25 fails on null fixed-size lists, so tensor columns with null rows
# are written with plain list storage. This fallback can be removed once the minimum pyarrow version is 26.


def _tensor_parquet_type(arrow_type):
    """Storage fallback for Arrow's Parquet reader bug with null fixed-size lists."""
    if is_tensor_type(arrow_type):
        return pa.list_(arrow_type.storage_type.value_field)
    if pa.types.is_struct(arrow_type):
        return pa.struct([field.with_type(_tensor_parquet_type(field.type)) for field in arrow_type])
    if pa.types.is_list(arrow_type):
        return pa.list_(arrow_type.value_field.with_type(_tensor_parquet_type(arrow_type.value_type)))
    if pa.types.is_large_list(arrow_type):
        return pa.large_list(arrow_type.value_field.with_type(_tensor_parquet_type(arrow_type.value_type)))
    if pa.types.is_fixed_size_list(arrow_type):
        value_type = _tensor_parquet_type(arrow_type.value_type)
        if value_type != arrow_type.value_type:
            return pa.list_(arrow_type.value_field.with_type(value_type))
    return arrow_type


def _requires_tensor_parquet_storage(array, parent_nulls=False):
    if isinstance(array, pa.ChunkedArray):
        return any(_requires_tensor_parquet_storage(chunk, parent_nulls) for chunk in array.chunks)
    has_nulls = parent_nulls or array.null_count > 0
    if is_tensor_type(array.type):
        return has_nulls
    if pa.types.is_struct(array.type):
        return any(_requires_tensor_parquet_storage(array.field(field.name), has_nulls) for field in array.type)
    if pa.types.is_list(array.type) or pa.types.is_large_list(array.type) or pa.types.is_fixed_size_list(array.type):
        return _requires_tensor_parquet_storage(array.values, has_nulls)
    return False


def tensor_to_parquet_schema(schema, table=None):
    # Preserve canonical extensions whenever the complete table proves safe.
    # Streaming writers cannot rule out nulls in future batches, so use storage.
    fields = [
        field.with_type(_tensor_parquet_type(field.type))
        if table is None or _requires_tensor_parquet_storage(table[field.name])
        else field
        for field in schema
    ]
    if all(field.type == original.type for field, original in zip(fields, schema)):
        return schema
    # Keep the canonical schema separately: applying it as ARROW:schema would
    # trigger the fixed-size-list reader bug of Arrow 24 and 25. Plain Arrow can read both
    # the storage table and this serialized schema without importing Datasets.
    metadata = {
        **(schema.metadata or {}),
        b"huggingface:tensor_schema": base64.b64encode(schema.serialize().to_pybytes()),
    }
    return pa.schema(fields, metadata=metadata)


def tensor_from_parquet_schema(schema):
    metadata = schema.metadata or {}
    if b"huggingface:tensor_schema" not in metadata:
        return schema
    canonical_schema = pa.ipc.read_schema(
        pa.BufferReader(base64.b64decode(metadata[b"huggingface:tensor_schema"], validate=True))
    )
    canonical_fields = {field.name: field for field in canonical_schema}
    # Respect projections and schema changes made by other Arrow consumers.
    fields = [
        canonical_fields[field.name]
        if field.name in canonical_fields and field.type == _tensor_parquet_type(canonical_fields[field.name].type)
        else field
        for field in schema
    ]
    return pa.schema(
        fields, metadata={key: value for key, value in metadata.items() if key != b"huggingface:tensor_schema"}
    )


def _compact_parquet_storage(array, parent_nulls=None, nullable=True):
    """Remove values hidden by null lists or struct parents before Parquet writes."""
    if isinstance(array, pa.ChunkedArray):
        return pa.chunked_array([_compact_parquet_storage(chunk) for chunk in array.chunks], type=array.type)
    nulls = array.is_null()
    if parent_nulls is not None:
        nulls = pc.or_(nulls, parent_nulls)
    # Required fields must retain their validity beneath null struct parents.
    mask = nulls if nullable else array.is_null()
    if pa.types.is_struct(array.type):
        return pa.StructArray.from_arrays(
            [_compact_parquet_storage(array.field(i), nulls, field.nullable) for i, field in enumerate(array.type)],
            fields=list(array.type),
            mask=mask,
        )
    if pa.types.is_list(array.type) or pa.types.is_large_list(array.type):
        # Normalize the offset buffer's slice before supplying a separate mask.
        masked = type(array).from_arrays(np.asarray(array.offsets), array.values, type=array.type, mask=nulls)
        # Unlike a fixed-size-list cast, these offsets give null rows zero length.
        offsets = pa.concat_arrays(
            [pa.array([0], type=array.offsets.type), pc.cumulative_sum(pc.fill_null(masked.value_lengths(), 0))]
        )
        return type(array).from_arrays(offsets, _compact_parquet_storage(masked.flatten()), type=array.type, mask=mask)
    return array


def tensor_to_parquet_table(table, schema=None):
    from ..table import array_cast

    if schema is None:
        schema = tensor_to_parquet_schema(table.schema, table)
    has_tensors = any(contains_tensor_type(field.type) for field in (*schema, *table.schema))
    if not has_tensors and schema == table.schema:
        return table
    arrays = [
        array_cast(column, field.type)
        if contains_tensor_type(field.type) or contains_tensor_type(column.type) or field.type != column.type
        else column
        for field, column in zip(schema, table.columns)
    ]
    # Parquet writers may reject non-zero spans hidden by null rows even though
    # the Arrow arrays produced by fixed-size-list casts are valid.
    arrays = [
        _compact_parquet_storage(array)
        if contains_tensor_type(column.type) and not contains_tensor_type(field.type)
        else array
        for field, column, array in zip(schema, table.columns, arrays)
    ]
    return pa.Table.from_arrays(arrays, schema=schema)


def contains_tensor(feature):
    from .features import LargeList, List

    if isinstance(feature, Tensor):
        return True
    if isinstance(feature, dict):
        return any(contains_tensor(subfeature) for subfeature in feature.values())
    if isinstance(feature, (list, tuple)):
        return any(contains_tensor(subfeature) for subfeature in feature)
    if isinstance(feature, (LargeList, List)):
        return contains_tensor(feature.feature)
    return False


def _map_nested_tensor(feature, value, function):
    """Apply a conversion only to Tensor leaves, preserving sibling fields."""
    from .features import LargeList, List

    if value is None:
        return None
    if isinstance(feature, Tensor):
        return function(feature, value)
    if isinstance(feature, dict):
        return {key: _map_nested_tensor(feature.get(key), item, function) for key, item in value.items()}
    if isinstance(feature, (List, LargeList)):
        return [_map_nested_tensor(feature.feature, item, function) for item in value]
    if isinstance(feature, (list, tuple)):
        return [_map_nested_tensor(feature[0], item, function) for item in value]
    return value


def encode_tensor_storage(feature, value):
    """Normalize Tensor leaves before Arrow infers nested list ranks."""

    def encode(feature, value):
        return feature.encode_example(value).reshape(-1)

    return _map_nested_tensor(feature, value, encode)


def tensor_to_backend(value, backend="numpy", **kwargs):
    """Convert a decoded Tensor without applying a formatter's default dtype.

    Pandas and Polars keep NumPy arrays in their object columns. Native backends
    infer the same dtype from NumPy. JAX requires x64 mode for 64-bit values;
    reject unsupported conversions instead of silently truncating them.
    Explicit formatter dtype arguments still override the feature dtype.
    """
    if backend == "numpy":
        return np.asarray(value, **kwargs)
    if backend == "torch":
        import torch

        if value.dtype == np.uint64 and not hasattr(torch, "uint64"):
            raise ValueError("Tensor dtype uint64 requires a PyTorch version with native uint64 support")
        return torch.tensor(value, **kwargs)
    if backend == "tensorflow":
        import tensorflow as tf

        return tf.convert_to_tensor(value, **kwargs)
    if backend == "jax":
        import jax
        import jax.numpy as jnp

        dtype = kwargs.get("dtype", value.dtype)
        if np.dtype(dtype).itemsize == 8 and np.dtype(dtype).kind in "iuf" and not jax.config.jax_enable_x64:
            raise ValueError(f"Tensor dtype {np.dtype(dtype).name} requires jax_enable_x64=True")
        with jax.default_device(kwargs.pop("device", None)):
            return jnp.asarray(value, **{"dtype": value.dtype, **kwargs})
    raise ValueError(f"Unsupported Tensor backend: {backend}")
