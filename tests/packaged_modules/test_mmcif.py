"""Tests for MmcifFolder - folder-based mmCIF structure loader."""

import bz2
import gzip
import lzma
import os
import shutil
import textwrap
import zipfile
from pathlib import Path

import pytest

from datasets import AtomicStructure, ClassLabel, DownloadManager, Value, load_dataset, load_from_disk
from datasets.data_files import DataFilesDict, get_data_patterns
from datasets.download.streaming_download_manager import StreamingDownloadManager
from datasets.packaged_modules.mmcif.mmcif import MmcifFolder, MmcifFolderConfig

from ..utils import require_atomworks, require_lz4, require_zstandard


@require_atomworks
@pytest.mark.parametrize("file_type", ["pdb", "cif", "bcif"])
@pytest.mark.parametrize(
    "compression",
    [
        None,
        "gz",
        "bz2",
        "xz",
        pytest.param("lz4", marks=require_lz4),
        pytest.param("zst", marks=require_zstandard),
    ],
)
@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("streaming", [False, True])
def test_compressed_structure_folders_keep_labels(tmp_path, file_type, compression, archived, streaming):
    from atomworks.io import atom_array_from_file, atom_array_to_file

    source = Path(__file__).parents[1] / "features" / "data" / "test_protein.cif"
    if file_type == "bcif":
        payload = atom_array_to_file(atom_array_from_file(source), file_type="bcif")
    else:
        payload = source.with_suffix("." + file_type).read_bytes()
    if compression == "gz":
        payload = gzip.compress(payload)
    elif compression == "bz2":
        payload = bz2.compress(payload)
    elif compression == "xz":
        payload = lzma.compress(payload)
    elif compression == "lz4":
        import lz4.frame

        payload = lz4.frame.compress(payload)
    elif compression == "zst":
        import zstandard

        payload = zstandard.compress(payload)
    filename = "one." + file_type + ("." + compression if compression else "")
    data_dir = tmp_path / "structures"
    for label in ("enzyme", "receptor"):
        (data_dir / label).mkdir(parents=True)
        (data_dir / label / filename).write_bytes(payload)
    if archived:
        archive = tmp_path / "structures.zip"
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr("README.md", "Archive notes")
            output.writestr(f"enzyme/one.{file_type}.bak", "Backup")
            for path in data_dir.glob("*/*"):
                output.write(path, path.relative_to(data_dir))
        kwargs = {"data_files": str(archive)}
    else:
        kwargs = {"data_dir": str(data_dir)}
    dataset = load_dataset(
        "pdb" if file_type == "pdb" else "mmcif",
        **kwargs,
        split="train",
        streaming=streaming,
        cache_dir=str(tmp_path / "cache"),
    )
    assert dataset.features["label"] == ClassLabel(names=["enzyme", "receptor"])
    rows = list(dataset)
    assert sorted(row["label"] for row in rows) == [0, 1]
    assert all(row["structure"].array_length() == 9 for row in rows)
    raw = list(dataset.cast_column("structure", AtomicStructure(decode=False)))
    assert all(Path(row["structure"]["path"].split("::")[0]).name == filename for row in raw)


def _normalize_path(path):
    # Compare local paths independently of platform-specific separators and case.
    return os.path.normcase(os.path.normpath(path))


def _metadata_string_feature(feature, metadata_file):
    # CSV string width depends on the pandas version used for inference.
    if Path(metadata_file).suffix == ".csv":
        assert feature in (Value("string"), Value("large_string"))
    else:
        assert feature == Value("string")
    return feature


@pytest.fixture
def cache_dir(tmp_path):
    return str(tmp_path / "mmcif_cache_dir")


@pytest.fixture
def data_files_with_labels_no_metadata(tmp_path, cif_file):
    data_dir = tmp_path / "mmcif_data_dir_with_labels"
    data_dir.mkdir(parents=True, exist_ok=True)

    subdir_class_0 = data_dir / "enzyme"
    subdir_class_0.mkdir(parents=True, exist_ok=True)
    subdir_class_1 = data_dir / "receptor"
    subdir_class_1.mkdir(parents=True, exist_ok=True)

    shutil.copy(cif_file, subdir_class_0 / "structure1.cif")
    shutil.copy(cif_file, subdir_class_1 / "structure2.cif")

    data_files_with_labels_no_metadata = DataFilesDict.from_patterns(
        get_data_patterns(str(data_dir)), data_dir.as_posix()
    )

    return data_files_with_labels_no_metadata


@pytest.fixture(params=["jsonl", "csv"])
def file_with_metadata(tmp_path, cif_file, request):
    filename = tmp_path / "structure.cif"
    shutil.copy(cif_file, filename)
    metadata_filename = tmp_path / f"metadata.{request.param}"
    metadata = (
        '{"file_name": "structure.cif", "resolution": 2.5, "method": "X-ray"}\n'
        if request.param == "jsonl"
        else "file_name,resolution,method\nstructure.cif,2.5,X-ray\n"
    )
    with open(metadata_filename, "w", encoding="utf-8") as f:
        f.write(metadata)
    return str(filename), str(metadata_filename)


@pytest.fixture
def data_files_with_one_split_and_metadata(tmp_path, cif_file):
    data_dir = tmp_path / "mmcif_data_dir_with_metadata_one_split"
    data_dir.mkdir(parents=True, exist_ok=True)

    filename = data_dir / "structure1.cif"
    shutil.copy(cif_file, filename)
    filename2 = data_dir / "structure2.mmcif"
    shutil.copy(cif_file, filename2)

    metadata_filename = data_dir / "metadata.jsonl"
    metadata = textwrap.dedent(
        """\
        {"file_name": "structure1.cif", "resolution": 2.5}
        {"file_name": "structure2.mmcif", "resolution": 1.8}
        """
    )
    with open(metadata_filename, "w", encoding="utf-8") as f:
        f.write(metadata)
    data_files_with_one_split_and_metadata = DataFilesDict.from_patterns(
        get_data_patterns(str(data_dir)), data_dir.as_posix()
    )
    assert len(data_files_with_one_split_and_metadata) == 1
    assert len(data_files_with_one_split_and_metadata["train"]) == 3
    return data_files_with_one_split_and_metadata


@pytest.fixture
def data_files_with_two_splits_and_metadata(tmp_path, cif_file):
    data_dir = tmp_path / "mmcif_data_dir_with_metadata_two_splits"
    data_dir.mkdir(parents=True, exist_ok=True)
    train_dir = data_dir / "train"
    train_dir.mkdir(parents=True, exist_ok=True)
    test_dir = data_dir / "test"
    test_dir.mkdir(parents=True, exist_ok=True)

    shutil.copy(cif_file, train_dir / "train_structure1.cif")
    shutil.copy(cif_file, train_dir / "train_structure2.mmcif")
    shutil.copy(cif_file, test_dir / "test_structure1.cif")

    train_metadata_filename = train_dir / "metadata.jsonl"
    train_metadata = textwrap.dedent(
        """\
        {"file_name": "train_structure1.cif", "resolution": 2.5}
        {"file_name": "train_structure2.mmcif", "resolution": 1.8}
        """
    )
    with open(train_metadata_filename, "w", encoding="utf-8") as f:
        f.write(train_metadata)
    test_metadata_filename = test_dir / "metadata.jsonl"
    test_metadata = textwrap.dedent(
        """\
        {"file_name": "test_structure1.cif", "resolution": 3.0}
        """
    )
    with open(test_metadata_filename, "w", encoding="utf-8") as f:
        f.write(test_metadata)
    data_files_with_two_splits_and_metadata = DataFilesDict.from_patterns(
        get_data_patterns(str(data_dir)), data_dir.as_posix()
    )
    assert len(data_files_with_two_splits_and_metadata) == 2
    assert len(data_files_with_two_splits_and_metadata["train"]) == 3
    assert len(data_files_with_two_splits_and_metadata["test"]) == 2
    return data_files_with_two_splits_and_metadata


def test_config_valid_name():
    config = MmcifFolderConfig(name="valid_name")
    assert config.name == "valid_name"


def test_inferring_labels_from_data_dirs(data_files_with_labels_no_metadata, cache_dir):
    mmciffolder = MmcifFolder(data_files=data_files_with_labels_no_metadata, cache_dir=cache_dir, drop_labels=False)
    gen_kwargs = mmciffolder._split_generators(StreamingDownloadManager())[0].gen_kwargs
    assert mmciffolder.info.features == {
        "structure": AtomicStructure(),
        "label": ClassLabel(names=["enzyme", "receptor"]),
    }
    generator = mmciffolder._generate_examples(**gen_kwargs)
    assert all(example["label"] in {"enzyme", "receptor"} for _, example in generator)


@pytest.mark.parametrize("drop_metadata", [None, True, False])
@pytest.mark.parametrize("drop_labels", [None, True, False])
def test_generate_examples_drop_labels(data_files_with_labels_no_metadata, drop_metadata, drop_labels, cache_dir):
    mmciffolder = MmcifFolder(
        data_files=data_files_with_labels_no_metadata,
        drop_metadata=drop_metadata,
        drop_labels=drop_labels,
        cache_dir=cache_dir,
    )
    gen_kwargs = mmciffolder._split_generators(StreamingDownloadManager())[0].gen_kwargs
    # removing labels explicitly requires drop_labels=True
    assert gen_kwargs["add_labels"] is not bool(drop_labels)
    assert gen_kwargs["add_metadata"] is False
    expected_features = {"structure": AtomicStructure()}
    if not drop_labels:
        expected_features["label"] = ClassLabel(names=["enzyme", "receptor"])
    assert mmciffolder.info.features == expected_features
    generator = mmciffolder._generate_examples(**gen_kwargs)
    if not drop_labels:
        assert all(
            example.keys() == {"structure", "label"} and all(val is not None for val in example.values())
            for _, example in generator
        )
    else:
        assert all(
            example.keys() == {"structure"} and all(val is not None for val in example.values())
            for _, example in generator
        )


@pytest.mark.parametrize("drop_metadata", [None, True, False])
@pytest.mark.parametrize("drop_labels", [None, True, False])
def test_generate_examples_drop_metadata(file_with_metadata, drop_metadata, drop_labels, cache_dir):
    file, metadata_file = file_with_metadata
    mmciffolder = MmcifFolder(
        data_files=[file, metadata_file],
        drop_metadata=drop_metadata,
        drop_labels=drop_labels,
        cache_dir=cache_dir,
    )
    gen_kwargs = mmciffolder._split_generators(StreamingDownloadManager())[0].gen_kwargs
    # since the dataset has metadata, removing the metadata explicitly requires drop_metadata=True
    assert gen_kwargs["add_metadata"] is not bool(drop_metadata)
    # since the dataset has metadata, adding the labels explicitly requires drop_labels=False
    assert gen_kwargs["add_labels"] is False
    generator = mmciffolder._generate_examples(**gen_kwargs)
    expected_features = {"structure": AtomicStructure()}
    if gen_kwargs["add_metadata"]:
        expected_features.update(
            {
                "resolution": Value("float64"),
                "method": _metadata_string_feature(mmciffolder.info.features["method"], metadata_file),
            }
        )
    assert mmciffolder.info.features == expected_features
    result = [example for _, example in generator]
    assert len(result) == 1
    example = result[0]
    example["structure"] = _normalize_path(example["structure"])
    expected_example = {"structure": _normalize_path(file)}
    if gen_kwargs["add_metadata"]:
        expected_example.update({"resolution": 2.5, "method": "X-ray"})
    assert example == expected_example


@require_atomworks
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("n_splits", [1, 2])
def test_data_files_with_metadata_and_splits(
    streaming, cache_dir, n_splits, data_files_with_one_split_and_metadata, data_files_with_two_splits_and_metadata
):
    data_files = data_files_with_one_split_and_metadata if n_splits == 1 else data_files_with_two_splits_and_metadata
    mmciffolder = MmcifFolder(
        data_files=data_files,
        cache_dir=cache_dir,
    )
    download_manager = StreamingDownloadManager() if streaming else DownloadManager()
    generated_splits = mmciffolder._split_generators(download_manager)
    expected_features = {"structure": AtomicStructure(), "resolution": Value("float64")}
    assert mmciffolder.info.features == expected_features
    for (split, files), generated_split in zip(data_files.items(), generated_splits):
        assert split == generated_split.name
        expected_num_of_examples = len(files) - 1
        generated_examples = list(mmciffolder._generate_examples(**generated_split.gen_kwargs))
        assert len(generated_examples) == expected_num_of_examples
        assert (
            len({_normalize_path(example["structure"]) for _, example in generated_examples})
            == expected_num_of_examples
        )
        assert len({example["resolution"] for _, example in generated_examples}) == expected_num_of_examples
        assert all(example["resolution"] is not None for _, example in generated_examples)

    if streaming:
        dataset = mmciffolder.as_streaming_dataset()
    else:
        mmciffolder.download_and_prepare()
        dataset = mmciffolder.as_dataset()
    for split, files in data_files.items():
        assert dataset[split].features == expected_features
        rows = list(dataset[split])
        assert len(rows) == len(files) - 1
        assert all(len(row["structure"]) == 9 for row in rows)
        assert [row["resolution"] for row in rows] == ([3.0] if split == "test" else [2.5, 1.8])


@require_atomworks
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("drop_labels", [False, True])
def test_structure_content_decoded(data_files_with_labels_no_metadata, cache_dir, streaming, drop_labels):
    mmciffolder = MmcifFolder(
        data_files=data_files_with_labels_no_metadata,
        cache_dir=cache_dir,
        drop_labels=drop_labels,
    )
    if streaming:
        dataset = mmciffolder.as_streaming_dataset(split="train")
    else:
        mmciffolder.download_and_prepare()
        dataset = mmciffolder.as_dataset(split="train")
    expected_features = {"structure": AtomicStructure()}
    if not drop_labels:
        expected_features["label"] = ClassLabel(names=["enzyme", "receptor"])
    assert dataset.features == expected_features

    structures = [example["structure"] for example in dataset]
    assert len(structures) == 2
    for atoms in structures:
        assert atoms.coord.shape == (9, 3)
        assert {"N", "CA", "C", "O", "CB"} <= set(atoms.atom_name)  # source atoms are retained
        assert set(atoms.res_name) == {"ALA", "GLY"}
        assert atoms.coord[atoms.atom_name == "CA"][0].tolist() == pytest.approx([1.458, 0.0, 0.0])
        assert "molecule_id" not in atoms.get_annotation_categories()  # no chemical preparation by default


@require_atomworks
def test_structure_survives_save_and_load(file_with_metadata, cache_dir, tmp_path):
    file, metadata_file = file_with_metadata
    mmciffolder = MmcifFolder(data_files=[file, metadata_file], cache_dir=cache_dir)
    mmciffolder.download_and_prepare()
    dataset = mmciffolder.as_dataset(split="train")
    saved_path = tmp_path / "saved"
    dataset.save_to_disk(saved_path)
    os.remove(file)  # the structure is stored in the dataset, not referenced by path
    dataset = load_from_disk(saved_path)
    assert dataset.features == {
        "structure": AtomicStructure(),
        "resolution": Value("float64"),
        "method": _metadata_string_feature(dataset.features["method"], metadata_file),
    }
    [row] = list(dataset)
    assert row["structure"].coord.shape == (9, 3)
    assert row["resolution"] == 2.5
    assert row["method"] == "X-ray"


@pytest.fixture
def file_with_hetatm(tmp_path):
    data_dir = tmp_path / "mmcif_hetatm"
    data_dir.mkdir(parents=True, exist_ok=True)
    structure = data_dir / "structure.cif"
    structure.write_text(
        textwrap.dedent("""\
            data_TEST
            loop_
            _atom_site.group_PDB
            _atom_site.id
            _atom_site.type_symbol
            _atom_site.label_atom_id
            _atom_site.label_alt_id
            _atom_site.label_comp_id
            _atom_site.label_asym_id
            _atom_site.label_seq_id
            _atom_site.pdbx_PDB_ins_code
            _atom_site.Cartn_x
            _atom_site.Cartn_y
            _atom_site.Cartn_z
            _atom_site.occupancy
            _atom_site.B_iso_or_equiv
            _atom_site.auth_asym_id
            _atom_site.auth_seq_id
            _atom_site.pdbx_PDB_model_num
            ATOM   1 N N  . ALA A 1 ? 0.000 0.000 0.000 1.00 20.00 A 1 1
            ATOM   2 C CA . ALA A 1 ? 1.458 0.000 0.000 1.00 20.00 A 1 1
            HETATM 3 ZN ZN  . ZN A 2 ? 5.000 5.000 5.000 1.00 30.00 A 2 1
            #
            """)
    )
    return DataFilesDict.from_patterns(get_data_patterns(str(data_dir)), data_dir.as_posix())


@require_atomworks
def test_structure_keeps_hetatm(file_with_hetatm, cache_dir):
    builder = MmcifFolder(data_files=file_with_hetatm, cache_dir=cache_dir, drop_labels=True)
    builder.download_and_prepare()
    [row] = list(builder.as_dataset()["train"])
    atoms = row["structure"]
    assert "ZN" in set(atoms.res_name)
    assert atoms.hetero[atoms.res_name == "ZN"].all()
    assert not atoms.hetero[atoms.res_name == "ALA"].any()


def test_extensions_supported():
    expected_extensions = [".cif", ".mmcif", ".bcif"]
    assert all(ext in MmcifFolder.EXTENSIONS for ext in expected_extensions)
    # Should NOT contain PDB extensions
    assert ".pdb" not in MmcifFolder.EXTENSIONS
    assert ".ent" not in MmcifFolder.EXTENSIONS


def test_base_feature_is_structure():
    assert MmcifFolder.BASE_FEATURE == AtomicStructure


def test_base_column_name():
    assert MmcifFolder.BASE_COLUMN_NAME == "structure"
