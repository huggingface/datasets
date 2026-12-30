import io
import json
import os
import tarfile
import zipfile
from pathlib import Path

import fsspec
import pytest

from datasets.download.download_config import DownloadConfig
from datasets.download.download_manager import DownloadManager
from datasets.download.streaming_download_manager import StreamingDownloadManager
from datasets.utils.file_utils import hash_url_to_filename, xopen
from datasets.utils.py_utils import NestedDataStructure
from datasets.utils.track import tracked_str


URL = "tmp://file1.txt"
CONTENT = '"text": ["foo", "foo"]'
HASH = "ce0516943c3a4f9af269cf40fa658d615fa0f00d2dd9ef3f0ac5a3b35be0b719"


class MockResponse:
    status_code = 200
    headers = {"Content-Length": "100"}
    cookies = {}

    def iter_content(self, **kwargs):
        return [bytes(CONTENT, "utf-8")]


def mock_request(*args, **kwargs):
    return MockResponse()


@pytest.mark.parametrize("urls_type", ["str", "list", "dict", "dict_of_dict"])
def test_download_manager_download(urls_type, tmp_path, tmpfs):
    url = URL
    with tmpfs.open(url, "w") as f:
        f.write(CONTENT)
    urls_types = {"str": url, "list": [url], "dict": {"train": url}, "dict_of_dict": {"train": {"en": url}}}
    urls = urls_types[urls_type]
    dataset_name = "dummy"
    cache_subdir = "downloads"
    cache_dir_root = tmp_path
    download_config = DownloadConfig(
        cache_dir=os.path.join(cache_dir_root, cache_subdir),
        use_etag=False,
    )
    dl_manager = DownloadManager(dataset_name=dataset_name, download_config=download_config)
    downloaded_paths = dl_manager.download(urls)
    assert isinstance(downloaded_paths, type(urls))
    if "urls_type".startswith("list"):
        assert len(downloaded_paths) == len(urls)
    elif "urls_type".startswith("dict"):
        assert downloaded_paths.keys() == urls.keys()
        if "urls_type" == "dict_of_dict":
            key = list(urls.keys())[0]
            assert isinstance(downloaded_paths[key], dict)
            assert downloaded_paths[key].keys() == urls[key].keys()
    for downloaded_path, url in zip(
        NestedDataStructure(downloaded_paths).flatten(), NestedDataStructure(urls).flatten()
    ):
        downloaded_path = Path(downloaded_path)
        parts = downloaded_path.parts
        assert parts[-1] == HASH
        assert parts[-2] == cache_subdir
        assert downloaded_path.exists()
        content = downloaded_path.read_text()
        assert content == CONTENT
        metadata_downloaded_path = downloaded_path.with_suffix(".json")
        assert metadata_downloaded_path.exists()
        metadata_content = json.loads(metadata_downloaded_path.read_text())
        assert metadata_content == {"url": URL, "etag": None}


@pytest.mark.parametrize("paths_type", [str, list, dict])
@pytest.mark.parametrize("extract_on_the_fly", [False, True])
def test_download_manager_extract(paths_type, xz_file, text_file, extract_on_the_fly):
    filename = str(xz_file)
    if issubclass(paths_type, str):
        paths = filename
    elif issubclass(paths_type, list):
        paths = [filename]
    elif issubclass(paths_type, dict):
        paths = {"train": filename}
    dataset_name = "dummy"
    cache_dir = xz_file.parent
    extracted_subdir = "extracted"
    download_config = DownloadConfig(
        cache_dir=cache_dir,
        use_etag=False,
        extract_on_the_fly=extract_on_the_fly,
    )
    dl_manager = DownloadManager(dataset_name=dataset_name, download_config=download_config)
    extracted_paths = dl_manager.extract(paths)
    input_paths = paths
    for extracted_paths in [extracted_paths]:
        if isinstance(paths, str):
            extracted_paths = [extracted_paths]
            input_paths = [paths]
        elif isinstance(paths, dict):
            assert "train" in extracted_paths.keys()
            extracted_paths = extracted_paths.values()
            input_paths = paths.values()
        assert extracted_paths
        for extracted_path, input_path in zip(extracted_paths, input_paths):
            assert extracted_path == dl_manager.extracted_paths[input_path]
            if not extract_on_the_fly:
                extracted_path = Path(extracted_path)
                parts = extracted_path.parts
                assert parts[-1] == hash_url_to_filename(input_path, etag=None)
                assert parts[-2] == extracted_subdir
                assert extracted_path.exists()
                extracted_file_content = extracted_path.read_text()
                expected_file_content = text_file.read_text()
                assert extracted_file_content == expected_file_content
            else:
                assert extracted_path == StreamingDownloadManager(
                    dataset_name=dataset_name, download_config=download_config
                ).extract(xz_file)
                assert xopen(extracted_path).read() == text_file.read_text()


def test_download_manager_delete_extracted_files(xz_file):
    dataset_name = "dummy"
    cache_dir = xz_file.parent
    extracted_subdir = "extracted"
    download_config = DownloadConfig(
        cache_dir=cache_dir,
        use_etag=False,
    )
    dl_manager = DownloadManager(dataset_name=dataset_name, download_config=download_config)
    extracted_path = dl_manager.extract(xz_file)
    assert extracted_path == dl_manager.extracted_paths[xz_file]
    extracted_path = Path(extracted_path)
    parts = extracted_path.parts

    assert parts[-1] == hash_url_to_filename(str(xz_file), etag=None)
    assert parts[-2] == extracted_subdir
    assert extracted_path.exists()
    dl_manager.delete_extracted_files()
    assert not extracted_path.exists()


def _test_jsonl(path, file):
    assert path.endswith(".jsonl")
    for num_items, line in enumerate(file, start=1):
        item = json.loads(line.decode("utf-8"))
        assert item.keys() == {"col_1", "col_2", "col_3"}
    assert num_items == 4


@pytest.mark.parametrize("archive_jsonl", ["tar_jsonl_path", "zip_jsonl_path"])
def test_iter_archive_path(archive_jsonl, request):
    archive_jsonl_path = request.getfixturevalue(archive_jsonl)
    dl_manager = DownloadManager()
    for num_jsonl, (path, file) in enumerate(dl_manager.iter_archive(archive_jsonl_path), start=1):
        _test_jsonl(path, file)
    assert num_jsonl == 2


@pytest.mark.parametrize("manager_cls", [DownloadManager, StreamingDownloadManager])
@pytest.mark.parametrize("failure", ["empty", "header", "iteration"])
def test_iter_archive_read_error_includes_path(manager_cls, failure, tmp_path):
    archive = tmp_path / "broken-shard.tar"
    if failure == "empty":
        archive.write_bytes(b"")
    elif failure == "header":
        archive.write_bytes(b"not a TAR archive")
    else:
        first = tarfile.TarInfo("first.txt")
        first.size = 1
        second = tarfile.TarInfo("truncated.txt")
        second.size = 1024
        archive.write_bytes(first.tobuf() + b"x" + b"\0" * 511 + second.tobuf() + b"short")

    iterator = iter(manager_cls().iter_archive(str(archive)))
    if failure == "iteration":
        path, member = next(iterator)
        assert path == "first.txt"
        assert member.read() == b"x"
        assert next(iterator)[0] == "truncated.txt"
    with pytest.raises(tarfile.ReadError) as exc_info:
        next(iterator)
    assert repr(str(archive)) in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, tarfile.ReadError)
    assert str(exc_info.value.__cause__) in str(exc_info.value)


@pytest.mark.parametrize("manager_cls", [DownloadManager, StreamingDownloadManager])
@pytest.mark.parametrize("nested", [False, True])
def test_iter_archive_read_error_redacts_url(manager_cls, nested, tmp_path):
    remote_path = f"memory://user:password@archives/{tmp_path.name}/broken.tar?token=secret#fragment"
    if nested:
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, "w") as archive:
            archive.writestr("broken.tar", b"not a TAR archive")
        content = payload.getvalue()
        archive_path = f"zip://broken.tar::{remote_path}"
    else:
        content = b"not a TAR archive"
        archive_path = remote_path
    fs, path = fsspec.core.url_to_fs(remote_path)
    fs.pipe(path, content)
    try:
        with pytest.raises(tarfile.ReadError) as exc_info:
            next(iter(manager_cls().iter_archive(archive_path)))
        message = str(exc_info.value)
        assert f"memory://archives/{tmp_path.name}/broken.tar" in message
        assert "user" not in message
        assert "password" not in message
        assert "secret" not in message
        assert "fragment" not in message
        assert isinstance(exc_info.value.__cause__, tarfile.ReadError)
    finally:
        fs.rm(path)


@pytest.mark.parametrize("manager_cls", [DownloadManager, StreamingDownloadManager])
@pytest.mark.parametrize(
    "origin, expected_origin",
    [
        ("hf://datasets/org/repo@main/shard.tar", "hf://datasets/org/repo@main/shard.tar"),
        ("https://user:password@host/shard.tar?token=secret#fragment", "https://host/shard.tar"),
        ("https://user:password@[2001:db8::1]/shard.tar", "https://[2001:db8::1]/shard.tar"),
        ("https://user:pass::private-secret@host/shard.tar", "https://host/shard.tar"),
        ("https://host/shard.tar?token=public-prefix::private-secret", "https://host/shard.tar"),
        ("https://host/shard.tar?token=public-prefix::https://private-secret", "https://host/shard.tar"),
        (r"zip://inner.tar::C:\Users\user@corp\outer.zip", r"zip://inner.tar::C:\Users\user@corp\outer.zip"),
        ("zip://inner.tar::archive@main.zip", "zip://inner.tar::archive@main.zip"),
        (
            "tar://inner@name.tar::memory://user:password@host/outer.tar",
            "tar://inner@name.tar::memory://host/outer.tar",
        ),
    ],
)
def test_iter_archive_read_error_includes_origin(manager_cls, origin, expected_origin, tmp_path):
    archive = tmp_path / "cached-shard.tar"
    archive.write_bytes(b"not a TAR archive")
    archive_path = tracked_str(archive)
    archive_path.set_origin(origin)
    try:
        with pytest.raises(tarfile.ReadError) as exc_info:
            next(iter(manager_cls().iter_archive(archive_path)))
        message = str(exc_info.value)
        assert repr(str(archive)) in message
        assert f"origin={expected_origin}" in message
        assert "password" not in message
        assert "secret" not in message
        assert "fragment" not in message
        assert "private-secret" not in message
        assert isinstance(exc_info.value.__cause__, tarfile.ReadError)
    finally:
        tracked_str.origins.pop(str.__repr__(archive_path))


@pytest.mark.parametrize("manager_cls", [DownloadManager, StreamingDownloadManager])
@pytest.mark.parametrize("corrupt_outer", [False, True])
def test_iter_archive_read_error_includes_chained_tar_path(manager_cls, corrupt_outer, tmp_path):
    remote_path = f"memory://{tmp_path.name}/outer.tar"
    content = b"not a TAR archive"
    if not corrupt_outer:
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w") as archive:
            member = tarfile.TarInfo("inner.tar")
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
        content = payload.getvalue()
    fs, path = fsspec.core.url_to_fs(remote_path)
    fs.pipe(path, content)
    archive_path = f"tar://inner.tar::{remote_path}"
    try:
        with pytest.raises(tarfile.ReadError) as exc_info:
            next(iter(manager_cls().iter_archive(archive_path)))
        assert archive_path in str(exc_info.value)
        assert isinstance(exc_info.value.__cause__, tarfile.ReadError)
    finally:
        fs.rm(path)


@pytest.mark.parametrize("archive_nested_jsonl", ["tar_nested_jsonl_path", "zip_nested_jsonl_path"])
def test_iter_archive_file(archive_nested_jsonl, request):
    archive_nested_jsonl_path = request.getfixturevalue(archive_nested_jsonl)
    dl_manager = DownloadManager()
    for num_tar, (path, file) in enumerate(dl_manager.iter_archive(archive_nested_jsonl_path), start=1):
        for num_jsonl, (subpath, subfile) in enumerate(dl_manager.iter_archive(file), start=1):
            _test_jsonl(subpath, subfile)
    assert num_tar == 1
    assert num_jsonl == 2


def test_iter_files(data_dir_with_hidden_files):
    dl_manager = DownloadManager()
    for num_file, file in enumerate(dl_manager.iter_files(data_dir_with_hidden_files), start=1):
        assert os.path.basename(file) == ("test.txt" if num_file == 1 else "train.txt")
    assert num_file == 2
