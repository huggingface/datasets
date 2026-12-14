import bz2
import gzip
import io
import lzma
import os
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Optional, Union

import pyarrow as pa
import pyarrow.compute as pc

from .. import config
from ..download.download_config import DownloadConfig
from ..utils.file_utils import SINGLE_FILE_COMPRESSION_EXTENSION_TO_PROTOCOL, is_local_path, xopen
from ..utils.py_utils import string_to_dict


if TYPE_CHECKING:
    import biotite.structure
    from atomworks.io.utils.atom_array_plus import AtomArrayPlus, AtomArrayPlusStack

    from .features import FeatureType


class _AtomicStructureModels(list):
    """Different-atom models retaining their source encoding for pass-through maps."""

    def __init__(self, models, encoded):
        super().__init__(models)
        self._hf_encoded = encoded


@dataclass
class AtomicStructure:
    """Atomic structures decoded with AtomWorks, with source files preserved in Arrow.

    Paths and bytes are stored without reading, parsing, decompressing or changing the file.
    Decoding uses the AtomWorks ``minimal`` preset: no optional chemical cleanup,
    atom completion, water removal or assembly construction. AtomWorks minimal parsing
    selects the first alternate conformer, normalizes identifiers and infers bonds;
    the original file bytes are retained unchanged. Live atom arrays, RDKit molecules and ASE structures
    are serialized as Zstandard-compressed BinaryCIF using AtomWorks.

    Args:
        parse_config (`dict`, *optional*):
            Opt into AtomWorks preparation at decode time. Accepts a `preset` and
            `ParseConfig` fields. Unspecified preparation options use the `minimal`
            preset. For example, `{"remove_waters": True}` removes waters, while
            `{"preset": "default"}` also opts into atom completion and other cleanup.
            Loading options such as `altloc` and `model` apply during decoding too.
        assembly (`str`, *optional*):
            Biological assembly to build at decode time, e.g. `"1"`. Defaults to the
            asymmetric unit. Requires assembly definitions in the source file.
        decode (`bool`, defaults to `True`):
            If `False`, return `{"path": path, "bytes": bytes}` without AtomWorks.

    Inputs may be paths, file bytes, dictionaries with `path` and/or `bytes`, biotite
    atom arrays or stacks, RDKit `Mol`, or ASE `Atoms`. Decoding and live-object
    serialization require Python 3.12+ and AtomWorks 3.1.2+. Supported files are PDB, mmCIF,
    BinaryCIF, MOL/SDF (first record), and Mol2, optionally gzip, bz2, xz, lz4 or zstd compressed.
    MOL/SDF and Mol2 bytes need a filename in `path` to identify the format.
    RDKit inputs retain all conformers; molecules without coordinates keep NaN coordinates.

    Outputs are `AtomArrayPlus`, `AtomArrayPlusStack`, or a list of arrays for models
    with different atoms. Decoded arrays retain their original encoding in the `_hf_encoded` system annotation,
    like Audio, so re-encoding them preserves the source. Use ``materialize(atoms)``
    to explicitly save edits or a prepared result without changing the original array.
    """

    parse_config: Optional[dict] = None
    assembly: Optional[str] = None
    decode: bool = True
    id: Optional[str] = field(default=None, repr=False)
    # Automatically constructed
    dtype: ClassVar[str] = "atomworks.io.utils.atom_array_plus.AtomArrayPlus"
    pa_type: ClassVar[Any] = pa.struct({"bytes": pa.binary(), "path": pa.string()})
    _type: str = field(default="AtomicStructure", init=False, repr=False)

    def __call__(self):
        return self.pa_type

    def encode_example(self, value: Any) -> dict:
        """Encode example into a format for Arrow.

        Args:
            value (`str`, `os.PathLike`, `bytes`, `dict`, `biotite.structure.AtomArray`, `rdkit.Chem.Mol` or `ase.Atoms`):
                Data passed as input to AtomicStructure feature.

        Returns:
            `dict` with "path" and "bytes" fields, preserving source files; live objects are serialized as Zstandard-compressed BinaryCIF.
        """
        if isinstance(value, (str, os.PathLike)):
            return {"path": os.fspath(value), "bytes": None}
        if isinstance(value, (bytes, bytearray)):
            return {"path": None, "bytes": bytes(value)}
        if isinstance(value, dict) and (value.get("bytes") is not None or value.get("path") is not None):
            return {
                "path": os.fspath(value["path"]) if value.get("path") is not None else None,
                "bytes": bytes(value["bytes"]) if value.get("bytes") is not None else None,
            }
        if isinstance(value, _AtomicStructureModels):
            return dict(value._hf_encoded)
        # Objects from these libraries have already imported their defining modules.
        # Use isinstance so user-defined subclasses work too, without eager optional imports.
        if config.BIOTITE_AVAILABLE and "biotite.structure" in sys.modules:
            from biotite.structure import AtomArray, AtomArrayStack

            if isinstance(value, (AtomArray, AtomArrayStack)):
                _require_atomworks()
                from atomworks.io.utils.atom_array_plus import AtomArrayPlus, AtomArrayPlusStack

                if isinstance(value, (AtomArrayPlus, AtomArrayPlusStack)):
                    if "_hf_encoded" in value.get_annotation_categories(n_body=0):
                        retained = value.get_annotation("_hf_encoded", n_body=0).item()
                        if retained["owner"] == id(value):
                            return dict(retained["value"])
                return {"path": None, "bytes": _serialize_structure(value)}
        if "rdkit.Chem" in sys.modules:
            from rdkit.Chem import Mol

            if isinstance(value, Mol):
                _require_atomworks()
                return {"path": None, "bytes": _serialize_structure(_from_rdkit(value))}
        if "ase" in sys.modules:
            from ase import Atoms

            if isinstance(value, Atoms):
                _require_atomworks()
                return {"path": None, "bytes": _serialize_structure(_from_ase(value))}
        raise ValueError(
            "An atomic structure should be a file path, file bytes, a dict with 'path' or 'bytes', a biotite "
            f"AtomArray, an RDKit Mol or an ASE Atoms, but got {type(value)}."
        )

    def materialize(self, atoms) -> dict:
        """Serialize the supplied atoms as Zstandard-compressed BinaryCIF, ignoring retained source bytes.

        Use this in ``Dataset.map`` after editing a decoded array. The input is not
        modified and no preparation is run. Arrays, stacks and nonempty lists of
        models are supported. Unsupported annotations raise instead of being lost.
        Decode the result with ``AtomicStructure()`` to avoid preparing it twice.
        """
        _require_atomworks()
        return {"path": None, "bytes": _serialize_structure(atoms)}

    def decode_example(
        self, value: dict, token_per_repo_id=None
    ) -> Union["AtomArrayPlus", "AtomArrayPlusStack", list["AtomArrayPlus"]]:
        """Decode a structure into AtomWorks arrays, retaining all models by default.

        Args:
            value (`dict`):
                A dictionary with keys:

                - `path`: String with absolute or relative file path.
                - `bytes`: The bytes of the file.

            token_per_repo_id (`dict`, *optional*):
                To access and decode files from private repositories on the Hub, you can pass a dictionary
                repo_id (`str`) -> token (`bool` or `str`).

        Returns:
            An `AtomArrayPlus` for one model, an `AtomArrayPlusStack` for matching
            models, or a list of arrays for models with different atoms.
        """
        if not self.decode:
            raise RuntimeError(
                "Decoding is disabled for this feature. Please use AtomicStructure(decode=True) instead."
            )
        _require_atomworks()
        path, data = value.get("path"), value.get("bytes")
        if data is None:
            if path is None:
                raise ValueError(f"A structure should have one of 'path' or 'bytes' but both are None in {value}.")
            data = _read_file(path, token_per_repo_id)
        atoms = self._read(_decompress(data), path)
        if isinstance(atoms, list):
            return _AtomicStructureModels(atoms, {"path": path, "bytes": data})
        # Preserve source bytes for pass-through maps. The owner check lets copies and
        # slices serialize their own atoms instead of reusing the full source file.
        atoms.set_annotation("_hf_encoded", {"owner": id(atoms), "value": {"path": path, "bytes": data}}, n_body=0)
        return atoms

    def flatten(self) -> Union["FeatureType", dict[str, "FeatureType"]]:
        """If in the decodable state, return the feature itself, otherwise flatten the feature into a dictionary."""
        from .features import Value

        return (
            self
            if self.decode
            else {
                "bytes": Value("binary"),
                "path": Value("string"),
            }
        )

    def cast_storage(self, storage: Union[pa.StringArray, pa.BinaryArray, pa.StructArray]) -> pa.StructArray:
        """Cast an Arrow array to the AtomicStructure arrow storage type.

        The Arrow types that can be converted to the AtomicStructure pyarrow storage type are:

        - `pa.null()` - an empty or all-missing column
        - `pa.string()` or `pa.large_string()` - paths of structure files
        - `pa.binary()` or `pa.large_binary()` - contents of structure files
        - `pa.struct({"bytes": pa.binary(), "path": pa.string()})` - file references, kept as they are.

        Args:
            storage (`Union[pa.StringArray, pa.BinaryArray, pa.StructArray]`):
                PyArrow array to cast.

        Returns:
            `pa.StructArray`: Array in the AtomicStructure arrow storage type, that is
                `pa.struct({"bytes": pa.binary(), "path": pa.string()})`.
        """
        if pa.types.is_null(storage.type):  # e.g. an empty or all-missing column
            return pa.nulls(len(storage), self.pa_type)
        if pa.types.is_string(storage.type) or pa.types.is_large_string(storage.type):
            paths, data = storage.cast(pa.string()), pa.nulls(len(storage), pa.binary())
        elif pa.types.is_binary(storage.type) or pa.types.is_large_binary(storage.type):
            paths, data = pa.nulls(len(storage), pa.string()), storage.cast(pa.binary())
        elif pa.types.is_struct(storage.type) and {"bytes", "path"} & {f.name for f in storage.type}:
            paths = (
                storage.field("path").cast(pa.string())
                if "path" in storage.type.names
                else pa.nulls(len(storage), pa.string())
            )
            data = (
                storage.field("bytes").cast(pa.binary())
                if "bytes" in storage.type.names
                else pa.nulls(len(storage), pa.binary())
            )
        else:
            raise TypeError(f"Can't cast {storage.type} to the AtomicStructure storage type.")
        return pa.StructArray.from_arrays([data, paths], ["bytes", "path"], mask=storage.is_null())

    def embed_storage(
        self, storage: pa.StructArray, token_per_repo_id=None, local_files: bool = True, remote_files: bool = True
    ) -> pa.StructArray:
        """Embed structure files into the Arrow array.

        Rows that already hold their bytes are kept as they are.

        Args:
            storage (`pa.StructArray`):
                PyArrow array to embed.
            token_per_repo_id (`dict`, optional):
                Dictionary repo_id -> token to fetch the files bytes.
            local_files (`bool`, defaults to `True`):
                Whether to embed local files data in the array.
            remote_files (`bool`, defaults to `True`):
                Whether to embed remote files data in the array.

        Returns:
            `pa.StructArray`: Array in the AtomicStructure arrow storage type.
        """
        if storage.field("path").null_count == len(storage):
            return storage
        embedded = []
        embedded_paths = []
        data = pc.struct_field(storage, "bytes").to_pylist()
        paths = pc.struct_field(storage, "path").to_pylist()
        for bytes_, path in zip(data, paths):
            if bytes_ is None and path is not None and (local_files if is_local_path(path) else remote_files):
                bytes_ = _read_file(path, token_per_repo_id)
            embedded.append(bytes_)
            embedded_paths.append(_source_filename(path) if path is not None and bytes_ is not None else path)
        return pa.StructArray.from_arrays(
            [pa.array(embedded, type=pa.binary()), pa.array(embedded_paths, type=pa.string())],
            ["bytes", "path"],
            mask=storage.is_null(),
        )

    def _get_parse_config(self, file_type: str):
        """Extend an AtomWorks preset with file loading and explicit user options."""
        from atomworks.io.config import ParseConfig

        options = dict(self.parse_config or {})
        preset = options.pop("preset", "minimal")
        unsupported = {
            "build_assembly",
            "file_type",
            "cache_dir",
            "load_from_cache",
            "save_to_cache",
            "keep_cif_block",
            "return_atom_array_plus",
        } & options.keys()
        if unsupported:
            raise ValueError(
                f"Unsupported parse_config options: {sorted(unsupported)}. Use assembly= for assembly selection."
            )
        # Match atom_array_from_file's loss-minimizing defaults for the minimal preset.
        defaults = {"extra_fields": "all"}
        if preset == "minimal":
            defaults.update(
                add_bond_types_from_struct_conn=("covale", "disulf", "metalc"),
                struct_conn_distance_policy="keep",
            )
        parse_config = ParseConfig.from_preset(preset, return_atom_array_plus=True, **{**defaults, **options})
        return parse_config.replace(
            file_type=file_type,
            build_assembly=[str(self.assembly)] if self.assembly is not None else None,
            load_standard_annotations=options.get(
                "load_standard_annotations",
                file_type in ("cif", "bcif")
                and not parse_config.add_missing_atoms
                and not parse_config.convert_mse_to_met,
            ),
        )

    def _read(self, data: bytes, path: Optional[str]):
        """Read atoms and apply the requested preparation and assembly selection."""
        from atomworks.io import parse, prepare_atom_array
        from biotite import InvalidFileError
        from biotite.structure import AtomArrayStack

        file_type = _detect_format(data, path)
        parse_config = self._get_parse_config(file_type)
        if file_type in ("mol", "mol2"):
            if self.assembly is not None:
                raise ValueError("Biological assemblies require PDB or CIF inputs.")
            if {"model", "altloc", "altloc_seed", "extra_fields", "load_standard_annotations"} & (
                self.parse_config or {}
            ).keys():
                raise ValueError("Model/conformer loading options are supported only for PDB and CIF inputs.")
            from atomworks.io.utils.atom_array_plus import as_atom_array_plus

            atoms = as_atom_array_plus(_read_small_molecule(data, file_type))
            return prepare_atom_array(atoms, config=parse_config) if self.parse_config is not None else atoms

        source = io.StringIO(data.decode("utf-8")) if file_type in ("cif", "pdb") else io.BytesIO(data)
        try:
            result = parse(source, config=parse_config)
        except InvalidFileError:
            if file_type != "pdb" or parse_config.model is not None:
                raise
            from biotite.structure.io.pdb import PDBFile

            # AtomWorks supports heterogeneous CIF models; PDB requires explicit model selection.
            n_models = PDBFile.read(io.StringIO(data.decode("utf-8"))).get_model_count()
            if n_models < 2:
                raise
            result = [
                parse(io.StringIO(data.decode("utf-8")), config=parse_config.replace(model=i))
                for i in range(1, n_models + 1)
            ]

        def select(entry):
            if self.assembly is None:
                atoms = entry["asym_unit"]
            else:
                try:
                    atoms = entry["assemblies"][str(self.assembly)]
                except KeyError as error:
                    raise ValueError(f"Invalid assembly ID: {self.assembly}") from error
            if isinstance(atoms, AtomArrayStack) and atoms.stack_depth() == 1:
                atoms = atoms[0]
            return atoms

        return [select(entry) for entry in result] if isinstance(result, list) else select(result)


def _serialize_structure(atoms) -> bytes:
    """Copy and validate arrays, then write standard Zstandard-compressed BinaryCIF."""
    import numpy as np
    from atomworks.io import CIFWriteConfig, atom_array_to_file
    from atomworks.io.utils.atom_array_plus import AtomArrayPlus
    from atomworks.io.utils.standard_annotations import STANDARD_ANNOTATIONS
    from biotite.structure import AtomArray, AtomArrayStack

    models = list(atoms) if isinstance(atoms, (list, AtomArrayStack)) else [atoms]
    if not models or any(not isinstance(model, AtomArray) for model in models):
        raise ValueError("materialize expects an atom array, stack, or nonempty list of atom arrays.")
    registered = set(STANDARD_ANNOTATIONS.get_field_names(n_body=1, include_aliases=True))
    models = [model.copy() for model in models]
    for model in models:
        if isinstance(model, AtomArrayPlus):
            model.del_annotation("_hf_encoded", n_body=0)
        unsupported = [
            name
            for name in model.get_annotation_categories()
            if np.ndim(model.get_annotation(name)) != 1 and name not in registered
        ]
        for n_body in (0, 2):
            if isinstance(model, AtomArrayPlus):
                allowed = set(STANDARD_ANNOTATIONS.get_field_names(n_body=n_body, include_aliases=True))
                unsupported.extend(
                    name for name in model.get_annotation_categories(n_body=n_body) if name not in allowed
                )
        if unsupported:
            raise ValueError(
                f"AtomWorks cannot serialize these custom annotations losslessly: {sorted(unsupported)}. "
                "Keep the original file bytes or use registered StandardAnnotations."
            )
        for name in model.get_annotation_categories():
            values = model.get_annotation(name)
            if values.dtype.kind not in "biufUS" and name not in registered:
                raise ValueError(
                    f"Annotation {name!r} has unsupported dtype {values.dtype}. "
                    "Custom scalar annotations must contain booleans, integers, floats or strings."
                )
            if values.dtype.kind in "iu" and values.size and (values.min() < -(2**31) or values.max() >= 2**31):
                raise ValueError(f"Annotation {name!r} exceeds BinaryCIF's signed 32-bit integer range.")
        if model.array_length() == 0:
            raise ValueError(
                "AtomWorks cannot materialize an empty model. Filter empty structures before preparing storage."
            )
    return atom_array_to_file(
        models[0] if len(models) == 1 else models,
        file_type="bcif.zst",
        config=CIFWriteConfig(
            extra_fields="all",
            include_entity_categories=True,
            chem_comp_source="array",
            chain_disambiguation=(
                "transformation_id"
                if all("transformation_id" in model.get_annotation_categories() for model in models)
                else None
            ),
            coord_decimals=None,
            date="1970-01-01",
            time="00:00:00",
            author="datasets",
        ),
    )


def _is_bcif(data: bytes) -> bool:
    """Whether `data` looks like BinaryCIF, which is a MessagePack map."""
    return bool(data[:1]) and (0x80 <= data[0] <= 0x8F or data[0] in (0xDE, 0xDF))


def _require_atomworks():
    if not config.ATOMWORKS_AVAILABLE:
        raise ImportError(
            "To decode or serialize atomic structures, please install 'atomworks>=3.1.2' (Python >=3.12)."
        )
    try:
        from atomworks.io import atom_array_from_file, atom_array_to_file, parse, prepare_atom_array  # noqa: F401
    except ImportError as error:
        raise ImportError(
            "AtomicStructure requires AtomWorks >=3.1.2 with the atom-array IO API. "
            "Install atomworks>=3.1.2 and let it select its compatible Biotite dependency. "
            f"Original import error: {error}"
        ) from error


def _read_small_molecule(data: bytes, file_type: str):
    from atomworks.io.tools.rdkit import sdf_to_rdkit
    from rdkit import Chem

    text = data.decode("utf-8")
    if file_type == "mol2":
        molecule = Chem.MolFromMol2Block(text, removeHs=False)
        if molecule is None:
            raise ValueError("RDKit could not read the Mol2 file.")
    else:
        molecule = sdf_to_rdkit(io.StringIO(text), remove_hydrogens=False)
    return _from_rdkit(molecule)


def _from_rdkit(molecule):
    """Use AtomWorks conversion, retaining all conformers and any existing chain IDs."""
    from atomworks.io.tools.rdkit import atom_array_from_rdkit

    if molecule.GetNumAtoms() == 0:
        raise ValueError(
            "AtomWorks cannot materialize an empty model. Filter empty structures before preparing storage."
        )
    atoms = atom_array_from_rdkit(molecule, remove_hydrogens=False)
    atoms.chain_id[atoms.chain_id == ""] = "A"
    if molecule.GetNumConformers() <= 1:
        return atoms
    # Chemistry and annotations are shared; avoid repeating the full conversion per conformer.
    models = []
    for conformer in molecule.GetConformers():
        model = atoms.copy()
        model.coord = conformer.GetPositions()
        models.append(model)
    return models


def _from_ase(atoms):
    """Convert ASE atoms, filling missing names needed by the CIF writer."""
    import numpy as np
    from atomworks.io.utils.ase_conversions import ase_to_atom_array
    from biotite.structure import BondList

    array = ase_to_atom_array(atoms)
    n = array.array_length()
    names = array.atom_name.tolist()
    used_names = set(names)
    next_id = 1
    for index, name in enumerate(names):
        if name:
            continue
        next_id = max(next_id, index + 1)
        name = f"{array.element[index]}{next_id}"
        while name in used_names:
            next_id += 1
            name = f"{array.element[index]}{next_id}"
        names[index] = name
        used_names.add(name)
        next_id += 1
    array.set_annotation("atom_name", np.asarray(names, dtype=str))
    array.set_annotation("res_name", np.where(array.res_name == "", "UNL", array.res_name))
    array.set_annotation("chain_id", np.where(array.chain_id == "", "A", array.chain_id))
    if array.bonds is None:
        array.bonds = BondList(n)
    return array


def _read_file(path: str, token_per_repo_id: Optional[dict] = None) -> bytes:
    if is_local_path(path):
        with open(path, "rb") as f:
            return f.read()
    download_config = DownloadConfig(token=_resolve_token(path, token_per_repo_id or {}))
    with xopen(path, "rb", download_config=download_config) as f:
        return f.read()


def _resolve_token(path: str, token_per_repo_id: dict) -> Optional[str]:
    """Return the token for the Hub repo that `path` points into, or `None`."""
    source_url = path.split("::")[-1]
    pattern = config.HUB_DATASETS_URL if source_url.startswith(config.HF_ENDPOINT) else config.HUB_DATASETS_HFFS_URL
    fields = string_to_dict(source_url, pattern)
    return token_per_repo_id.get(fields["repo_id"]) if fields is not None else None


def _decompress(data: bytes) -> bytes:
    if data[:2] == b"\x1f\x8b":
        return gzip.decompress(data)
    if data[:3] == b"BZh":
        return bz2.decompress(data)
    if data[:6] == b"\xfd7zXZ\x00":
        return lzma.decompress(data)
    if data[:4] == b"\x04\x22\x4d\x18":
        if not config.LZ4_AVAILABLE:
            raise ImportError("To read lz4-compressed structure files, please install 'lz4'.")
        import lz4.frame

        return lz4.frame.decompress(data)
    if data[:4] == b"\x28\xb5\x2f\xfd":
        if not config.ZSTANDARD_AVAILABLE:
            raise ImportError("To read zstd-compressed structure files, please install 'zstandard'.")
        import zstandard

        with zstandard.ZstdDecompressor().stream_reader(data) as reader:
            return reader.read()
    return data


_FILE_TYPE_BY_EXTENSION = {
    ".cif": "cif",
    ".mmcif": "cif",
    ".bcif": "bcif",
    ".pdb": "pdb",
    ".ent": "pdb",
    ".mol": "mol",
    ".sdf": "mol",
    ".mol2": "mol2",
}


def _source_filename(path: str) -> str:
    name = path.split("::")[0]
    if not is_local_path(name):
        name = name.split("?", 1)[0].split("#", 1)[0]
    return os.path.basename(name)


def _detect_format(data: bytes, path: Optional[str]) -> str:
    """`file_type` of atomworks (`cif`, `bcif`, `pdb`) or `mol` / `mol2`, from the extension, else the content."""
    if path:
        name = _source_filename(path).lower()
        root, ext = os.path.splitext(name)
        if ext.lstrip(".") in SINGLE_FILE_COMPRESSION_EXTENSION_TO_PROTOCOL:
            name = root
        file_type = _FILE_TYPE_BY_EXTENSION.get(os.path.splitext(name)[1])
        if file_type is not None:
            return file_type
    if _is_bcif(data):
        return "bcif"
    for line in data[:4096].splitlines():
        if line.startswith(b"data_"):
            return "cif"
        if line.strip() and not line.startswith(b"#"):
            break
    return "pdb"


def encode_atomic_structure(atoms: "biotite.structure.AtomArray") -> dict:
    """Encode a biotite `AtomArray` or `AtomArrayStack` (or an atomworks `AtomArrayPlus`) as `{"bytes", "path"}`."""
    return AtomicStructure().encode_example(atoms)
