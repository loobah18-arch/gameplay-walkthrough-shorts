"""
Writes the top-of-screen hook from what is actually said and shown in the clip.

1. LLM (free GitHub Models via the workflow's GITHUB_TOKEN, or Groq when GROQ_API_KEY is set)
   reads the clip's transcript and writes a short curiosity-gap question.
2. Fallback: themed templates picked from the transcript's words and the clip type.
Never repeats a hook already in question_history.json.
"""
import json
import os
import random
import re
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


def _clean(hook: str) -> str:
    hook = re.sub(r"[\"“”#]", "", hook or "").strip().upper()
    hook = re.sub(r"[^A-Z0-9 ?!.,:'\-]", "", hook)
    return re.sub(r"\s+", " ", hook).strip()


def _valid(hook: str, history: set) -> bool:
    words = hook.split()
    return 3 <= len(words) <= 9 and len(hook) <= 52 and hook not in history


def _chat(messages: list) -> Optional[str]:
    """OpenAI-compatible chat call: Groq if keyed, else GitHub Models with GITHUB_TOKEN."""
    groq = os.environ.get("GROQ_API_KEY", "").strip()
    gh = os.environ.get("GITHUB_TOKEN", "").strip()
    if groq:
        url, key = "https://api.groq.com/openai/v1/chat/completions", groq
        model = os.environ.get("HOOK_MODEL", "llama-3.3-70b-versatile")
    elif gh:
        url, key = "https://models.github.ai/inference/chat/completions", gh
        model = os.environ.get("HOOK_MODEL", "openai/gpt-4o-mini")
    else:
        return None
    body = json.dumps({"model": model, "messages": messages, "temperature": 0.9, "max_tokens": 60}).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": "gw-shorts",
    })
    with urllib.request.urlopen(req, timeout=25) as r:
        data = json.loads(r.read().decode())
    return data["choices"][0]["message"]["content"]


def llm_hook(game: str, scene: str, transcript: str, clip_class: str, history: set) -> Optional[str]:
    avoid = list(history)[-15:]
    user = (
        f"Game: {game}\nScene: {scene}\nClip type: {clip_class}\n"
        f"Transcript of the 55-second clip:\n{transcript[:1500]}\n\n"
        f"Hooks already used (don't repeat or paraphrase): {avoid}"
    )
    for _ in range(2):
        try:
            out = _chat([{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}])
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


def template_hook(transcript: str, clip_class: str, history: set) -> Optional[str]:
    low = (transcript or "").lower()
    pools: List[List[str]] = [opts for pat, opts in THEMES if re.search(pat, low)]
    if clip_class == "action":
        pools.insert(0, ACTION)
    pools.append(GENERIC)
    for pool in pools:
        fresh = [h for h in pool if h not in history]
        if fresh:
            return random.choice(fresh)
    return None


def write_hook(game: str, scene: str, transcript: str, clip_class: str = "normal",
               qm: Optional[QuestionManager] = None, record: bool = True) -> Optional[str]:
    qm = qm or QuestionManager()
    history = set(qm.load_history())
    hook = None
    if (transcript or "").strip():
        hook = llm_hook(game, scene, transcript, clip_class, history)
        if hook:
            print(f"🧠 LLM hook: {hook}")
    if not hook:
        hook = template_hook(transcript, clip_class, history)
        if hook:
            print(f"🪝 Template hook: {hook}")
    if hook and record:
        qm.record_question(hook)
    return hook
