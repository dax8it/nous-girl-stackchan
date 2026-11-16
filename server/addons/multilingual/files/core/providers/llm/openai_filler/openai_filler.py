"""openai_filler: the stock openai LLM provider plus a spoken filler when Nous-Girl goes quiet.

Hermes (api_server on :8650) streams text only once the model writes its answer; during tool
calls (web search, vision, memory, skills) nothing is spoken. This provider reads the same SSE
stream itself and yields ONE short, calm filler ("Hang on. Let me check on that.") only in dead
time: when no answer text has arrived after `filler_after_s` (default 2.0 s). A Hermes tool start
(event: hermes.tool.progress, status running) does not speak by itself any more (2026-10-24 18:4x);
it only picks the matching line (search / vision / memory / general) for when the 2.0 s pass.
If the answer starts sooner, no filler is said. Never more than one per turn, never the same one
twice in a row. Spoken in the connection's pinned language (en/es/fr/de/pt, default
English), never guessed from words in a transcript. The filler becomes part of the reply text xiaozhi logs, like any spoken words.
"""
import json, queue, random, re, threading, time
import httpx
from config.logger import setup_logging
from core.providers.llm.openai.openai import LLMProvider as OpenAIProvider

TAG = __name__
logger = setup_logging()

# Filler text follows the pinned turn language, including the turn the child switches.
FILLERS = {
    "en": {"search": ["Hang on. Let me check on that.", "Give me a minute while I look that up.", "One sec. I am looking that up."],
           "vision": ["Hang on. Let me take a look at that.", "Give me a second so I can take a look.", "One sec. I am looking at it now."],
           "memory": ["Give me a second to remember.", "Hang on. Let me try to remember that.", "One sec. I am trying to remember that."],
           "general": ["Hang on. Let me think about that.", "Give me a minute to think about that.", "One sec. Let me check on that."]},
    "es": {"search": ["Espera un momento. Lo estoy buscando.", "Dame un minuto mientras lo busco.", "Un segundo. Lo busco y te digo."],
           "vision": ["Espera un momento. Ya lo miro y te digo.", "Dame un segundo para mirarlo.", "Un momento. Déjame mirarlo y te digo."],
           "memory": ["Dame un segundo para recordarlo.", "Espera un momento que lo recuerdo.", "Un momento. Lo pienso y te digo."],
           "general": ["Espera un momento. Lo estoy pensando.", "Dame un minuto para pensarlo.", "Un momento. Lo reviso y te digo."]},
    "fr": {"search": ["Attends un peu. Je regarde ça.", "Donne-moi une minute pour chercher ça.", "Une seconde. Je cherche ça."],
           "vision": ["Attends un peu. Je vais regarder ça.", "Donne-moi une seconde pour regarder.", "Un instant. Je jette un coup d'oeil."],
           "memory": ["Donne-moi une seconde pour me souvenir.", "Attends un peu. Je cherche dans ma tête.", "Un instant. Je cherche dans ma mémoire."],
           "general": ["Attends un peu. Je réfléchis à ça.", "Donne-moi une minute pour réfléchir.", "Un instant. Je vais vérifier ça."]},
    "de": {"search": ["Einen Moment. Ich schaue das kurz nach.", "Gib mir eine Minute. Ich schaue das nach.", "Warte kurz. Ich suche das für dich heraus."],
           "vision": ["Einen Moment. Ich schaue mir das kurz an.", "Gib mir eine Sekunde. Ich schaue mir das an.", "Warte kurz. Ich sehe mir das an."],
           "memory": ["Gib mir eine Sekunde. Ich muss mich erinnern.", "Einen Moment. Das fällt mir gleich ein.", "Warte kurz. Ich versuche mich zu erinnern."],
           "general": ["Einen Moment. Ich denke kurz darüber nach.", "Gib mir eine Minute zum Überlegen.", "Warte kurz. Das muss ich mir überlegen."]},
    "pt": {"search": ["Espera um pouquinho. Eu já procuro isso para você.", "Me dá um minuto enquanto eu procuro.", "Só um segundo. Estou procurando isso."],
           "vision": ["Espera um pouquinho. Vou dar uma olhada.", "Só um segundo. Eu vou olhar com calma.", "Só um momento. Deixa eu ver."],
           "memory": ["Só um segundo que eu já lembro.", "Espera um pouquinho. Estou tentando lembrar.", "Só um momento. Deixa eu pensar."],
           "general": ["Espera um pouquinho. Eu estou pensando nisso.", "Só um minuto. Eu vou pensar com calma.", "Só um momento. Eu vou verificar isso para você."]},
}
# Calm "wait a moment" lines: no ooh/hmm/oh, no commas (xiaozhi splits a first
# sentence at commas, which made "Ooh" its own clip), plain ASCII punctuation, ending in a period.
# "." is not a xiaozhi split point, so FLUSH (an ideographic full stop) is appended when yielding: it makes
# the TTS speak the filler at once, and is stripped from both the TTS input and her screen text.
FLUSH = "\u3002"


try:  # same detector her multilingual TTS uses (live in the container since 2026-10-24 17:11)
    from core.providers.tts.phonon_ml import detect as _tts_detect
except Exception:  # offline tests / older image
    _tts_detect = None

# Light language guess from the child's latest transcript (the ASR returns text only).
_WORDS = {
    "es": "el los las una que qué es en por para con sí cómo como cuál dónde quién cuántos puedes dime busca juego jugar hola gracias mi tu yo está son hay muy porque",
    "fr": "le la les un une des et est en que qui quoi de du pour avec pas oui comment où quel quelle peux dis bonjour merci je tu il elle c'est est-ce on",
    "de": "der das ein eine und ist nicht ich du wie wo wer warum kannst mir bitte hallo danke ja nein mit für auf zu sie es",
    "pt": "os uma que é em para com não sim como onde quem você pode diga olá obrigado obrigada eu tu está são muito porque",
    "en": "the a an and is are what who where how why can you me please hi hello thanks yes no i it do does my your to of in on",
}
_WORDS = {k: set(v.split()) for k, v in _WORDS.items()}
_CHARS = {"es": "ñ¿¡áíóú", "fr": "çèêëàâîïôûœ", "de": "äöüß", "pt": "ãõçâêôá"}


def detect_lang(text):
    if _tts_detect is not None:
        lang, confident = _tts_detect(text)
        if confident and lang in FILLERS:
            return lang
        return "en"  # unsure -> English (2026-11-01 "um" fix)
    t = re.sub(r"\b(?:u+m+|u+h+|e+r+m*|h+m+|m+h*m+|a+h+|o+h+)\b", " ", (text or "").lower())
    words = [w.strip(".,!?¿¡;:\"'()") for w in t.split()]
    score = {k: sum(w in v for w in words) for k, v in _WORDS.items()}
    for k, chars in _CHARS.items():
        score[k] += 2 * sum(t.count(c) for c in chars)
    best = max(score, key=score.get)
    if score[best] < 2 and not any(c in t for c in _CHARS[best]) or score[best] <= score["en"]:
        return "en"
    return best


def _last_user_text(dialogue):
    for m in reversed(dialogue or []):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(x.get("text", "") for x in c if isinstance(x, dict))
            return c or ""
    return ""


TOOL_KIND = (("search", ("web_search", "web_extract", "web", "browser")),
             ("vision", ("vision", "camera", "photo", "image", "look")),
             ("memory", ("memory", "session_search", "recall")))
SKIP_TOOLS = ("robot_face", "robot_lights", "robot_look", "robot_dance", "skills_list", "skill_view", "todo")


def _kind(tool):
    t = (tool or "").lower()
    for kind, keys in TOOL_KIND:
        if any(k in t for k in keys):
            return kind
    return "general"


class LLMProvider(OpenAIProvider):
    _last = None

    def __init__(self, config):
        super().__init__(config)
        self.filler_after_s = float(config.get("filler_after_s", 2.0))
        self.filler_enabled = str(config.get("filler_enabled", True)).lower() != "false"

    def _pick(self, kind, lang="en"):
        pool = FILLERS.get(lang, FILLERS["en"])[kind]
        options = [f for f in pool if f != LLMProvider._last] or pool
        LLMProvider._last = random.choice(options)
        return LLMProvider._last

    def _reader(self, dialogue, q, stop):
        body = {"model": self.model_name, "messages": dialogue, "stream": True}
        if getattr(self, "temperature", None) is not None:
            body["temperature"] = self.temperature
        if getattr(self, "max_tokens", None) is not None:
            body["max_tokens"] = self.max_tokens
        url = self.base_url.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        try:
            with httpx.stream("POST", url, json=body, headers=headers, timeout=httpx.Timeout(300, connect=10)) as r:
                r.raise_for_status()
                event = None
                for line in r.iter_lines():
                    if stop.is_set():
                        break
                    if line.startswith("event:"):
                        event = line[6:].strip(); continue
                    if not line.startswith("data:"):
                        if not line:
                            event = None
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        j = json.loads(data)
                    except ValueError:
                        continue
                    if event == "hermes.tool.progress":
                        if j.get("status") == "running":
                            q.put(("tool", j.get("tool") or ""))
                        continue
                    if event:
                        continue
                    ch = (j.get("choices") or [{}])[0]
                    c = (ch.get("delta") or {}).get("content")
                    if c:
                        q.put(("text", c))
        except Exception as e:  # surfaced to the caller like the stock provider would
            q.put(("error", e))
        finally:
            q.put(("end", None))

    def response(self, session_id, dialogue, **kwargs):
        lang = kwargs.pop("speech_language", "en")
        if lang not in FILLERS:
            lang = "en"
        dialogue = self.normalize_dialogue(dialogue)
        language = {"en": "English", "es": "Spanish", "fr": "French", "de": "German", "pt": "Portuguese"}[lang]
        dialogue = list(dialogue) + [{"role": "system", "content": f"The conversation language is {language}. Keep this language for the whole reply; the voice controller changes it only on an explicit child request. Speak no citation markers, source lists or URLs. Stay kind and kid-safe."}]
        if not self.filler_enabled:
            yield from super().response(session_id, dialogue, **kwargs); return
        q, stop = queue.Queue(), threading.Event()
        threading.Thread(target=self._reader, args=(dialogue, q, stop), daemon=True).start()

        t0 = time.monotonic(); got_text = False; filler_done = False; thinking = False; tool = None
        try:
            while True:
                timeout = None
                if not got_text and not filler_done:
                    timeout = max(0.05, self.filler_after_s - (time.monotonic() - t0))
                try:
                    kind, val = q.get(timeout=timeout)
                except queue.Empty:
                    filler_done = True
                    f = self._pick(_kind(tool) if tool else "general", lang)
                    why = f"tool {tool}" if tool else "no tool"
                    logger.bind(tag=TAG).info(f"filler [{lang}] (no text after {self.filler_after_s}s, {why}): {f}")
                    yield f + FLUSH + " "
                    continue
                if kind == "end":
                    return
                if kind == "error":
                    raise val
                if kind == "tool":
                    # Don't speak yet: remember what she is doing, so the dead-time filler matches it.
                    if not got_text and not filler_done and not any(s in val for s in SKIP_TOOLS):
                        tool = val
                    continue
                text = val
                if "<think>" in text:
                    thinking = True; text = text.split("<think>")[0]
                if "</think>" in text:
                    thinking = False; text = text.split("</think>")[-1]
                if thinking or not text:
                    continue
                if not got_text:
                    text = text.lstrip()
                    if not text:
                        continue
                got_text = True
                yield text
        finally:
            stop.set()
