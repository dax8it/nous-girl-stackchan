"""Offline import boundaries; never replace the TTS queue or providers under test."""
import argparse
import importlib.util
from pathlib import Path
import socket
import sys
import types
from unittest.mock import MagicMock


def module(name, **exports):
    """Register inert integration boundaries without importing server startup code."""
    if name in sys.modules:
        result = sys.modules[name]
    else:
        result = types.ModuleType(name)
        result.__path__ = []
        sys.modules[name] = result
        if "." in name:
            parent, _, child = name.rpartition(".")
            setattr(module(parent), child, result)
    result.__dict__.update(exports)
    return result


def load(name, path):
    if not path.is_file():
        raise FileNotFoundError(f"Required offline source is absent: {path}")
    parent, _, child = name.rpartition(".")
    module(parent)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    setattr(sys.modules[parent], child, result)
    spec.loader.exec_module(result)
    return result


def prepare():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--upstream-root", type=Path, required=True,
                        help="Offline xiaozhi-server checkout containing core/providers/tts/base.py")
    args, remaining = parser.parse_known_args()
    sys.argv[1:] = remaining
    sys.dont_write_bytecode = True
    repo = Path(__file__).resolve().parents[4]
    addons = repo / "server/addons"
    multilingual = addons / "multilingual/files"
    patched = addons / "patched-server/files"
    upstream = args.upstream_root.resolve()

    # Fail closed even if a fixture accidentally misses an HTTP call.
    def no_network(*args, **kwargs):
        raise AssertionError("Network access is forbidden in offline regressions")
    socket.socket.connect = no_network
    socket.socket.connect_ex = no_network
    socket.create_connection = no_network

    logger = MagicMock(name="offline_logger")
    logger.bind.return_value = logger
    module("config.logger", setup_logging=lambda *a, **k: logger,
           build_module_string=MagicMock(), create_connection_logger=lambda *a, **k: logger)
    # No config loading, plugins, reports, codecs, telemetry or file logging.
    boundaries = {
        "core.utils.p3": (),
        "core.utils.opus_encoder_utils": ("OpusEncoder",),
        "core.utils.output_counter": ("add_device_output",),
        "core.handle.reportHandle": ("enqueue_tts_report", "report", "enqueue_tool_report"),
        "core.handle.sendAudioHandle": ("sendAudioMessage",),
        "core.utils.util": ("audio_bytes_to_data_stream", "audio_to_data_stream", "check_model_key",
                            "extract_json_from_string", "check_vad_update", "check_asr_update",
                            "filter_sensitive_info", "get_system_error_response"),
        "core.utils.chat_log": ("set_state", "record"),
        "core.api.device_registry": (),
        "core.utils.modules_initialize": ("initialize_modules", "initialize_tts", "initialize_asr"),
        "core.providers.tts.default": ("DefaultTTS",),
        "core.providers.asr.dto.dto": ("InterfaceType",),
        "core.handle.textHandle": ("handleTextMessage",),
        "core.providers.tools.unified_tool_handler": ("UnifiedToolHandler",),
        "plugins_func.loadplugins": ("auto_import_modules",),
        "plugins_func.register": ("Action", "ActionResponse", "all_function_registry", "module_func_map"),
        "config.config_loader": ("get_private_config_from_api",),
        "config.manage_api_client": ("generate_and_save_chat_title",),
        "core.utils.prompt_manager": ("PromptManager",),
        "core.utils.voiceprint_provider": ("VoiceprintProvider",),
    }
    for name, exports in boundaries.items():
        module(name, **{export: MagicMock(name=export) for export in exports})
    module("core.utils.util", check_model_key=lambda *a: None)
    module("core.auth", AuthenticationError=type("AuthenticationError", (Exception,), {}))
    module("config.manage_api_client", DeviceNotFoundException=type("DeviceNotFoundException", (Exception,), {}),
           DeviceBindException=type("DeviceBindException", (Exception,), {}))
    # Connection's chat handoff does not use these runtime integrations.
    for name in ("websockets", "opuslib_next", "numpy"):
        module(name)
    module("websockets", ServerConnection=type("OfflineWebSocket", (), {}))
    # The filler reader is replaced by a labelled fixture; its SDK parent is not exercised.
    module("core.providers.llm.openai.openai", LLMProvider=type("OfflineSDKParent", (), {
        "normalize_dialogue": staticmethod(lambda dialogue: dialogue),
    }))
    for name, relative in (
        ("core.utils.textUtils", "core/utils/textUtils.py"),
        ("core.utils.tts", "core/utils/tts.py"),
        ("core.utils.dialogue", "core/utils/dialogue.py"),
        ("core.providers.tts.dto.dto", "core/providers/tts/dto/dto.py"),
        ("core.providers.tts.base", "core/providers/tts/base.py"),
    ):
        load(name, upstream / relative)
    load("core.providers.tts.openai", patched / "core/providers/tts/openai.py")
    phonon = load("core.providers.tts.phonon_ml", multilingual / "core/providers/tts/phonon_ml.py")
    # Resolve only repository sources, never the upstream/live versions of add-on files.
    filler_relative = Path("core/providers/llm/openai_filler/openai_filler.py")
    filler_path = multilingual / filler_relative
    if not filler_path.is_file():
        filler_path = patched / filler_relative
    return phonon, patched / "core/connection.py", filler_path
