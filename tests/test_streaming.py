import sys
from types import ModuleType

from datasets.download.download_config import DownloadConfig
from datasets.streaming import extend_module_for_streaming


def test_repatching_module_without_download_config_keeps_existing_config(monkeypatch):
    module = ModuleType("test_streaming_repatch_without_download_config")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    download_config = DownloadConfig(token="local-token")

    extend_module_for_streaming(module.__name__, download_config=download_config)
    extend_module_for_streaming(module.__name__)

    assert module._patched_for_streaming is download_config
    assert module._patched_for_streaming.token == "local-token"
