# Multilingual voice with explicit language switching

## What it does

The voice starts in English with Harper. Only a direct child request such as "Speak Spanish" changes the conversation language. English, Spanish, French, German and Portuguese are supported. Names, quoted words and the assistant's reply never choose a voice. Each queued turn keeps its language and voice even if the next turn switches.

The Phonon provider masks citation markers, source lists and URLs before segmentation and synthesis. It preserves ordinary numbers and English "Nous" pronunciation. A failed language server does not trigger a different voice or engine.

The OpenAI-compatible filler provider uses the same pinned language. If no answer arrives after two seconds, it speaks at most one short filler. It also passes the selected language and spoken-output rule to the LLM.

## Requirements

- The [patched-server](../patched-server/) add-on with the `connection.py` turn-language handoff. A stock connection does not call `begin_turn` or pass `speech_language`.
- An existing OpenAI-compatible LLM endpoint. Preserve its model, URL and credentials when selecting the filler provider.
- Five [ptts-openai-server](https://github.com/gradium-ai/xn-ptts/blob/main/ptts-openai-server/README.md) instances, one per language, reachable from the voice server container.
- The [phonon-40m-multilingual](https://huggingface.co/gradium/phonon-40m-multilingual) model. It is gated and licensed CC BY-NC 4.0 for non-commercial use. Ask Gradium about commercial use. Accept the terms and use your own Hugging Face token. The runtime is MIT OR Apache-2.0. No model weights or voice files are in this repo.
- Each language server loads its own model copy.

## Install

Run the installer commands from the repository's `server/` directory. Back up your config first. Do not replace it with the example snippet.

1. Install the patched-server add-on if its current connection handoff is not present. Review its changes before applying it.
2. Start the Phonon language servers using [tools/phonon-compose.example.yml](./tools/phonon-compose.example.yml) or [tools/start-phonon-ml.sh](./tools/start-phonon-ml.sh). Do not recreate the voice-server container. Its copied source files live in its writable layer.
3. Preview `./install-addon.sh multilingual dry-run`, then run `./install-addon.sh multilingual apply`. Set `NG_CONTAINER` to your existing voice container and `NG_BACKUP_DIR` to your chosen backup directory. The installer reads `addon.conf`; it does not copy the whole `files/` tree. The manifest explicitly installs the Phonon provider, filler provider and prompt. The installer creates missing destination directories, backs up existing files and restarts the same container.
4. Merge [config-snippet.yaml](./config-snippet.yaml) into `data/.config.yaml`. Copy your current LLM endpoint, model and credentials into `VoiceFillerLLM`; preserve any other existing LLM settings. Keep the previous LLM/TTS blocks and selected-module names for rollback. Preserve the rest of the prompt and all kid-safe rules.
5. Run `docker restart <container>` after the config merge. Do not use compose up/down to apply these copied files.

On Docker Desktop, `host.docker.internal` reaches the host's Phonon servers. On Linux, use a reachable host address or service names on the same Docker network. Keep the language URLs and voice names matched to the servers you started.

## Verify

The log entry `PhononML ready: conversation-locked en/Harper` confirms the default. Say "Speak Spanish" and then "Speak English" to switch back. An English reply containing a German name should keep Harper. Citation markers and source URLs should not be spoken. Filler speech should use the same selected language.

For offline regressions, use Python 3.10 or newer with `requests` and `httpx`, plus an offline upstream xiaozhi-server checkout. The supported upstream revision is recorded in [UPSTREAM.md](../patched-server/UPSTREAM.md). From the repository root run:

```
python3 -B server/addons/multilingual/tests/test_voice_fix.py --upstream-root /path/to/offline/xiaozhi-server
```

The suite loads providers and connection code from this repository and the real TTS queue from that offline checkout. It blocks network connections and fixtures config, logging, codecs and unrelated integrations. No running voice server or keys are needed. These are offline regression checks, not physical-listening acceptance.

## Rollback

Restore the previous selected LLM/TTS names and prompt-template setting from your config backup. Restore any other config values you changed. Then run `./install-addon.sh multilingual rollback <timestamp>` with the same `NG_CONTAINER` and `NG_BACKUP_DIR` used for installation. The installer restores all three manifest files and restarts the same container. It removes a file only if its installation record says that file was previously absent. The patched-server add-on has its own separate backup if you also changed it.
