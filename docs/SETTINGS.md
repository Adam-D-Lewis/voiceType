# VoiceType Settings Configuration

VoiceType uses TOML configuration files to define voice transcription pipelines.

## Settings File Locations

Settings files are searched in the following order:

1. `./settings.toml` (current directory)
2. `~/.config/voicetype/settings.toml` (user config)
3. `/etc/voicetype/settings.toml` (system-wide)

You can also specify a custom settings file using the `--settings-file` command-line argument.

## Quick Start

Copy the example settings file:

```bash
cp settings.example.toml settings.toml
```

The default configuration provides a basic voice-to-text pipeline using the Pause key.

## Pipeline Configuration

Pipelines define sequences of stages that process voice input. Each pipeline consists of:

- **name**: Unique identifier for the pipeline
- **enabled**: Whether the pipeline is active (true/false)
- **hotkey** or **hotkeys**: One key combination, or a list of buttons that each trigger the pipeline
- **stages**: Ordered list of processing stages

### Example Pipeline

```toml
[[pipelines]]
name = "default"
enabled = true
hotkey = "<pause>"
stages = ["RecordAudio", "Transcribe", "CorrectTypos", "TypeText"]
```

## Available Stages

### record_audio

Records audio while the hotkey is held down.

**Parameters:**
- `device_name` (string): Record from the first input device whose name contains this text. When it isn't set, VoiceType records from the system's default microphone

**Input:** None
**Output:** Audio file (automatically cleaned up)

---

### transcribe

Converts recorded audio to text using speech recognition.

**Parameters:**
- `provider` (string): Transcription provider
  - `"local"`: Uses faster-whisper for local transcription (default, offline). Accepts a `vocabulary` list of words to favor, passed to Whisper as hotwords
  - `"parakeet"`: Uses NVIDIA Parakeet on the CPU (offline, no GPU needed). `model` is `"parakeet-tdt-0.6b-v2"` (English, the default), `"parakeet-unified-en-0.6b"` (English, under the NVIDIA Open Model License) or `"parakeet-tdt-0.6b-v3"` (25 European languages, detected automatically). v2 and Unified run on transcribe-cpp and accept a `vocabulary` list of words to favor; v3 runs on onnx-asr
  - `"litellm"`: Uses cloud-based transcription (requires API key)
- `minimum_duration` (float): Minimum audio duration in seconds to process (default: 0.25)

**Input:** Audio file
**Output:** Transcribed text string

---

### type_text

Types the transcribed text at the current cursor position.

**Parameters:**
- `modifier_release_delay` (float): Seconds to wait after a hotkey with modifiers (e.g. `<ctrl>+<alt>+<space>`) is released before typing, so keys you are still holding don't turn the text into shortcuts (default: 0.1). Only used on Wayland; elsewhere voiceType checks the keys and waits for them to be released

**Input:** Text string
**Output:** None

## Hotkey Format

Hotkeys can be:

- **Special keys**: `<pause>`, `<f1>`, `<f2>`, ..., `<f12>`, `<esc>`, etc.
- **With modifiers**: `<ctrl>+<alt>+p`, `<shift>+<f1>`, etc.
- **Regular keys**: `a`, `b`, `1`, `2`, etc.

### Multiple Buttons for One Pipeline

Use `hotkeys` to let either button activate the same pipeline:

```toml
[[pipelines]]
name = "default"
enabled = true
hotkeys = ["<pause>", "<f12>"]
stages = ["RecordAudio", "Transcribe", "CorrectTypos", "TypeText"]
```

Hold either button to record, then release that button to finish. Both buttons use
the same stages and output destination. Releases are tracked separately for each
button.

You can also combine a keyboard hotkey with a remote button:
`hotkeys = ["<pause>", "remote:main"]`. Remote buttons require `enabled = true`
under `[remote]`; see [the Pico setup guide](../contrib/pico2w/README.md).

Use either `hotkey` or `hotkeys` in each pipeline. Existing `hotkey = "<pause>"`
configurations still work. The list must contain at least one non-empty string,
with no duplicates. Each hotkey can belong to only one enabled pipeline.

## Multiple Pipelines

You can define multiple pipelines with different configurations:

```toml
# Fast local transcription
[[pipelines]]
name = "quick_transcribe"
enabled = true
hotkey = "<pause>"

[[pipelines.stages]]
func = "record_audio"

[[pipelines.stages]]
func = "transcribe"
provider = "local"
minimum_duration = 0.25

[[pipelines.stages]]
func = "type_text"


# Higher quality cloud transcription (disabled by default)
[[pipelines]]
name = "cloud_transcribe"
enabled = false
hotkey = "<f12>"

[[pipelines.stages]]
func = "record_audio"

[[pipelines.stages]]
func = "transcribe"
provider = "litellm"
minimum_duration = 0.5

[[pipelines.stages]]
func = "type_text"
```

## Legacy Configuration

For backward compatibility, the old configuration format is still supported:

```toml
[voice]
provider = "local"
minimum_duration = 0.25

[hotkey]
hotkey = "<pause>"
```

These settings are automatically migrated to a default pipeline configuration at runtime.

## Command-Line Usage

```bash
# Use default settings location
voicetype

# Use custom settings file
voicetype --settings-file /path/to/settings.toml
```

## Troubleshooting

### "No pipelines configured" warning

This means no `[[pipelines]]` section was found in your settings file. Either:
1. Copy `settings.example.toml` to `settings.toml`
2. Add legacy `[voice]` and `[hotkey]` sections (will be auto-migrated)

### "No enabled pipelines found" warning

All pipelines have `enabled = false`. Set at least one pipeline to `enabled = true`.

### Hotkey not working

- Ensure the hotkey format is correct (e.g., `<pause>` not `pause`)
- Check system permissions for keyboard input
- On Linux Wayland, ensure XWayland is available
