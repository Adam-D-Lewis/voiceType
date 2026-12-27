"""Tests for multiple buttons bound to the same pipeline."""

from unittest.mock import Mock, call

import pytest

from voicetype.pipeline import HotkeyDispatcher, PipelineManager, ResourceManager
from voicetype.settings import Settings, load_settings


@pytest.fixture
def manager():
    manager = PipelineManager(ResourceManager(), Mock())
    yield manager
    manager.shutdown()


@pytest.mark.parametrize(
    "binding, expected",
    [
        ('hotkey = "<pause>"', ["<pause>"]),
        ('hotkeys = ["<pause>"]', ["<pause>"]),
        ('hotkeys = ["<pause>", "<f12>"]', ["<pause>", "<f12>"]),
        ('hotkeys = ["<pause>", "remote:main"]', ["<pause>", "remote:main"]),
        ('hotkeys = ["remote:main", "remote:extra"]', ["remote:main", "remote:extra"]),
    ],
)
def test_load_hotkeys_from_toml(manager, tmp_path, binding, expected):
    config_file = tmp_path / "settings.toml"
    config_file.write_text(
        f'[[pipelines]]\nname = "dictation"\n{binding}\nstages = ["RecordAudio"]\n'
    )
    settings = load_settings(config_file)
    manager.load_pipelines(settings.pipelines, settings.stage_configs)

    pipeline = manager.get_pipeline_by_name("dictation")
    assert pipeline.hotkeys == expected
    assert manager.list_enabled_pipelines() == ["dictation"]
    for hotkey in expected:
        assert manager.get_pipeline_by_hotkey(hotkey) is pipeline


@pytest.mark.parametrize(
    "binding, message",
    [
        ({}, "must specify 'hotkey' or 'hotkeys'"),
        ({"hotkey": "<pause>", "hotkeys": ["<f12>"]}, "not both"),
        ({"hotkeys": []}, "non-empty list"),
        ({"hotkeys": "<pause>"}, "non-empty list"),
        ({"hotkeys": None}, "non-empty list"),
        ({"hotkeys": ["<pause>", ""]}, "non-empty string"),
        ({"hotkeys": ["   "]}, "non-empty string"),
        ({"hotkeys": ["<pause>", 12]}, "non-empty string"),
        ({"hotkeys": ["<pause>", ["<f12>"]]}, "non-empty string"),
        ({"hotkeys": ["<pause>", "<pause>"]}, "duplicate hotkeys"),
        ({"hotkey": ["<pause>", "<f12>"]}, "non-empty string"),
        ({"hotkey": ""}, "non-empty string"),
    ],
)
def test_invalid_hotkeys_are_rejected(manager, binding, message):
    with pytest.raises(ValueError, match=message):
        manager.load_pipelines(
            [{"name": "dictation", "stages": ["RecordAudio"], **binding}]
        )
    assert not manager.pipelines
    assert not manager.hotkey_to_pipeline


@pytest.mark.parametrize(
    "first, second",
    [
        ({"hotkeys": ["<pause>", "<f12>"]}, {"hotkey": "<f12>"}),
        ({"hotkey": "<f12>"}, {"hotkeys": ["<pause>", "<f12>"]}),
        ({"hotkeys": ["<f1>", "<f12>"]}, {"hotkeys": ["<pause>", "<f12>"]}),
    ],
)
def test_conflicts_include_secondary_hotkeys(manager, first, second):
    manager.load_pipelines([{"name": "first", "stages": ["RecordAudio"], **first}])
    with pytest.raises(ValueError, match="Hotkey conflict: '<f12>'.*'first'.*'second'"):
        manager.load_pipelines(
            [{"name": "second", "stages": ["RecordAudio"], **second}]
        )
    assert manager.get_pipeline_by_name("second") is None
    assert "second" not in manager.hotkey_to_pipeline.values()


def test_disabled_pipeline_does_not_register_any_hotkeys(manager):
    manager.load_pipelines(
        [
            {"name": "enabled", "hotkey": "<pause>", "stages": ["RecordAudio"]},
            {
                "name": "disabled",
                "enabled": False,
                "hotkeys": ["<pause>", "<f12>"],
                "stages": ["RecordAudio"],
            },
        ]
    )
    assert manager.get_pipeline_by_hotkey("<pause>").name == "enabled"
    assert manager.get_pipeline_by_hotkey("<f12>") is None


def test_buttons_dispatch_same_pipeline_with_independent_releases(manager, monkeypatch):
    manager.load_pipelines(
        [
            {
                "name": "dictation",
                "hotkeys": ["<pause>", "<f12>"],
                "stages": ["RecordAudio"],
            }
        ]
    )
    execute = Mock(side_effect=["execution-1", "execution-2"])
    cancel = Mock()
    monkeypatch.setattr(manager.executor, "execute_pipeline", execute)
    monkeypatch.setattr(manager.executor, "cancel_pipeline", cancel)
    dispatcher = HotkeyDispatcher(manager)

    for hotkey in ("<pause>", "<f12>"):
        assert dispatcher._on_press(hotkey)
    first_event = dispatcher.active_events["<pause>"]
    second_event = dispatcher.active_events["<f12>"]
    assert first_event is not second_event
    assert execute.call_args_list == [
        call(
            pipeline_name="dictation",
            stages=manager.pipelines["dictation"].stages,
            trigger_event=event,
        )
        for event in (first_event, second_event)
    ]

    dispatcher._on_release("<f12>")
    assert second_event.wait_for_completion(timeout=0)
    assert not first_event.wait_for_completion(timeout=0)
    assert dispatcher._on_cancel("<pause>")
    cancel.assert_called_once_with("execution-1")
    assert first_event.wait_for_completion(timeout=0)
    assert not dispatcher.active_events
    assert not dispatcher.active_pipeline_ids


def test_rejected_button_does_not_release_active_button(manager, monkeypatch):
    manager.load_pipelines(
        [
            {
                "name": "dictation",
                "hotkeys": ["<pause>", "remote:main"],
                "stages": ["RecordAudio"],
            }
        ]
    )
    monkeypatch.setattr(
        manager.executor, "execute_pipeline", Mock(side_effect=["execution-1", None])
    )
    dispatcher = HotkeyDispatcher(manager)

    assert dispatcher._on_press("<pause>")
    first_event = dispatcher.active_events["<pause>"]
    assert not dispatcher._on_press("remote:main")
    dispatcher._on_release("remote:main")
    assert not first_event.wait_for_completion(timeout=0)
    assert dispatcher.active_pipeline_ids == {"<pause>": "execution-1"}
    dispatcher._on_release("<pause>")
    assert first_event.wait_for_completion(timeout=0)


@pytest.mark.parametrize(
    "hotkeys, local, remote",
    [
        (["<pause>", "<f12>"], ["<pause>", "<f12>"], []),
        (["<pause>", "remote:main"], ["<pause>"], ["remote:main"]),
        (["remote:main", "remote:extra"], [], ["remote:main", "remote:extra"]),
    ],
)
def test_startup_registers_all_buttons_on_matching_listeners(
    monkeypatch, hotkeys, local, remote
):
    import voicetype.__main__ as app

    settings = Settings(
        pipelines=[
            {"name": "dictation", "hotkeys": hotkeys, "stages": ["RecordAudio"]},
            {
                "name": "disabled",
                "enabled": False,
                "hotkeys": ["<f1>", "remote:off"],
                "stages": ["RecordAudio"],
            },
        ],
        remote={"enabled": bool(remote)},
    )
    monkeypatch.setattr(app.sys, "argv", ["run-voicetype"])
    monkeypatch.setattr(app, "load_settings", Mock(return_value=settings))
    for name in (
        "configure_logging",
        "initialize_telemetry",
        "shutdown_telemetry",
        "create_tray",
        "_build_menu",
        "play_sound",
    ):
        monkeypatch.setattr(app, name, Mock())
    local_factory = Mock()
    remote_factory = Mock()
    monkeypatch.setattr(app, "get_platform_listener", local_factory)
    monkeypatch.setattr(app, "RemoteHotkeyListener", remote_factory)

    app.main()

    assert local_factory.call_count == bool(local)
    assert remote_factory.call_count == bool(remote)
    assert local_factory.return_value.add_hotkey.call_args_list == [
        call(hotkey, name="dictation") for hotkey in local
    ]
    assert remote_factory.return_value.add_hotkey.call_args_list == [
        call(hotkey, name="dictation") for hotkey in remote
    ]
