"""Correct typos stage for pipeline execution.

This stage corrects common typos or speech-to-text errors by replacing
configured typos with their correct spellings.
"""

import re
from typing import Any, List, Optional

from loguru import logger
from pydantic import BaseModel, Field

from voicetype.pipeline.context import PipelineContext
from voicetype.pipeline.stage_registry import STAGE_REGISTRY, PipelineStage


class CorrectTyposConfig(BaseModel):
    """Configuration for CorrectTypos stage."""

    case_sensitive: bool = Field(
        default=False,
        description="Default case sensitivity for matching",
    )
    whole_word_only: bool = Field(
        default=True,
        description="Default whole-word matching",
    )
    corrections: List[List[Any]] = Field(
        default_factory=list,
        description="List of correction rules: [typo, correction] or [typo, correction, overrides]",
    )


@STAGE_REGISTRY.register
class CorrectTypos(PipelineStage[Optional[str], Optional[str]]):
    r"""Replace configured typos with correct spellings.

    This stage allows you to fix common speech-to-text errors, correct
    capitalization, or standardize terminology before text is typed.

    Type signature: PipelineStage[Optional[str], Optional[str]]
    - Input: Optional[str] (transcribed text or None)
    - Output: Optional[str] (corrected text or None)

    Config parameters:
    - case_sensitive: Default case sensitivity for matching (default: false)
    - whole_word_only: Default whole-word matching (default: true)
    - corrections: List of correction rules. Each rule is a list with:
      [typo, correction] or [typo, correction, override1, override2, ...]
      where each override is a separate "key=value" string.

    The override "regex=true" makes the typo a Python regular expression, and
    lets the correction use its groups (\1). The expression sets its own word
    boundaries, so whole_word_only does not apply to it. Write it in single
    quotes: in double quotes, TOML turns \b into a backspace character.

    Example config:
        [correct_typos_stage]
        whole_word_only = true
        corrections = [
            ["machinelearning", "machine learning"],
            ["air quotes", "error codes"],
            ["Python", "python", "case_sensitive=true"],
            ["kubectl", "kubectl", "whole_word_only=false"],
            ["Pixie", "Pixi", "case_sensitive=true", "whole_word_only=false"],
            ['(\d+) percent', '\1%', "regex=true"],
        ]
    """

    required_resources = set()  # No exclusive resources needed

    def __init__(self, config: dict):
        """Initialize the correct typos stage.

        Args:
            config: Stage-specific configuration dict

        Raises:
            ValidationError: If config validation fails
        """
        # Parse and validate config
        self.cfg = CorrectTyposConfig(**config)

        # Keep settings accessible for internal methods
        self.case_sensitive = self.cfg.case_sensitive
        self.whole_word_only = self.cfg.whole_word_only

        # Parse and compile correction patterns
        self._patterns = self._parse_and_compile_corrections()

    # Valid override keys for validation
    VALID_OVERRIDE_KEYS = {"case_sensitive", "whole_word_only", "regex"}

    def _parse_correction_entry(self, entry: list) -> tuple:
        """Parse a correction entry from config.

        Args:
            entry: List with [typo, correction] or [typo, correction, override1, override2, ...]
                   Each override is a separate "key=value" string.
                   Example: ["typo", "fix", "case_sensitive=true", "whole_word_only=false"]

        Returns:
            Tuple of (typo, correction, case_sensitive, whole_word_only, regex)
        """
        typo = entry[0]
        correction = entry[1]

        # Start with defaults
        case_sensitive = self.case_sensitive
        whole_word_only = self.whole_word_only
        regex = False

        # Parse overrides if present - each is a separate argument
        for override_arg in entry[2:]:
            override_arg = override_arg.strip()
            if not override_arg:
                continue

            if "=" not in override_arg:
                logger.error(
                    f"Invalid override format '{override_arg}' for typo '{typo}'. "
                    f"Expected 'key=value'."
                )
                continue

            key, value = override_arg.split("=", 1)
            key = key.strip()
            value = value.strip().lower()

            # Validate the key
            if key not in self.VALID_OVERRIDE_KEYS:
                logger.error(
                    f"Unknown override option '{key}' for typo '{typo}'. "
                    f"Valid options are: {', '.join(sorted(self.VALID_OVERRIDE_KEYS))}."
                )
                continue

            if key == "case_sensitive":
                case_sensitive = value == "true"
            elif key == "whole_word_only":
                whole_word_only = value == "true"
            elif key == "regex":
                regex = value == "true"

        return typo, correction, case_sensitive, whole_word_only, regex

    def _compile_pattern(
        self, typo: str, case_sensitive: bool, whole_word_only: bool, regex: bool
    ) -> re.Pattern:
        """Compile a regex pattern for a typo.

        Args:
            typo: The typo text to match
            case_sensitive: Whether matching is case sensitive
            whole_word_only: Whether to match only whole words
            regex: Whether the typo is a regular expression, used as written

        Returns:
            Compiled regex pattern
        """
        # Escape special regex characters
        escaped_typo = re.escape(typo)

        if regex:
            pattern_str = typo
        elif whole_word_only:
            # Whole words: no word character may touch the match. \b gets this
            # wrong when a typo starts or ends with punctuation: before "'em" it
            # requires a word character, so it matches "rock'em", not "tell 'em".
            # A whitespace edge already ends the word, so it needs no check.
            before = "" if typo[:1].isspace() else r"(?<!\w)"
            after = "" if typo[-1:].isspace() else r"(?!\w)"
            pattern_str = f"{before}{escaped_typo}{after}"
        else:
            pattern_str = escaped_typo

        # Compile with appropriate flags
        flags = 0 if case_sensitive else re.IGNORECASE
        return re.compile(pattern_str, flags)

    def _parse_and_compile_corrections(self) -> list:
        """Parse corrections from config and compile regex patterns.

        Returns:
            List of tuples: (compiled_pattern, replacement_text, original_typo)
        """
        patterns = []

        # Get corrections from validated config
        corrections_list = self.cfg.corrections

        for entry in corrections_list:
            if not isinstance(entry, list) or len(entry) < 2:
                logger.warning(
                    f"Invalid correction entry format: {entry}. "
                    f"Expected [typo, correction] or [typo, correction, overrides]. "
                    f"Skipping."
                )
                continue

            # Catch everything: a broken rule can raise much more than re.error,
            # and this runs on every dictation, so one would fail them all.
            try:
                typo, correction, case_sensitive, whole_word_only, regex = (
                    self._parse_correction_entry(entry)
                )
                pattern = self._compile_pattern(
                    typo, case_sensitive, whole_word_only, regex
                )
                # sub() checks the correction's group references even when nothing
                # matches. Do that now, so a bad one can't fail a dictation later.
                pattern.sub(correction, "")
            except Exception as e:
                logger.error(f"Invalid correction {entry}: {e}. Skipping.")
                continue

            patterns.append((pattern, correction, typo))

        logger.debug(f"Loaded {len(patterns)} typo correction(s)")
        return patterns

    def execute(
        self, input_data: Optional[str], context: PipelineContext
    ) -> Optional[str]:
        """Apply typo corrections to input text.

        Args:
            input_data: Transcribed text or None
            context: PipelineContext (not used)

        Returns:
            Corrected text or None if no input
        """
        if input_data is None:
            logger.debug("No input to correct")
            return None

        if not self._patterns:
            logger.debug("No corrections configured, passing through unchanged")
            return input_data

        result = input_data
        corrections_made = []

        # Apply each correction pattern
        for pattern, replacement, original_typo in self._patterns:
            match = pattern.search(result)
            if match:
                result = pattern.sub(replacement, result)
                # Log the first match found
                corrections_made.append(f"'{match.group()}' → '{replacement}'")

        if corrections_made:
            logger.info(
                f"Applied {len(corrections_made)} correction(s): {', '.join(corrections_made)}"
            )
        else:
            logger.debug("No corrections needed")

        return result
