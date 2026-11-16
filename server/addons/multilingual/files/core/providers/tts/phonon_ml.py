"""PhononMLTTS: Phonon 40M multilingual, one ptts-openai-server per language (Nous-Girl).

Phonon picks its text normalization per SERVER (--lang), not per request. The connection
pins language and voice (default English) until an explicit child language-switch request:
  lang_urls: {en: http://host.docker.internal:8661/..., es: ...:8681, fr: ...:8682, de: ...:8683, pt: ...:8684}
No sentence detection or cross-voice fallback is used. Failed synthesis stays failed.
Citation/URL masking runs before segmentation and again at the final speech boundary.
The spoken "Nous" -> "Nooce" fix only runs for English (French "nous" is a real word).
Staged 2026-10-24. Remove this file and select PhononTTS again to undo.
"""
import json
import re
import requests
from core.providers.tts.openai import TTSProvider as OpenAITTSProvider
from config.logger import setup_logging

TAG = __name__
logger = setup_logging()
SPOKEN_FIXES_EN = [(re.compile(r"\bnous\b", re.I), "Nooce")]

import re
_W = re.compile(r"[a-zA-ZÀ-ÿœŒß']+")
# English disfluencies, ignored before guessing (2026-11-01: "um" counted as Portuguese).
_FILLER_RX = re.compile(r"\b(?:u+m+|u+h+|e+r+m*|h+m+|m+h*m+|a+h+|o+h+)\b[,.]?", re.I)
# Ambiguous short words (also common English) are left out of the foreign lists.
_STOP = {
 "en": "the a an and you is are to of it that this what was for with have do does not my your i me we can just like so yeah okay hey hi hello there how why where when be wow cool its it's i'm don't let's about song story play who little boy ate time please some want sing dance tell read".split(),
 "es": "el los las es son que en una por para con sí yo tú mi qué cómo dónde cuándo muy pero hola gracias bueno vamos está estás eres soy hay también puedes canción cantar un lo te y ya dame déjame digo mientras busco estoy".split(),
 "fr": "le les et est sont que des du une pour avec pas oui non je tu il elle nous vous mon mes ton qui quoi comment où quand très mais bonjour merci c'est ça suis avez peux chanson chanter est-ce instant dans jette coup d'oeil mémoire".split(),
 "de": "der das und ist sind dass zu von ein eine für mit nicht ja nein ich du sie wir ihr mein dein wie wo wann sehr aber hallo danke auch bin bist hast gut kannst mir lied".split(),
 "pt": "os é são que da em uma por para com não sim eu você meu minha como onde quando muito mas olá obrigado obrigada também estou está tem música pode só vou dá enquanto procuro pouquinho tentando lembrar".split(),
}
_STOP = {k: set(v) for k, v in _STOP.items()}
_CHARS = {"es": "ñ¿¡", "fr": "œèêëîïûù", "de": "ßäöü", "pt": "ãõ"}

def strip_fillers(text):
    return re.sub(r"\s{2,}", " ", _FILLER_RX.sub(" ", text or "")).strip()

def detect(text):
    """Returns (lang, confident). Leaves English only on real evidence: a language's
    special letters, or 2+ marker words that beat the English count. Latin text with no
    foreign markers (2+ words) is confidently English, so the TTS switches back at once."""
    t = strip_fillers(text).lower()
    words = _W.findall(t)
    if not words:
        return None, False
    score = {k: sum(1 for w in words if w in s) for k, s in _STOP.items()}
    chars = {k: sum(t.count(c) for c in cs) for k, cs in _CHARS.items()}
    if "ç" in t:
        chars["fr"] += 1; chars["pt"] += 1
    en = score["en"]
    foreign = {k: score[k] + 2 * chars[k] for k in _CHARS}
    best = max(foreign, key=foreign.get)
    fb = foreign[best]
    others = sorted(foreign.values(), reverse=True)[1]
    if fb > others and (chars[best] > 0 or (score[best] >= 2 and fb > en)):
        return best, True
    if fb == 0 or (en >= 2 and en > fb):
        if len(words) >= 2 or en >= 1:
            return "en", True
    return None, False

_LANG_NAMES = {
    "en": "english|inglés|ingles|anglais|englisch|inglês",
    "es": "spanish|español|espanol|espagnol|spanisch|espanhol",
    "fr": "french|français|francais|französisch|frances|francês",
    "de": "german|deutsch|alemán|aleman|allemand|alemão",
    "pt": "portuguese|português|portugues|portugais|portugiesisch",
}
_LANG_ALIASES = {name: lang for lang, names in _LANG_NAMES.items() for name in names.split("|")}
_LANG_PATTERN = "|".join(_LANG_ALIASES)
_SWITCH = re.compile(
    r"(?:(?:please|bitte)\s+)?(?:(?:can|could|would) you\s+)?"
    r"(?:speak|talk|reply|respond|answer|continue|switch|change|let['’]s (?:speak|talk)|"
    r"habla|hablemos|parle|parlez|sprich|spreche|responde|fale|fala)"
    r"\s+(?:(?:to|in|en|em|auf)\s+)?(?P<language>" + _LANG_PATTERN + r")"
    r"(?:\s+(?:please|por favor|bitte|s['’]il te plaît|s['’]il vous plaît))?",
    re.I,
)
_SHORT_SWITCH = re.compile(r"(?P<language>" + _LANG_PATTERN + r")\s+(?:please|por favor|bitte)", re.I)
_SOURCES = re.compile(r"(?im)(?:^|\n|(?<=[.!?])\s+)[ \t#*_-]*(?:sources?|references|citations)\s*[*_]*\s*[:：]")
_URL = re.compile(r"(?i)(?:\b(?:https?|ftp)://|\bwww\.)[^\s<>]*|\b(?:[a-z0-9-]+\.)+[a-z]{2,63}(?:[/?:#][^\s<>]*)?")
_CITATION = re.compile(r"\[\s*\^?\d+(?:\s*[,;–-]\s*\d+)*\s*\]|【[^】]*】|cite.*?")
_PARTIAL = re.compile(r"\[\s*\^?\d*(?:\s*[,;–-]\s*\d*)*\s*$|(?:https?|ftp):?/?/?$|\bwww\.$", re.I)
_LINK = re.compile(r"\[([^\]\n]*)\]\((?:https?://|www\.)[^\s)]*\)", re.I)
_REFERENCE_LINE = re.compile(r"(?m)^\s*(?:\[\d+\]|\d+[\].)])[^\n]*(?:https?://|www\.)[^\n]*")
_ORPHAN_MARKER = re.compile(r"(?m)^\s*\d+\]")


def requested_language(text):
    """Only a direct, complete child command can change conversation language."""
    if not isinstance(text, str):
        return None
    # The ASR ingress may wrap the first voiceprint-attributed utterance.
    if text.strip().startswith("{"):
        try:
            message = json.loads(text)
            if isinstance(message, dict) and "speaker" in message and isinstance(message.get("content"), str):
                text = message["content"]
        except ValueError:
            return None
    text = text.strip().rstrip(".!?。！？").strip()
    match = _SWITCH.fullmatch(text) or _SHORT_SWITCH.fullmatch(text)
    return _LANG_ALIASES[match["language"].lower()] if match else None


def mask_speech_metadata(text):
    """Length-preserving mask: raw streaming offsets remain valid across chunks."""
    text = text or ""
    sources = _SOURCES.search(text)
    if sources:
        text = text[:sources.start()] + " " * (len(text) - sources.start())
    text = _REFERENCE_LINE.sub(lambda m: " " * len(m[0]), text)
    # Keep descriptive link labels, never numeric markers or URL-shaped labels.
    text = _LINK.sub(lambda m: m[1] + " " * (len(m[0]) - len(m[1])) if not m[1].strip().isdigit() else " " * len(m[0]), text)
    for pattern in (_CITATION, _URL, _PARTIAL, _ORPHAN_MARKER):
        text = pattern.sub(lambda m: " " * len(m[0]), text)
    return text


def filter_spoken_text(text):
    text = mask_speech_metadata(text)
    text = re.sub(r"[([]\s*[)\]]", " ", text)
    text = re.sub(r"\s+([.,!?;:])", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text if any(c.isalnum() for c in text) else ""


class TTSProvider(OpenAITTSProvider):
    def __init__(self, config, delete_audio_file):
        super().__init__(config, delete_audio_file)
        self.lang_urls = dict(config.get("lang_urls") or {})
        self.lang_urls.setdefault("en", self.api_url)
        self.lang_voices = dict(config.get("lang_voices") or {})
        self.fallback_url = config.get("fallback_url") or ""
        self.default_lang = config.get("default_lang", "en")
        self.session_lang = self.default_lang
        self.session_voice = self.lang_voices.get(self.session_lang, self.voice)
        self._turn_choices = {}
        self.last_used = None
        logger.bind(tag=TAG).info(
            f"PhononML ready: conversation-locked {self.session_lang}/{self.session_voice}; citation filter on; no cross-voice fallback")

    def begin_turn(self, user_text, sentence_id):
        lang = requested_language(user_text)
        if lang in self.lang_urls:
            self.session_lang = lang
            self.session_voice = self.lang_voices.get(lang, self.voice)
        self._turn_choices[sentence_id] = (self.session_lang, self.session_voice)
        if len(self._turn_choices) > 8:
            del self._turn_choices[next(iter(self._turn_choices))]
        return self.session_lang

    def _selection(self):
        return self._turn_choices.get(getattr(self, "current_sentence_id", None), (self.session_lang, self.session_voice))

    def pick_lang(self, text):
        return self._selection()[0]

    def _get_segment_text(self):
        original = self.tts_text_buff
        self.tts_text_buff = [mask_speech_metadata("".join(original))]
        try:
            return super()._get_segment_text()
        finally:
            self.tts_text_buff = original

    def _process_remaining_text_stream(self, opus_handler=None):
        original = self.tts_text_buff
        self.tts_text_buff = [mask_speech_metadata("".join(original))]
        try:
            return super()._process_remaining_text_stream(opus_handler)
        finally:
            self.tts_text_buff = original

    def to_tts_stream(self, text, opus_handler=None):
        text = filter_spoken_text(text)
        if text:
            return super().to_tts_stream(text, opus_handler)

    def to_tts(self, text):
        text = filter_spoken_text(text)
        if text:
            return super().to_tts(text)

    def _post(self, url, data, headers):
        return requests.post(url, json=data, headers=headers, timeout=self.tts_timeout)

    async def text_to_speak(self, text, output_file):
        lang, voice = self._selection()
        spoken = filter_spoken_text(text)
        if not spoken:
            return None
        if lang == "en":
            for rx, rep in SPOKEN_FIXES_EN:
                spoken = rx.sub(rep, spoken)
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        data = {"model": self.model, "input": spoken, "voice": voice,
                "response_format": self.audio_file_type, "speed": self.speed}
        tries = [(lang, self.lang_urls.get(lang))]

        last_err = None
        self.last_used = None
        for which, url in tries:
            if not url:
                continue

            try:
                r = self._post(url, data, headers)
                if r.status_code == 200:
                    self.last_used = which
                    logger.bind(tag=TAG).info(f"PhononML {lang} via {which}: {len(r.content)} bytes")

                    if output_file:
                        with open(output_file, "wb") as f:
                            f.write(r.content)
                        return None
                    return r.content
                last_err = f"{which} HTTP {r.status_code}"
            except Exception as e:
                last_err = f"{which} {type(e).__name__}"
        raise Exception(f"PhononML TTS failed: {last_err}")
