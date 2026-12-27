import pytest

from backend.collectors import utils

pytestmark = pytest.mark.skipif(
    utils._CSafeLoader is None, reason="PyYAML built without libyaml"
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Rejected by libyaml, read by the Python parser.
        ("tts: {voice:, speed: 1}\n", {"tts": {"voice": None, "speed": 1}}),
        # Rejected by both: the simple key:value parser takes over.
        ("model: m\nname: [a\n", {"model": "m", "name": "[a"}),
        # Not a mapping.
        ("- a: 1\n", {"- a": "1"}),
        ("", {}),
    ],
)
def test_result_does_not_depend_on_libyaml(monkeypatch, text, expected):
    assert utils.load_yaml(text) == expected
    monkeypatch.setattr(utils, "_CSafeLoader", None)
    assert utils.load_yaml(text) == expected


def test_valid_config_is_not_parsed_by_the_slow_loader(monkeypatch):
    def slow(_text):
        raise AssertionError("pure-Python parser used")

    monkeypatch.setattr(utils._yaml, "safe_load", slow)
    text = "model:\n  default: m\n  max: 010\non: 2024-01-02\n"
    assert utils.load_yaml(text)["model"] == {"default": "m", "max": 8}
