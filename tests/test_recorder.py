from types import SimpleNamespace

import pytest

import src.recorder as recorder


class _FakeObs:
    def __init__(self, scenes, current, windows):
        self.scenes = scenes          # scene name -> list of scene items
        self.current = current
        self.windows = windows        # source name -> window setting (None = 無し)

    def get_scene_list(self):
        return SimpleNamespace(scenes=[{"sceneName": n} for n in self.scenes])

    def get_current_program_scene(self):
        return SimpleNamespace(current_program_scene_name=self.current)

    def set_current_program_scene(self, name):
        self.current = name

    def get_scene_item_list(self, scene):
        return SimpleNamespace(scene_items=self.scenes[scene])

    def get_input_settings(self, name):
        w = self.windows.get(name)
        return SimpleNamespace(input_settings={} if w is None else {"window": w})


def _item(name, kind="window_capture", enabled=True):
    return {"sourceName": name, "inputKind": kind, "sceneItemEnabled": enabled}


WOT = "W.o.T. Client:App:WorldOfTanks.exe"


def _obs(current="hoge"):
    # 2026-12-22 の状況: 他ゲームを映すシーン hoge が選ばれたまま
    return _FakeObs(
        {"シーン": [_item("WoT")], "hoge": [_item("ウィンドウキャプチャ")]},
        current,
        {"WoT": WOT, "ウィンドウキャプチャ": "Brotato:Engine:Brotato.exe"},
    )


class TestSelectScene:
    def test_switches_to_configured_scene(self, monkeypatch):
        monkeypatch.setattr(recorder, "OBS_SCENE", "シーン")
        c = _obs()
        assert recorder.select_scene(c) == "シーン"
        assert c.current == "シーン"

    def test_missing_scene_raises(self, monkeypatch):
        monkeypatch.setattr(recorder, "OBS_SCENE", "録画")
        with pytest.raises(RuntimeError, match="録画"):
            recorder.select_scene(_obs())

    def test_unset_keeps_current(self, monkeypatch):
        monkeypatch.setattr(recorder, "OBS_SCENE", None)
        c = _obs()
        assert recorder.select_scene(c) == "hoge"
        assert c.current == "hoge"


class TestSceneCaptureProblems:
    def test_wot_window_ok(self):
        assert recorder.scene_capture_problems(_obs(), "シーン") == []

    def test_other_game_window_ng(self):
        assert recorder.scene_capture_problems(_obs(), "hoge")

    def test_disabled_source_ng(self):
        c = _FakeObs({"s": [_item("WoT", enabled=False)]}, "s", {"WoT": WOT})
        assert recorder.scene_capture_problems(c, "s")

    def test_monitor_capture_ok(self):
        c = _FakeObs({"s": [_item("画面", kind="monitor_capture")]}, "s", {})
        assert recorder.scene_capture_problems(c, "s") == []

    def test_no_capture_ng(self):
        c = _FakeObs({"s": [_item("音", kind="wasapi_output_capture")]}, "s", {})
        assert recorder.scene_capture_problems(c, "s")
