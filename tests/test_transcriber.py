from types import SimpleNamespace

import pytest

from autosub import transcriber as tr
from autosub.transcriber import Transcriber, is_cuda_error


def W(start, end, word):
    return SimpleNamespace(start=start, end=end, word=word)


def segments():
    return [
        SimpleNamespace(start=0.0, end=2.0, text="Hello there.", words=[W(0.0, 0.5, " Hello"), W(0.6, 1.0, " there.")]),
        SimpleNamespace(start=3.0, end=5.0, text="Bye now.", words=[W(3.0, 3.5, " Bye"), W(3.6, 4.0, " now.")]),
        SimpleNamespace(start=6.0, end=7.0, text=" No words", words=None),
    ]


class FakeModel:
    def __init__(self, device, fail_on_iter=False):
        self.device = device
        self.fail_on_iter = fail_on_iter
        self.kwargs = None

    def transcribe(self, path, **kwargs):
        self.kwargs = kwargs

        def gen():
            for i, seg in enumerate(segments()):
                if self.fail_on_iter and i == 1:
                    raise RuntimeError("CUDA failed with error out of memory")
                yield seg

        return gen(), SimpleNamespace(language="en", duration=10.0)


class Factory:
    def __init__(self, fail_devices=(), fail_on_iter_devices=()):
        self.calls = []
        self.fail_devices = set(fail_devices)
        self.fail_on_iter_devices = set(fail_on_iter_devices)
        self.models = []

    def __call__(self, name, device, compute_type):
        self.calls.append((name, device, compute_type))
        if device in self.fail_devices:
            raise RuntimeError("Library cublas64_12.dll is not found or cannot be loaded")
        model = FakeModel(device, device in self.fail_on_iter_devices)
        self.models.append(model)
        return model


def test_transcribe_uses_words_and_options(make_cfg):
    cfg = make_cfg(whisper={"language": "en", "beam_size": 3})
    factory = Factory()
    t = Transcriber(cfg.whisper, cfg.segment, model_factory=factory)
    progress = []
    result = t.transcribe("video.mp4", progress=progress.append)
    assert factory.calls == [("large-v3", "cuda", "float16")]
    assert result.language == "en" and result.device == "cuda"
    assert [c.text for c in result.cues] == ["Hello there.", "Bye now.", "No words"]
    assert result.cues[0].start == 0.0 and result.cues[0].end == 1.0
    kwargs = factory.models[0].kwargs
    assert kwargs["word_timestamps"] is True
    assert kwargs["vad_filter"] is True
    assert kwargs["vad_parameters"]["threshold"] == 0.15
    assert kwargs["vad_parameters"]["min_speech_duration_ms"] == 100
    assert kwargs["vad_parameters"]["min_silence_duration_ms"] == 300
    assert kwargs["language"] == "en" and kwargs["beam_size"] == 3
    assert progress == [0.2, 0.5, 0.7]


def test_lazy_load(make_cfg):
    cfg = make_cfg()
    factory = Factory()
    t = Transcriber(cfg.whisper, cfg.segment, model_factory=factory)
    assert factory.calls == []
    t.load()
    t.load()
    assert len(factory.calls) == 1


def test_load_falls_back_to_cpu(make_cfg):
    cfg = make_cfg()
    factory = Factory(fail_devices={"cuda"})
    t = Transcriber(cfg.whisper, cfg.segment, model_factory=factory)
    result = t.transcribe("v.mp4")
    assert factory.calls == [("large-v3", "cuda", "float16"), ("large-v3", "cpu", "int8")]
    assert result.device == "cpu"


def test_runtime_cuda_error_retries_on_cpu(make_cfg):
    cfg = make_cfg()
    factory = Factory(fail_on_iter_devices={"cuda"})
    t = Transcriber(cfg.whisper, cfg.segment, model_factory=factory)
    result = t.transcribe("v.mp4")
    assert [c[1] for c in factory.calls] == ["cuda", "cpu"]
    assert result.device == "cpu" and len(result.cues) == 3


def test_non_cuda_error_is_raised(make_cfg):
    cfg = make_cfg()

    class Broken(FakeModel):
        def transcribe(self, path, **kwargs):
            raise ValueError("Invalid data found when processing input")

    t = Transcriber(cfg.whisper, cfg.segment, model_factory=lambda *a, **k: Broken("cuda"))
    with pytest.raises(ValueError):
        t.transcribe("bad.mp4")


def test_cpu_device_only(make_cfg):
    cfg = make_cfg(whisper={"device": "cpu"})
    factory = Factory()
    Transcriber(cfg.whisper, cfg.segment, model_factory=factory).load()
    assert factory.calls == [("large-v3", "cpu", "int8")]


def test_load_failure_everywhere(make_cfg):
    cfg = make_cfg()
    factory = Factory(fail_devices={"cuda", "cpu"})
    with pytest.raises(RuntimeError, match="Could not load"):
        Transcriber(cfg.whisper, cfg.segment, model_factory=factory).load()


def test_is_cuda_error():
    assert is_cuda_error(RuntimeError("cuDNN failed"))
    assert is_cuda_error(RuntimeError("CUDA out of memory"))
    assert not is_cuda_error(ValueError("bad input file"))


def test_nvidia_dll_dirs(tmp_path, monkeypatch):
    for sub in ("cublas", "cudnn"):
        d = tmp_path / "nvidia" / sub / "bin"
        d.mkdir(parents=True)
        (d / f"{sub}64.dll").write_bytes(b"")
    (tmp_path / "nvidia" / "empty" / "bin").mkdir(parents=True)
    spec = SimpleNamespace(submodule_search_locations=[str(tmp_path / "nvidia")])
    monkeypatch.setattr(tr.importlib.util, "find_spec", lambda name: spec)
    dirs = tr.nvidia_dll_dirs()
    assert [d.parent.name for d in dirs] == ["cublas", "cudnn"]


def test_setup_cuda_dlls_adds_dirs(tmp_path, monkeypatch):
    d = tmp_path / "nvidia" / "cublas" / "bin"
    d.mkdir(parents=True)
    (d / "cublas64_12.dll").write_bytes(b"")
    spec = SimpleNamespace(submodule_search_locations=[str(tmp_path / "nvidia")])
    monkeypatch.setattr(tr.importlib.util, "find_spec", lambda name: spec)
    monkeypatch.setattr(tr, "_dll_setup_done", False)
    monkeypatch.setattr(tr.sys, "platform", "win32")
    added = []
    monkeypatch.setattr(tr.os, "add_dll_directory", lambda p: added.append(p) or object(), raising=False)
    monkeypatch.setenv("PATH", "C:\\Windows")
    tr.setup_cuda_dlls()
    assert added == [str(d)]
    assert tr.os.environ["PATH"].split(tr.os.pathsep)[0] == str(d)


class FakePipeline:
    def __init__(self, model, fail=False):
        self.model = model
        self.fail = fail
        self.calls = []

    def transcribe(self, path, batch_size, **kwargs):
        self.calls.append((batch_size, kwargs))
        if self.fail:
            raise RuntimeError("CUDA failed with error out of memory")
        return self.model.transcribe(path, **kwargs)


def make_batched(fail=False):
    made = []

    def factory(model):
        made.append(FakePipeline(model, fail))
        return made[-1]

    return factory, made


def test_batched_on_gpu(make_cfg):
    cfg = make_cfg(whisper={"batch_size": 8})
    bfactory, made = make_batched()
    t = Transcriber(cfg.whisper, cfg.segment, model_factory=Factory(), batched_factory=bfactory)
    result = t.transcribe("v.mp4")
    assert len(made) == 1 and made[0].calls[0][0] == 8
    assert made[0].calls[0][1]["word_timestamps"] is True and made[0].calls[0][1]["vad_filter"] is True
    assert made[0].calls[0][1]["vad_parameters"]["threshold"] == 0.15
    assert made[0].calls[0][1]["vad_parameters"]["neg_threshold"] == 0.05
    assert [c.text for c in result.cues] == ["Hello there.", "Bye now.", "No words"]
    t.transcribe("w.mp4")
    assert len(made) == 1  # pipeline reused for the same model


def test_vad_disabled_omits_vad_parameters(make_cfg):
    cfg = make_cfg(whisper={"vad": False})
    factory = Factory()
    Transcriber(cfg.whisper, cfg.segment, model_factory=factory).transcribe("v.mp4")
    kwargs = factory.models[0].kwargs
    assert kwargs["vad_filter"] is False
    assert "vad_parameters" not in kwargs


def test_batched_disabled_on_cpu_or_without_vad(make_cfg):
    bfactory, made = make_batched()
    cfg = make_cfg(whisper={"batch_size": 8, "device": "cpu"})
    Transcriber(cfg.whisper, cfg.segment, model_factory=Factory(), batched_factory=bfactory).transcribe("v.mp4")
    cfg = make_cfg(whisper={"batch_size": 8, "vad": False})
    Transcriber(cfg.whisper, cfg.segment, model_factory=Factory(), batched_factory=bfactory).transcribe("v.mp4")
    assert made == []


def test_batched_oom_retries_unbatched_on_gpu(make_cfg):
    cfg = make_cfg(whisper={"batch_size": 16})
    factory = Factory()
    bfactory, made = make_batched(fail=True)
    t = Transcriber(cfg.whisper, cfg.segment, model_factory=factory, batched_factory=bfactory)
    result = t.transcribe("v.mp4")
    assert result.device == "cuda"  # stayed on the GPU
    assert [c[1] for c in factory.calls] == ["cuda"]
    assert len(made[0].calls) == 1


def test_batched_then_unbatched_failure_goes_to_cpu(make_cfg):
    cfg = make_cfg(whisper={"batch_size": 8})
    factory = Factory(fail_on_iter_devices={"cuda"})
    bfactory, made = make_batched(fail=True)
    result = Transcriber(cfg.whisper, cfg.segment, model_factory=factory, batched_factory=bfactory).transcribe("v.mp4")
    assert result.device == "cpu"
    assert [c[1] for c in factory.calls] == ["cuda", "cpu"]
