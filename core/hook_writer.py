"""
Writes the top-of-screen hook from what is actually said and shown in the clip.

1. LLM (Groq, free key in the GROQ_API_KEY secret)
   reads the clip's transcript and writes a short curiosity-gap question.
2. Fallback: themed templates picked from the transcript's words and the clip type.
Never repeats a hook already in question_history.json.
"""
import json
import os
import random
import re
import urllib.error
import urllib.request
from typing import List, Optional

from core.question_manager import QuestionManager

SYSTEM_PROMPT = """You write the on-screen hook for a YouTube Short that shows one video game cutscene.
The hook sits above the video for the whole Short. Its only job: make a scrolling viewer stop and watch to the end, then comment.

Rules:
- 3 to 8 words, ALL CAPS, max 48 characters.
- About THIS scene: use what is said in the transcript (names, the threat, the choice, the joke).
- Prefer a direct question to the viewer ("WOULD YOU...", "WHO...", "WHAT WOULD YOU...") or a curiosity gap ("WAIT FOR HIS ANSWER...").
- Create tension or a debate; do not spoil how the scene ends.
- No emojis, no hashtags, no quotes, no game title, no made-up statistics, no clickbait lies.
- Not generic: avoid "MAKE THE RIGHT CHOICE", "COULD ANYONE SURVIVE", "COLDEST MOMENT".

Reply with JSON only: {"hook": "..."}"""

STATEMENT_PROMPT = """You write the on-screen hook for a YouTube Short that shows one video game moment.
The hook sits at the top for the whole Short. Its only job: make a scrolling viewer stop and watch to the end.

Rules:
- 4 to 9 words, ALL CAPS, max 48 characters.
- A bold statement or warning about THIS scene, like "NEVER SAVE NICOLE DURING THE HEIST" or "THIS CHOICE COSTS YOU EVERYTHING".
- Use what is said in the transcript (names, the threat, the choice).
- Create tension; do not spoil how the scene ends. No question mark.
- No emojis, no hashtags, no quotes, no game title, no made-up statistics, no clickbait lies.
- Not generic: avoid "WATCH THIS", "INSANE MOMENT", "CRAZY GAMEPLAY".

Reply with JSON only: {"hook": "..."}"""

STOP = {"THE", "A", "AN", "IN", "OF", "TO", "AND"}

THEMES = [
    (r"\b(gun|shoot|shot|trigger|kill|killed|dead|die|weapon|bullet)\b", [
        "WOULD YOU HAVE PULLED THE TRIGGER?",
        "WHO DO YOU THINK SURVIVES THIS?",
        "ONE SHOT DECIDES EVERYTHING HERE",
        "SHOOT OR SPARE: WHAT'S YOUR CALL?",
    ]),
    (r"\b(trust|lie|lied|liar|betray|betrayed|promise|traitor)\b", [
        "WOULD YOU TRUST HIM AFTER THIS?",
        "WHO IS LYING IN THIS SCENE?",
        "COULD YOU FORGIVE THIS BETRAYAL?",
    ]),
    (r"\b(surrender|choose|choice|decide|decision|either|or else)\b", [
        "WHAT WOULD YOU CHOOSE HERE?",
        "THERE'S NO GOOD OPTION. YOUR PICK?",
        "FIGHT OR SURRENDER: WHAT WOULD YOU DO?",
    ]),
    (r"\b(love|sorry|goodbye|miss you|forgive|please|daughter|son|father|mother|dad|mom)\b", [
        "TRY NOT TO FEEL ANYTHING HERE",
        "THIS SCENE HITS DIFFERENT...",
        "WAIT FOR WHAT SHE SAYS NEXT...",
    ]),
    (r"\b(run|hurry|go go|move|escape|chase|faster|get out)\b", [
        "WOULD YOU HAVE MADE IT OUT?",
        "CAN THEY ESCAPE IN TIME?",
        "HOW LONG WOULD YOU LAST HERE?",
    ]),
    (r"\b(haha|joke|funny|stupid|idiot|seriously|really\?)\b", [
        "HE DID NOT JUST SAY THAT...",
        "WAIT FOR HIS REPLY...",
        "BEST LINE IN THE WHOLE GAME?",
    ]),
]
ACTION = ["WHO WINS THIS FIGHT?", "COULD YOU SURVIVE THIS?", "THE MOST INTENSE MINUTE OF THE GAME?"]
GENERIC = ["WAIT FOR THE LAST LINE...", "WHAT WOULD YOU DO HERE?", "WATCH HOW THIS ENDS...", "WHO WAS RIGHT HERE?"]
STATEMENTS = [
    "THIS IS WHERE IT GOES WRONG",
    "NEVER TRUST THIS GUY",
    "ONE WRONG MOVE AND IT'S OVER",
    "YOU WOULD NOT SURVIVE THIS",
    "WATCH WHAT HAPPENS NEXT",
    "THIS DECISION CHANGES EVERYTHING",
]


def _clean(hook: str) -> str:
    hook = re.sub(r"[\"“”#]", "", hook or "").strip().upper()
    hook = re.sub(r"[^A-Z0-9 ?!.,:'\-]", "", hook)
    return re.sub(r"\s+", " ", hook).strip()


def _valid(hook: str, history: set) -> bool:
    words = hook.split()
    return 3 <= len(words) <= 9 and len(hook) <= 52 and hook not in history


def _post(url: str, key: str, model: str, messages: list) -> str:
    body = json.dumps({"model": model, "messages": messages, "temperature": 0.9, "max_tokens": 60}).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json",
        "Accept": "application/json", "User-Agent": "gw-shorts",
    })
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{url} HTTP {e.code}: {e.read()[:200]!r}")
    try:
        return json.loads(raw)["choices"][0]["message"]["content"]
    except Exception:
        raise RuntimeError(f"{url} bad body: {raw[:200]!r}")


def _chat(messages: list) -> Optional[str]:
    """OpenAI-compatible chat via Groq (free key in GROQ_API_KEY). GitHub Models was retired in July 2026."""
    routes = []
    groq = os.environ.get("GROQ_API_KEY", "").strip()
    if groq:
        routes.append(("https://api.groq.com/openai/v1/chat/completions", groq, os.environ.get("HOOK_MODEL", "llama-3.3-70b-versatile")))
    last = None
    for url, key, model in routes:
        try:
            return _post(url, key, model, messages)
        except Exception as exc:
            last = exc
            print(f"⚠️ hook LLM route failed: {exc}")
    if last:
        raise last
    return None


def llm_hook(game: str, scene: str, transcript: str, clip_class: str, history: set,
             style: str = "question") -> Optional[str]:
    avoid = list(history)[-15:]
    user = (
        f"Game: {game}\nScene: {scene}\nClip type: {clip_class}\n"
        f"Transcript of the 55-second clip:\n{transcript[:1500]}\n\n"
        f"Hooks already used (don't repeat or paraphrase): {avoid}"
    )
    system = STATEMENT_PROMPT if style == "statement" else SYSTEM_PROMPT
    for _ in range(2):
        try:
            out = _chat([{"role": "system", "content": system}, {"role": "user", "content": user}])
        except Exception as exc:
            print(f"⚠️ LLM hook unavailable ({exc}); using templates.")
            return None
        if not out:
            return None
        m = re.search(r"\{.*\}", out, re.S)
        try:
            hook = _clean(json.loads(m.group(0))["hook"]) if m else _clean(out)
        except Exception:
            hook = _clean(out)
        if _valid(hook, history):
            return hook
    return None


def template_hook(transcript: str, clip_class: str, history: set,
                  style: str = "question") -> Optional[str]:
    low = (transcript or "").lower()
    if style == "statement":
        pools: List[List[str]] = [STATEMENTS]
    else:
        pools = [opts for pat, opts in THEMES if re.search(pat, low)]
        if clip_class == "action":
            pools.insert(0, ACTION)
        pools.append(GENERIC)
    for pool in pools:
        fresh = [h for h in pool if h not in history]
        if fresh:
            return random.choice(fresh)
    return None


def write_hook(game: str, scene: str, transcript: str, clip_class: str = "normal",
               qm: Optional[QuestionManager] = None, record: bool = True,
               style: str = "question") -> Optional[str]:
    qm = qm or QuestionManager()
    history = set(qm.load_history())
    hook = None
    if (transcript or "").strip():
        hook = llm_hook(game, scene, transcript, clip_class, history, style=style)
        if hook:
            print(f"🧠 LLM hook: {hook}")
    if not hook:
        hook = template_hook(transcript, clip_class, history, style=style)
        if hook:
            print(f"🪝 Template hook: {hook}")
    if hook and record:
        qm.record_question(hook)
    return hook
