"""Offline regressions against repository providers and the real upstream TTS queue.

Run in a dedicated Python process from the repository root:
    python3 -B server/addons/multilingual/tests/test_voice_fix.py \\
        --upstream-root /path/to/offline/xiaozhi-server

Requires Python 3.10+, requests and httpx, plus an offline upstream checkout for
base.py, DTOs and text utilities (not a running server). No keys or config needed.
The add-on OpenAI TTS parent, Phonon provider, filler and connection always come
from this repository. Only HTTP/audio decoding and unrelated server integrations
are fixtures; queue draining, segmentation, filtering and turn selection are real.
The support module blocks socket connections and suppresses server startup/log
side effects. Use -B to keep the upstream checkout free of bytecode writes.
"""
import asyncio
import importlib.util
import json
import queue
import threading

import types
import unittest
from unittest.mock import patch

from offline_support import prepare

phonon, CONNECTION_PATH, FILLER_PATH = prepare()
from core.providers.tts.dto.dto import ContentType, SentenceType, TTSMessageDTO
from core.providers.tts import base

CONFIG = {"api_key": "offline-test-placeholder-not-a-credential", "api_url": "http://127.0.0.1:8661/v1/audio/speech", "voice": "Harper", "model": "tts-1", "format": "wav", "speed": 1, "default_lang": "en", "lang_urls": {"en": "http://127.0.0.1:8661/v1/audio/speech", "de": "http://127.0.0.1:8683/v1/audio/speech", "es": "http://127.0.0.1:8681/v1/audio/speech", "fr": "http://127.0.0.1:8682/v1/audio/speech", "pt": "http://127.0.0.1:8684/v1/audio/speech"}, "lang_voices": {"en": "Harper", "de": "Jette", "es": "Noa", "fr": "Noémie", "pt": "Isadora"}, "fallback_url": "http://127.0.0.1:8660/v1/audio/speech"}


def provider():
    p = phonon.TTSProvider(CONFIG, True)
    p.calls = []
    def post(url, data, headers):
        p.calls.append({"url": url, "input": data["input"], "voice": data["voice"]})
        return types.SimpleNamespace(status_code=200, content=b"offline-audio-fixture")
    p._post = post
    p.conn = types.SimpleNamespace(sample_rate=24000, sentence_id="turn-1", client_abort=False, stop_event=threading.Event())
    p.opus_encoder = None
    return p


def stream(p, chunks, turn="turn-1"):
    p.conn.sentence_id = turn
    p.tts_text_queue.put(TTSMessageDTO(sentence_id=turn, sentence_type=SentenceType.FIRST, content_type=ContentType.ACTION))
    for chunk in chunks:
        p.tts_text_queue.put(TTSMessageDTO(sentence_id=turn, sentence_type=SentenceType.MIDDLE, content_type=ContentType.TEXT, content_detail=chunk))
    p.tts_text_queue.put(TTSMessageDTO(sentence_id=turn, sentence_type=SentenceType.LAST, content_type=ContentType.ACTION))
    get = p.tts_text_queue.get
    # Read the real queue without waiting after the last fixture message.
    def drain(timeout=None):
        try:
            return get(block=False)
        except queue.Empty:
            p.conn.stop_event.set()
            raise
    p.conn.stop_event.clear()
    with patch.object(p.tts_text_queue, "get", drain), patch.object(base, "audio_bytes_to_data_stream"):
        p.tts_text_priority_thread()


class VoiceFixTests(unittest.TestCase):
    def test_english_with_german_words_stays_english(self):
        p = provider()
        text = "The AI story mentions Müller, Straße, and Über tools."
        asyncio.run(p.text_to_speak(text, None))
        self.assertEqual((p.last_used, p.calls[-1]["voice"]), ("en", "Harper"))
        print("SAMPLE", json.dumps({"input": text, "filtered": p.calls[-1]["input"], "language": p.last_used, "voice": p.calls[-1]["voice"]}, ensure_ascii=False))

    def test_direct_citations_sources_urls(self):
        p = provider()
        text = "Here is the AI news.[1][2][3]\nSources:\n[1] Reuters https://www.reuters.com/world/ai-news\n2] https://www.reuters.com/technology/ai"
        asyncio.run(p.text_to_speak(text, None))
        self.assertEqual(p.calls[-1]["input"], "Here is the AI news.")
        print("SAMPLE", json.dumps({"filtered": p.calls[-1]["input"], "language": p.last_used, "voice": p.calls[-1]["voice"]}))

    def test_citation_only_does_not_call_tts(self):
        p = provider()
        for text in ("[1][2][3]", "2] https://www.reuters.com/story", "Sources:\nReuters https://www.reuters.com/story"):
            asyncio.run(p.text_to_speak(text, None))
        self.assertEqual(p.calls, [])

    def test_markdown_and_bare_urls(self):
        p = provider()
        asyncio.run(p.text_to_speak("Read [the story](https://example.com/a?x=1) or www.example.org/news and example.net/report.[2, 3]", None))
        spoken = p.calls[-1]["input"]
        self.assertNotRegex(spoken, r"https?|www|example|\[|\]")
        self.assertIn("the story", spoken)

    def test_queue_split_citations_and_source_tail(self):
        p = provider()
        text = "Here is the news![1, 2][3]\nSources:\n1. Reuters, https://www.reuters.com/world?a=b&c=d. More source notes!"
        stream(p, list(text))
        # The existing queue deliberately strips edge punctuation before synthesis.
        self.assertEqual(" ".join(c["input"] for c in p.calls), "Here is the news")

    def test_queue_url_punctuation_does_not_leak(self):
        p = provider()
        text = "Look at this, https://example.com/a?x=1,2&y=3; then keep talking!"
        stream(p, list(text))
        self.assertNotRegex(" ".join(c["input"] for c in p.calls), r"https|example|x=|y=|1|2|3")
        self.assertIn("then keep talking", " ".join(c["input"] for c in p.calls))

    def test_source_filter_resets_next_turn(self):
        p = provider()
        stream(p, ["First answer! Sources:\n[1] Reuters https://example.com/a"])
        stream(p, ["The next answer is still spoken!"], "turn-2")
        self.assertEqual(p.calls[-1]["input"], "The next answer is still spoken")

    def test_explicit_switch_and_session_lock(self):
        p = provider()
        self.assertEqual(p.begin_turn("Please switch to German.", "one"), "de")
        p.current_sentence_id = "one"
        asyncio.run(p.text_to_speak("Hello, this sentence is English.", None))
        self.assertEqual(p.calls[-1]["voice"], "Jette")
        self.assertEqual(p.begin_turn("Tell me about an English game.", "two"), "de")
        p.current_sentence_id = "two"
        asyncio.run(p.text_to_speak("The game is fun!", None))
        self.assertEqual(p.calls[-1]["voice"], "Jette")
        self.assertEqual(p.begin_turn("Can you speak English please?", "three"), "en")
        self.assertEqual(provider().pick_lang("Straße"), "en")

    def test_only_explicit_child_requests_switch(self):
        p = provider()
        for text in ("Tell me about German games.", "Do not speak German.", "What does 'speak German' mean?", "She said switch to German.", "Hallo danke schön", "Can you speak German or French?", "Translate hello into German."):
            with self.subTest(text=text):
                self.assertEqual(p.begin_turn(text, "turn"), "en")
        self.assertEqual(p.begin_turn("Spanish please!", "new"), "es")

    def test_switch_commands_supported_languages(self):
        for text, lang in (("Speak French", "fr"), ("Please reply in Portuguese", "pt"), ("Switch to Spanish", "es"), ("Bitte sprich Englisch", "en"), ("Habla en español por favor", "es")):
            with self.subTest(text=text):
                self.assertEqual(provider().begin_turn(text, "one"), lang)

    def test_inflight_turn_keeps_voice_when_next_turn_switches(self):
        p = provider()
        p.begin_turn("Tell a story", "old")
        p.current_sentence_id = "old"
        p.begin_turn("Speak German", "new")
        asyncio.run(p.text_to_speak("Still the old reply.", None))
        self.assertEqual(p.calls[-1]["voice"], "Harper")
        p.current_sentence_id = "new"
        asyncio.run(p.text_to_speak("New reply.", None))
        self.assertEqual(p.calls[-1]["voice"], "Jette")

    def test_no_different_voice_on_provider_failure(self):
        p = provider()
        attempts = []
        def fail(url, data, headers):
            attempts.append((url, data["voice"]))
            return types.SimpleNamespace(status_code=503, text="fixture failure")
        p._post = fail
        p.begin_turn("Speak German", "one")
        p.current_sentence_id = "one"
        with self.assertRaises(Exception):
            asyncio.run(p.text_to_speak("Hallo!", None))
        self.assertEqual(attempts, [(CONFIG["lang_urls"]["de"], "Jette")])

    def test_plain_text_and_nous_pronunciation(self):
        p = provider()
        asyncio.run(p.text_to_speak("Nous-Girl has 3 games and 2 robots.", None))
        self.assertEqual(p.calls[-1]["input"], "Nooce-Girl has 3 games and 2 robots.")

    def test_voiceprint_wrapped_explicit_request(self):
        p = provider()
        self.assertEqual(p.begin_turn(json.dumps({"speaker": "test-child", "content": "Speak German"}), "one"), "de")

    def test_filler_uses_pinned_language_not_transcript(self):
        spec = importlib.util.spec_from_file_location("voice_fix_filler", FILLER_PATH)
        filler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(filler)
        llm = filler.LLMProvider.__new__(filler.LLMProvider)
        llm.filler_after_s = 0.001
        llm.filler_enabled = True
        captured = []
        filler_spoken = threading.Event()
        def reader(dialogue, q, stop):
            captured.append(dialogue)
            if not filler_spoken.wait(2):
                q.put(("error", AssertionError("No filler before the fixture deadline")))
                return
            q.put(("text", "Offline fixture answer."))
            q.put(("end", None))
        llm._reader = reader
        original_pick = llm._pick
        def pick_and_release(*args, **kwargs):
            choice = original_pick(*args, **kwargs)
            filler_spoken.set()
            return choice
        for lang in ("en", "de", "en"):
            filler_spoken.clear()
            with patch.object(llm, "_pick", wraps=pick_and_release) as pick:
                output = list(llm.response("fixture-session", [{"role": "user", "content": "Müller und Straße"}], speech_language=lang))
            self.assertEqual(pick.call_args.args[1], lang)
            self.assertEqual(output[-1], "Offline fixture answer.")
            self.assertIn("kid-safe", captured[-1][-1]["content"])

    def test_connection_passes_child_switch_before_queue_and_llm(self):
        spec = importlib.util.spec_from_file_location("voice_fix_connection", CONNECTION_PATH)
        connection = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(connection)
        p = provider()
        messages, seen = [], []
        dialogue = types.SimpleNamespace(put=messages.append, get_llm_dialogue_with_memory=lambda *a: [{"role": "user", "content": "Please speak German"}])
        def response(session_id, dialogue, **kwargs):
            seen.append((kwargs, p.session_lang, p.tts_text_queue.qsize()))
            raise RuntimeError("offline fixture stops after LLM handoff")
        conn = types.SimpleNamespace(tts=p, logger=phonon.logger, dialogue=dialogue, intent_type="nointent", memory=None, current_speaker=None, system_introduced_speakers=set(), config={}, llm=types.SimpleNamespace(response=response), session_id="test-session")
        with patch("core.utils.chat_log.set_state"):
            connection.ConnectionHandler.chat(conn, "Please speak German")
        self.assertEqual(seen, [({"speech_language": "de"}, "de", 1)])
        self.assertEqual(p._turn_choices[conn.sentence_id], ("de", "Jette"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
