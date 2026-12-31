"""Unit tests for CorrectTypos pipeline stage."""

import tomllib
from pathlib import Path

import pytest

from voicetype.pipeline import PipelineContext
from voicetype.pipeline.stages.correct_typos import CorrectTypos


class MockIconController:
    """Mock icon controller for testing."""

    def set_icon(self, state: str, duration: float = None):
        pass


def create_test_context():
    """Create a minimal PipelineContext for testing."""
    import threading

    return PipelineContext(
        config={},
        icon_controller=MockIconController(),
        trigger_event=None,
        cancel_requested=threading.Event(),
    )


class TestCorrectTypos:
    """Tests for CorrectTypos stage."""

    def test_simple_correction(self):
        """Test basic typo correction."""
        config = {
            "case_sensitive": False,
            "whole_word_only": True,
            "corrections": [
                ["machinelearning", "machine learning"],
            ],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("I love machinelearning", context)
        assert result == "I love machine learning"

    def test_multiple_corrections(self):
        """Test multiple typo corrections in one text."""
        config = {
            "case_sensitive": False,
            "whole_word_only": True,
            "corrections": [
                ["machinelearning", "machine learning"],
                ["air quotes", "error codes"],
            ],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("I love machinelearning and air quotes", context)
        assert result == "I love machine learning and error codes"

    def test_case_insensitive_by_default(self):
        """Test that corrections are case-insensitive by default."""
        config = {
            "case_sensitive": False,
            "whole_word_only": True,
            "corrections": [
                ["python", "Python"],
            ],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("I love python and PYTHON", context)
        assert result == "I love Python and Python"

    def test_case_sensitive_override(self):
        """Test case-sensitive override for specific corrections."""
        config = {
            "case_sensitive": False,
            "whole_word_only": True,
            "corrections": [
                ["python", "Python", "case_sensitive=true"],
            ],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("I love python and PYTHON", context)
        # Only lowercase "python" should be replaced
        assert result == "I love Python and PYTHON"

    def test_whole_word_only_default(self):
        """Test that whole_word_only=true only matches whole words."""
        config = {
            "case_sensitive": False,
            "whole_word_only": True,
            "corrections": [
                ["test", "exam"],
            ],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("This is a test and testing", context)
        # Should only replace "test", not "testing"
        assert result == "This is a exam and testing"

    def test_whole_word_typo_starting_with_punctuation(self):
        """Test that a typo starting with an apostrophe matches whole words."""
        config = {"corrections": [["'em", "them"]]}
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("let 'em pick, then see 'em.", context)
        assert result == "let them pick, then see them."

        # Not inside a contraction, and not the start of a longer word
        result = stage.execute("rock'em and the 'emergency' button", context)
        assert result == "rock'em and the 'emergency' button"

    def test_whole_word_typo_ending_with_punctuation(self):
        """Test that a typo ending with a period matches whole words."""
        config = {"corrections": [["etc.", "et cetera"]]}
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("apples, pears, etc. and more", context)
        assert result == "apples, pears, et cetera and more"

    def test_whole_word_typo_with_leading_space(self):
        """Test that a leading space in a typo works as its word boundary."""
        config = {"corrections": [[" 'em", " them"]]}
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("look at 'em later", context)
        assert result == "look at them later"

    def test_substring_matching_override(self):
        """Test substring matching with whole_word_only=false."""
        config = {
            "case_sensitive": False,
            "whole_word_only": True,
            "corrections": [
                ["test", "exam", "whole_word_only=false"],
            ],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("This is a test and testing", context)
        # Should replace both "test" and "test" in "testing"
        assert result == "This is a exam and examing"  # typos: ignore

    def test_multiple_overrides(self):
        """Test multiple overrides as separate arguments."""
        config = {
            "case_sensitive": False,
            "whole_word_only": True,
            "corrections": [
                ["Test", "exam", "case_sensitive=true", "whole_word_only=false"],
            ],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        # Case-sensitive and substring matching
        result = stage.execute("Test testing test", context)
        # Should only replace "Test" with capital T (case-sensitive)
        # "testing" has lowercase 't' so won't match
        assert result == "exam testing test"

    def test_none_input(self):
        """Test that None input returns None."""
        config = {
            "corrections": [
                ["test", "exam"],
            ],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute(None, context)
        assert result is None

    def test_no_corrections_configured(self):
        """Test that text passes through unchanged when no corrections."""
        config = {"corrections": []}
        stage = CorrectTypos(config)
        context = create_test_context()

        input_text = "This is some text"
        result = stage.execute(input_text, context)
        assert result == input_text

    def test_no_matches(self):
        """Test that text passes through unchanged when no matches."""
        config = {
            "corrections": [
                ["xyz", "abc"],
            ],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        input_text = "This is some text"
        result = stage.execute(input_text, context)
        assert result == input_text

    def test_multi_word_correction(self):
        """Test correction of multi-word phrases."""
        config = {
            "corrections": [
                ["air quotes", "error codes"],
            ],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("I hate air quotes in code", context)
        assert result == "I hate error codes in code"

    def test_regex_special_characters_escaped(self):
        """Test that regex special characters in typos are escaped."""
        config = {
            "corrections": [
                ["test.", "exam", "whole_word_only=false"],
            ],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        # Should only match literal "test.", not "testa" (where . is wildcard)
        result = stage.execute("test. testa", context)
        assert result == "exam testa"

    def test_invalid_correction_entry_skipped(self):
        """Test that invalid correction entries are skipped gracefully."""
        config = {
            "corrections": [
                ["valid", "correction"],
                ["invalid"],  # Missing correction part
                ["another", "valid"],
            ],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("valid invalid another", context)
        assert result == "correction invalid valid"

    def test_unknown_override_key_ignored(self):
        """Test that unknown override keys are ignored and defaults are used."""
        config = {
            "corrections": [
                ["test", "exam", "whole_work_only=false"],  # Typo in key name
            ],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        # The correction should still work with defaults (whole_word_only=True)
        # The typo "whole_work_only" is ignored, so whole_word_only stays True
        result = stage.execute("test testing", context)
        assert result == "exam testing"  # Only whole word matched, not "testing"

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("keep typing...", "keep typing"),
            ("keep typing…", "keep typing"),
            ("wait... then go…… ", "wait... then go "),
            ("one… two...", "one… two"),
            ("end.", "end."),
            ("version 1.2", "version 1.2"),
            ("...", ""),
            (None, None),
        ],
    )
    def test_optional_trailing_ellipsis_stage(self, text, expected):
        """Run the actual sample rule so TOML escaping and opt-in behavior are tested."""
        with (Path(__file__).parents[1] / "settings.example.toml").open("rb") as f:
            settings = tomllib.load(f)

        assert "StripTrailingEllipsis" not in settings["pipelines"][0]["stages"]
        config = settings["stage_configs"]["StripTrailingEllipsis"]
        assert config.pop("stage_class") == "CorrectTypos"
        assert CorrectTypos(config).execute(text, create_test_context()) == expected

    def test_regex_correction(self):
        """Test that regex=true treats the typo as a regular expression."""
        config = {"corrections": [[r"\b(um|uh)\b,? *", "", "regex=true"]]}
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("The, um, umbrella is uh over there", context)
        assert result == "The, umbrella is over there"

    def test_regex_correction_with_group_reference(self):
        """Test that a regex correction can reuse groups from the match."""
        config = {"corrections": [[r"(\d+) percent", r"\1%", "regex=true"]]}
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("Up 5 percent, then 12 Percent", context)
        assert result == "Up 5%, then 12%"

    def test_regex_sets_its_own_word_boundaries(self):
        """Test that whole_word_only does not apply to regex corrections."""
        config = {
            "whole_word_only": True,
            "corrections": [["colou?r", "hue", "regex=true"]],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("Colors and colour", context)
        assert result == "hues and hue"

    def test_regex_with_case_sensitive_override(self):
        """Test that case_sensitive applies to regex corrections."""
        config = {
            "corrections": [["colou?r", "hue", "regex=true", "case_sensitive=true"]],
        }
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("Colour and color", context)
        assert result == "Colour and hue"

    @pytest.mark.parametrize(
        "rule",
        [
            ["(unclosed", "x", "regex=true"],
            [r"(one) group", r"\2", "regex=true"],
            [r"(one) group", r"\g<missing>", "regex=true"],
            ["o{9999999999}", "x", "regex=true"],  # OverflowError
            ["(?a)(?u)one", "x", "regex=true"],  # ValueError
            ["one", 1],
            ["one", "two", True],
        ],
    )
    def test_broken_rule_skipped(self, rule):
        """Test that a broken rule is skipped and the others still apply."""
        config = {"corrections": [rule, ["test", "exam"]]}
        stage = CorrectTypos(config)
        context = create_test_context()

        result = stage.execute("one group test", context)
        assert result == "one group exam"
