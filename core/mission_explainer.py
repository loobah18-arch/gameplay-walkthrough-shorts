"""
Mission explainer builder (GTA reference format).

Unlike the cutscene pipeline and the fast-cut montage, this mode explains
ONE mission: an auto-detected mission window is narrated by a human-sounding
Edge TTS voice, the picture shows only scenes from that mission cut to the
narration beats, main-style karaoke captions follow the spoken words, and the mix is
voice over quiet original game audio. No extra background music is added.

shortcut: mission boundaries are detected by scene-cut density ( densest
~75s span ); upgrade to objective/chapter detection when windows misfire.
Word timings inside a sentence are char-proportional between Edge TTS
sentence boundaries (word-boundary events are not emitted by this version).
"""
import asyncio
import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
from typing import List, Optional, Sequence, Tuple

from core.gameplay_montage import black_spans, probe_duration, scene_times
from core.subtitle_builder import SubtitleBuilder
from core.video_renderer import VideoRenderer

EXPLAINER_PROMPT = """You write a short spoken explanation of one video game mission for a YouTube Short.
The narration plays over gameplay scenes from that mission only.

Rules:
- 90 to 120 words, simple spoken sentences, one idea per sentence.
- Start with a bold claim about the mission, like "Never save Nicole during the heist."
- Walk through what happens in order: the goal, the preparation, the danger, the choice, the outcome.
- Use names and details from the transcript when given. Do not invent facts not in the transcript.
- No questions to the viewer, no hashtags, no emojis, no game title in the first sentence.
- Sound like a person telling a friend, not an AI essay (humanizer rules):
  plain familiar words, contractions, varied sentence lengths, one short punch sentence max.
  No staged openers ("in this video", "let's dive in", "did you know"), no stock words
  (delve, tapestry, furthermore, moreover, seamless, thrilled, game-changer, fascinating),
  no not-X-but-Y contrasts, no forced lists of three, no sales talk.

Reply with JSON only: {"script": "..."}"""


def detect_mission_window(duration: float, cuts: Sequence[float], target: float = 75.0) -> Tuple[float, float]:
    """Pick the densest ~target-second span by scene-cut count (whole file if short)."""
    duration = max(0.0, float(duration))
    if duration <= 95.0:
        return (0.0, round(duration, 2))
    best_start, best_count = 0.0, -1
    starts = [0.0] + [c for c in cuts if 0.0 < c < duration]
    for s in starts:
        end = min(duration, s + target)
        count = sum(1 for c in cuts if s <= c < end)
        if count > best_count:
            best_start, best_count = s, count
    start = max(0.0, best_start - 3.0)
    return (round(start, 2), round(min(duration, start + target), 2))


def group_words(words: List[dict]) -> List[List[dict]]:
    """Group timed words into narration cues (same rules as the GTA ASS builder)."""
    cues: List[List[dict]] = []
    cur: List[dict] = []
    for w in words:
        if cur and (
            sum(len(x["w"]) for x in cur) + len(cur) + len(w["w"]) > 30
            or w["s"] - cur[-1]["e"] > 0.6
            or w["e"] - cur[0]["s"] > 2.8
        ):
            cues.append(cur)
            cur = []
        cur.append(w)
    if cur:
        cues.append(cur)
    return cues


def words_from_sentences(sentences: Sequence[Tuple[str, float, float]]) -> List[dict]:
    """(text, start_s, duration_s) per sentence -> timed words, char-proportional."""
    words = []
    for text, start, dur in sentences:
        toks = text.split()
        if not toks:
            continue
        total_chars = max(1, len(text))
        pos = 0
        for tok in toks:
            idx = text.find(tok, pos)
            rel = (idx if idx >= 0 else pos) / total_chars
            nxt = min(1.0, rel + (len(tok) + 1) / total_chars)
            words.append({
                "w": tok.strip(".,?!\"':;").upper(),
                "s": round(start + rel * dur, 2),
                "e": round(start + nxt * dur, 2),
            })
            pos = idx + len(tok) if idx >= 0 else pos + len(tok)
    return [w for w in words if w["w"]]


def edge_narrate(text: str, voice: str, mp3_path: str) -> List[dict]:
    """Edge TTS: writes mp3, returns timed words from sentence boundaries."""
    import edge_tts

    sentences: List[Tuple[str, float, float]] = []

    async def _run():
        comm = edge_tts.Communicate(text, voice)
        with open(mp3_path, "wb") as f:
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    f.write(chunk["data"])
                elif chunk["type"] == "SentenceBoundary":
                    off = int(chunk["offset"]) / 10_000_000
                    dur = int(chunk["duration"]) / 10_000_000
                    sentences.append((chunk["text"].strip(), off, dur))

    asyncio.run(_run())
    if not sentences:
        raise RuntimeError("Edge TTS returned no sentence boundaries (network?)")
    return words_from_sentences(sentences)


def _piper_paths() -> Tuple[str, str, str]:
    base = os.path.join(os.environ.get("TMPDIR", ""), "piper")
    piper_dir = os.environ.get("PIPER_DIR", os.path.join(base, "piper"))
    model = os.environ.get("PIPER_MODEL", os.path.join(base, "en_US-lessac-medium.onnx"))
    loader = os.path.join(os.environ.get("PREFIX", ""), "glibc/lib/ld-linux-aarch64.so.1")
    return piper_dir, model, loader


def piper_available() -> bool:
    piper_dir, model, loader = _piper_paths()
    return bool(loader and os.path.isfile(loader)
                and os.path.isfile(os.path.join(piper_dir, "piper"))
                and os.path.isfile(model))


def piper_narrate(text: str, wav_path: str, length_scale: float = 1.08, pause: float = 0.25) -> List[dict]:
    """Piper neural voice, sentence by sentence (exact timings).

    Voices are downloaded once to $TMPDIR/piper (binary + en_US-lessac-medium
    model); the binary runs via the Termux glibc loader.
    """
    piper_dir, model, loader = _piper_paths()
    if not piper_available():
        raise RuntimeError("Piper not installed (see piper_narrate docstring paths)")
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = piper_dir + os.pathsep + env.get("LD_LIBRARY_PATH", "")
    env["ESPEAK_DATA_PATH"] = os.path.join(piper_dir, "espeak-ng-data")
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]
    workdir = os.path.dirname(os.path.abspath(wav_path))
    parts: List[str] = []
    timed: List[Tuple[str, float, float]] = []
    offset = 0.0
    silence = os.path.join(workdir, "pause.wav")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"anullsrc=r=22050:cl=mono",
         "-t", str(pause), silence],
        check=True,
    )
    for i, sent in enumerate(sentences):
        part = os.path.join(workdir, f"sent_{i:02d}.wav")
        subprocess.run(
            [loader, os.path.join(piper_dir, "piper"), "--model", model,
             "--length-scale", str(length_scale), "--output_file", part],
            input=(sent + "\n").encode(), env=env, check=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        dur = probe_duration(part)
        timed.append((sent, offset, dur))
        parts.append(part)
        offset += dur
        if i < len(sentences) - 1:
            parts.append(silence)
            offset += pause
    list_path = os.path.join(workdir, "narr_parts.txt")
    with open(list_path, "w", encoding="utf-8") as f:
        for part in parts:
            f.write(f"file '{part.replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", list_path,
         "-c:a", "pcm_s16le", "-ar", "22050", "-ac", "1", wav_path],
        check=True,
    )
    return words_from_sentences(timed)


def _load_env_file(path: str) -> None:
    """Load KEY=VALUE lines into os.environ without overwriting (values never logged)."""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except OSError:
        pass


def elevenlabs_available() -> bool:
    _load_env_file(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
    return bool(os.environ.get("ELEVENLABS_API_KEY") and os.environ.get("ELEVENLABS_VOICE_ID"))


def words_from_alignment(alignment: dict) -> List[dict]:
    """ElevenLabs character alignment -> timed words (tags stripped), as in-this-town words.py."""
    chars = alignment.get("characters", [])
    starts = alignment.get("character_start_times_seconds", [])
    ends = alignment.get("character_end_times_seconds", [])
    words: List[dict] = []
    cur: Optional[dict] = None
    intag = False
    for c, s, e in zip(chars, starts, ends):
        if c == "[":
            intag = True
            continue
        if c == "]":
            intag = False
            continue
        if intag:
            continue
        if c.isspace():
            if cur:
                words.append(cur)
                cur = None
            continue
        if cur is None:
            cur = {"w": c, "s": float(s), "e": float(e)}
        else:
            cur["w"] += c
            cur["e"] = float(e)
    if cur:
        words.append(cur)
    return [w for w in words if w["w"].strip(".,?!\"':;")]


def elevenlabs_narrate(text: str, mp3_path: str, model: str = "eleven_v3") -> List[dict]:
    """One ElevenLabs take with timestamps (same settings as in-this-town gen_take.mjs)."""
    import urllib.error
    import urllib.request

    _load_env_file(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
    key = os.environ.get("ELEVENLABS_API_KEY", "")
    voice = os.environ.get("ELEVENLABS_VOICE_ID", "")
    if not key or not voice:
        raise RuntimeError("ELEVENLABS_API_KEY / ELEVENLABS_VOICE_ID not set (env or repo-root .env)")
    body = json.dumps({
        "text": text,
        "model_id": model,
        "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
    }).encode()
    req = urllib.request.Request(
        f"https://api.elevenlabs.io/v1/text-to-speech/{voice}/with-timestamps?output_format=mp3_44100_128",
        data=body,
        headers={"xi-api-key": key, "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            payload = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"ElevenLabs HTTP {e.code}: {e.read()[:200]!r}")
    import base64

    with open(mp3_path, "wb") as f:
        f.write(base64.b64decode(payload.get("audio_base64", "")))
    return words_from_alignment(payload.get("alignment", {}))


def plan_humanize_cuts(silences: Sequence[Tuple[float, float]], words: List[dict],
                       long_pauses: Optional[dict] = None) -> List[Tuple[float, float]]:
    """Silence segments to remove (tighten3 targets): sentence-end gaps keep
    0.09s, mid-sentence 0.04s, optional longer pauses before reveal words.
    Cuts are taken from each silence's middle, keeping GUARD air by speech."""
    guard = 0.02
    long_pauses = long_pauses or {}
    cuts: List[Tuple[float, float]] = []
    if not words:
        return cuts
    for s0, e0 in silences:
        if e0 <= s0 or s0 < words[0]["s"] - 0.05 or s0 > words[-1]["e"]:
            continue
        nxt = next((i for i, w in enumerate(words) if w["s"] >= s0 - 0.08), len(words) - 1)
        prev = words[nxt - 1]["w"] if nxt > 0 else ""
        if nxt in long_pauses:
            tg = long_pauses[nxt]
        elif prev and prev[-1] in '.!?:"':
            tg = 0.09
        else:
            tg = 0.04
        lo, hi = s0 + guard, e0 - guard
        if hi - lo > tg:
            mid = (lo + hi) / 2
            half = (hi - lo - tg) / 2
            cuts.append((round(mid - half, 4), round(mid + half, 4)))
    return cuts


def humanize_take(src_path: str, words: List[dict], out_wav: str, tempo: float = 1.0) -> List[dict]:
    """tighten3 humanizer: shrink measured silences to targets, tempo-stretch,
    remap word times. Returns remapped words; writes tightened wav."""
    import numpy as np

    sr = 48000
    raw = subprocess.run(
        ["ffmpeg", "-v", "quiet", "-i", src_path, "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
        capture_output=True, check=True,
    ).stdout
    audio = np.frombuffer(raw, np.float32).copy().astype(np.float64)
    log = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", src_path, "-af", "silencedetect=n=-36dB:d=0.06",
         "-f", "null", "-"],
        capture_output=True, text=True,
    ).stderr
    starts = [float(x) for x in re.findall(r"silence_start:\s*([\d.]+)", log)]
    ends = [float(x) for x in re.findall(r"silence_end:\s*([\d.]+)", log)]
    cuts = plan_humanize_cuts(list(zip(starts, ends)), words)
    head = max(0.0, words[0]["s"] - 0.05) if words else 0.0
    keep: List[Tuple[float, float]] = []
    cur = head
    for c0, c1 in cuts:
        keep.append((cur, c0))
        cur = c1
    keep.append((cur, min(len(audio) / sr, (words[-1]["e"] + 0.35) if words else len(audio) / sr)))
    fade = int(0.006 * sr)
    segs = []
    for s, e in keep:
        x = audio[int(s * sr):int(e * sr)].copy()
        if len(x) > 2 * fade:
            x[:fade] *= np.linspace(0, 1, fade)
            x[-fade:] *= np.linspace(1, 0, fade)
        if len(x):
            segs.append(x)
    y = np.concatenate(segs) if segs else audio

    def mapt(t: float) -> float:
        removed = sum(min(c1, max(t, c0)) - c0 for c0, c1 in cuts if t > c0)
        return round(max(0.0, (t - head - removed) / tempo), 3)

    import wave as _wave

    tmp = out_wav.replace(".wav", "_pre.wav")
    with _wave.open(tmp, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(sr)
        f.writeframes((np.clip(y, -1, 1) * 32767).astype(np.int16).tobytes())
    if tempo and abs(float(tempo) - 1.0) > 1e-9:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", tmp, "-af", f"atempo={tempo}", out_wav], check=True)
    else:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", tmp, "-c:a", "pcm_s16le", out_wav], check=True)
    return [{"w": w["w"], "s": mapt(w["s"]), "e": mapt(w["e"])} for w in words]


KOKORO_VOICE = "am_adam"
KOKORO_SPEEDS = [1.02, 0.98, 1.06, 1.10, 1.06, 1.00, 0.97, 1.06, 0.95, 0.93, 0.90]
KOKORO_DEFAULT_SPEED = 0.97


def kokoro_speeds(count: int) -> List[float]:
    """Per-sentence speeds from in-this-town (midwest): rush faster, ending slower."""
    return [KOKORO_SPEEDS[i] if i < len(KOKORO_SPEEDS) else KOKORO_DEFAULT_SPEED for i in range(count)]


KOKORO_JOIN_PAUSE = 0.03  # micro-gap between Kokoro sentences (below humanizer detection)


def kokoro_available() -> bool:
    try:
        import kokoro  # noqa: F401
        return True
    except Exception:
        return False


def kokoro_narrate(text: str, wav_path: str) -> List[dict]:
    """Kokoro am_adam narration, per sentence (mirrors in-this-town make_narration.py).

    Returns timed words from exact per-sentence durations (char-proportional
    inside each sentence, like prepare_words.py). No tighten pass afterwards:
    Kokoro's pacing above IS the humanizer in that pipeline.
    """
    import numpy as np
    import soundfile as sf
    from kokoro import KPipeline

    sr = 24000
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]
    pipe = KPipeline(lang_code="a")
    chunks: List = []
    timed: List[Tuple[str, float, float]] = []
    t = 0.0
    for i, sent in enumerate(sentences):
        parts = []
        for _gs, _ps, audio in pipe(sent, voice=KOKORO_VOICE, speed=kokoro_speeds(len(sentences))[i]):
            if audio is not None and len(audio):
                parts.append(np.asarray(audio, dtype=np.float32))
        seg = np.concatenate(parts) if parts else np.zeros(int(sr * 0.2), dtype=np.float32)
        dur = len(seg) / sr
        timed.append((sent, round(t, 3), round(dur, 3)))
        chunks.append(seg)
        t += dur
        if i < len(sentences) - 1:
            chunks.append(np.zeros(int(sr * KOKORO_JOIN_PAUSE), dtype=np.float32))
            t += KOKORO_JOIN_PAUSE
    audio = np.concatenate(chunks) if chunks else np.zeros(int(sr * 0.2), dtype=np.float32)
    peak = float(np.max(np.abs(audio))) or 1.0
    if peak > 0.89:
        audio = audio * (0.89 / peak)
    sf.write(wav_path, audio, sr, subtype="PCM_16")
    return words_from_sentences(timed)


def resolve_engine(engine: str) -> str:
    if engine == "kokoro" or (engine == "auto" and kokoro_available()):
        return "kokoro"
    if engine == "elevenlabs" or (engine == "auto" and elevenlabs_available()):
        return "elevenlabs"
    if engine == "piper" or (engine == "auto" and piper_available()):
        return "piper"
    return "edge"


def map_aligned_times(script_words: List[dict], heard_words: List[dict]) -> List[dict]:
    """Give every script word the start/end of the matching heard word.

    Sequence-aligns normalized tokens (heard often drops/merges a word);
    unmatched script words are interpolated between matched neighbours.
    """
    import difflib

    def norm(w: str) -> str:
        return re.sub(r"[^A-Z0-9']", "", (w or "").upper())

    script_keys = [norm(w["w"]) for w in script_words]
    heard_keys = [norm(w["w"]) for w in heard_words]
    times: List[Optional[Tuple[float, float]]] = [None] * len(script_words)
    matcher = difflib.SequenceMatcher(a=script_keys, b=heard_keys, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                hw = heard_words[j1 + k]
                times[i1 + k] = (hw["s"], hw["e"])
    # Fill gaps by interpolation between matched neighbours (or edges).
    matched = [i for i, t in enumerate(times) if t is not None]
    if not matched:
        return script_words
    out = []
    for i, w in enumerate(script_words):
        if times[i] is not None:
            s, e = times[i]
        else:
            prev_i = max([m for m in matched if m < i], default=None)
            next_i = min([m for m in matched if m > i], default=None)
            if prev_i is not None and next_i is not None:
                ps, pe = times[prev_i]
                ns, ne = times[next_i]
                frac = (i - prev_i) / (next_i - prev_i)
                s, e = pe + (ns - pe) * frac, pe + (ns - pe) * frac + 0.25
            elif prev_i is not None:
                pe = times[prev_i][1]
                s, e = pe + 0.1, pe + 0.35
            else:
                ns = times[next_i][0]
                s, e = max(0.0, ns - 0.35), max(0.1, ns - 0.1)
        out.append({"w": w["w"], "s": round(s, 3), "e": round(max(e, s + 0.05), 3)})
    return out


def align_words_to_audio(wav_path: str, script_words: List[dict], script_text: str) -> List[dict]:
    """Whisper word timestamps on the final narration (master-animated transcribe.py pattern).

    Falls back to the estimated times when faster-whisper is unavailable.
    """
    try:
        from faster_whisper import WhisperModel
    except Exception:
        print("ℹ️ faster-whisper unavailable; keeping estimated word times.")
        return script_words
    try:
        model = WhisperModel("small.en", device="cpu", compute_type="int8")
        segs, _info = model.transcribe(
            wav_path, word_timestamps=True, beam_size=5,
            initial_prompt=script_text[:500] or None,
        )
        heard = [
            {"w": w.word.strip(), "s": round(w.start, 3), "e": round(w.end, 3)}
            for seg in segs for w in (seg.words or [])
        ]
        if not heard:
            return script_words
        aligned = map_aligned_times(script_words, heard)
        print(f"🎯 Whisper-aligned {len(aligned)} words to narration audio.")
        return aligned
    except Exception as exc:
        print(f"⚠️ Whisper alignment failed ({exc}); keeping estimated times.")
        return script_words


def pace_tempo(word_count: int, duration_s: float, target_wpm: float = 205.0,
               max_tempo: float = 1.18) -> float:
    """Tempo needed to reach the locked 200-230 wpm pace (1.0 when already there)."""
    if word_count <= 0 or duration_s <= 0:
        return 1.0
    wpm = word_count / (duration_s / 60.0)
    if wpm >= target_wpm:
        return 1.0
    return round(min(max_tempo, target_wpm / wpm), 3)


def fit_pace(wav_path: str, words: List[dict], out_wav: str,
             target_wpm: float = 205.0, max_tempo: float = 1.18) -> List[dict]:
    """Speed up only as much as needed to reach pace (locked voice rule,
    after silence trimming). Returns time-scaled words."""
    duration = probe_duration(wav_path)
    tempo = pace_tempo(len(words), duration, target_wpm, max_tempo)
    print(f"⏱️ Pace: {len(words)} words / {duration:.1f}s = "
          f"{len(words) / max(duration, 0.01) * 60:.0f} wpm -> tempo {tempo}")
    if tempo <= 1.0:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", wav_path,
                        "-c:a", "pcm_s16le", out_wav], check=True)
        return words
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", wav_path, "-af", f"atempo={tempo}",
         "-c:a", "pcm_s16le", out_wav],
        check=True,
    )
    return [{"w": w["w"], "s": round(w["s"] / tempo, 3), "e": round(w["e"] / tempo, 3)} for w in words]


def tts_narrate(text: str, engine: str, voice: str, out_path: str) -> List[dict]:
    """Dispatch narration: Kokoro am_adam (in-this-town midwest voice) first,
    then ElevenLabs, Piper, Edge. Availability decides in auto mode."""
    resolved = resolve_engine(engine)
    if resolved == "kokoro":
        return kokoro_narrate(text, out_path)
    if resolved == "elevenlabs":
        return elevenlabs_narrate(text, out_path)
    if resolved == "piper":
        return piper_narrate(text, out_path)
    return edge_narrate(text, voice, out_path)


def write_mission_script(game: str, mission: str, transcript: str, variant: int = 0) -> str:
    """Auto-write the explanation from the mission transcript (LLM, else template).

    Without an LLM key the fallback rotates its wording by source/variant so
    consecutive uploads do not share the same sentence and title."""

    from core.hook_writer import _chat

    user = (
        f"Game: {game}\nMission: {mission}\n"
        f"Transcript/dialogue from the mission:\n{(transcript or '')[:2000]}\n\n"
        "Write the narration script now."
    )
    try:
        out = _chat([
            {"role": "system", "content": EXPLAINER_PROMPT},
            {"role": "user", "content": user},
        ])
    except Exception as exc:
        print(f"⚠️ Script LLM unavailable ({exc}); using template.")
        out = None
    if out:
        m = re.search(r"\{.*\}", out, re.S)
        try:
            script = (json.loads(m.group(0))["script"] if m else out).strip()
        except Exception:
            script = out.strip()
        if len(script.split()) >= 40:
            return script
    return _fallback_mission_script(game, mission, transcript, variant)


def _fallback_mission_script(game: str, mission: str, transcript: str, variant: int = 0) -> str:
    """Template narration used when no LLM is available."""
    # Fallback template from the transcript's most frequent long words.
    freq = {}
    for tok in re.findall(r"[A-Za-z]{4,}", (transcript or "").upper()):
        freq[tok] = freq.get(tok, 0) + 1
    top = [w for w, _ in sorted(freq.items(), key=lambda kv: -kv[1])[:4]]
    detail = ", ".join(top[:3]).lower() if top else "the key decision"
    m = (mission or "").strip()
    if not m or m.lower() in {"mission", "the mission", "main story", "the main story"}:
        mission_phrase = "this mission"
    elif m.lower().startswith(("the ", "a ", "an ")):
        mission_phrase = f"{m} mission"
    else:
        mission_phrase = f"the {m} mission"
    seed = hashlib.sha1(f"{game}|{mission}".encode("utf-8")).hexdigest()
    n = int(seed[:8], 16) + int(variant)
    opener = [
        f"Never take the obvious way through {mission_phrase}.",
        f"One wrong move ruins everything in {mission_phrase}.",
        f"{mission_phrase[:1].upper() + mission_phrase[1:]} hides a choice nobody sees coming.",
        f"Most players miss the real trap in {mission_phrase}.",
        f"{mission_phrase[:1].upper() + mission_phrase[1:]} looks easy until it turns on you.",
        f"Everyone walks into {mission_phrase} with the wrong plan.",
        f"The real danger in {mission_phrase} is not what you expect.",
        f"{mission_phrase[:1].upper() + mission_phrase[1:]} changes everything in one second.",
    ][n % 8]
    mid = [
        f"In {game}, {mission_phrase} looks simple at first, but everything hinges on {detail}.",
        f"{game} sets up {mission_phrase} as a straight job, then {detail} flips the whole plan.",
        f"What starts as a normal task in {game} turns on {detail} before anyone is ready.",
    ][(n // 8) % 3]
    closer = [
        "The danger builds step by step, and one wrong move changes the outcome. That is why this choice matters: it decides who makes it out, and what the mission costs.",
        "Every step tightens the pressure until the final choice decides who walks away. That is what makes this moment impossible to forget.",
        "The plan falls apart piece by piece, and the last decision is the one that counts. One call changes who makes it out and who gets left behind.",
        "Nobody sees the turn coming until it is too late. In the end, the whole outcome rests on a single call.",
    ][(n // 24) % 4]
    return f"{opener} {mid} {closer}"


def pick_script_variant(game: str, mission: str, transcript: str = "",
                        start_variant: int = 0, history_path: Optional[str] = None) -> int:
    """First fallback variant whose YouTube title was not already uploaded."""
    from core.seo_optimizer import build_seo_metadata
    used = {str(e.get("title") or "").strip().lower() for e in _history_entries(history_path)}
    for variant in range(start_variant, start_variant + 8):
        script = _fallback_mission_script(game, mission, transcript, variant)
        raw = explainer_title(script, game, mission)
        title = build_seo_metadata(title=raw, game_name=game,
                                   cutscene_title="main story", transcript=script)["title"]
        if title.lower() not in used:
            return variant
    return start_variant


STOPWORDS = {"THE", "A", "AN", "IS", "IT", "TO", "OF", "AND", "OR", "BUT", "IN", "ON", "WITH"}


def pick_matched_start(cue: List[dict], source_words: Optional[List[dict]],
                       cuts: Sequence[float], w0: float, w1: float, fallback: float) -> float:
    """Start of the mission segment whose dialogue says this cue's words.

    Scores every source-dialogue position by how many of the cue's content
    words are spoken near it; falls back to the proportional position.
    """
    if not source_words:
        return fallback
    keys = {w["w"] for w in cue if len(w["w"]) >= 4 and w["w"] not in STOPWORDS}
    if not keys:
        return fallback
    import bisect

    ordered = sorted(source_words, key=lambda x: x["s"])
    times = [x["s"] for x in ordered]
    best_pos, best_score = fallback, 0
    for sw in ordered:
        if sw["w"] not in keys or not (w0 <= sw["s"] <= w1):
            continue
        lo = bisect.bisect_left(times, sw["s"] - 3.0)
        hi = bisect.bisect_right(times, sw["s"] + 3.0)
        score = sum(1 for x in ordered[lo:hi] if x["w"] in keys)
        if score > best_score:
            best_pos, best_score = sw["s"], score
    if best_score == 0:
        return fallback
    # Snap forward to the next scene cut so the segment starts on a fresh shot.
    for c in cuts:
        if c >= best_pos:
            return c if c - best_pos <= 2.0 else best_pos
    return best_pos


def plan_tail_clips(w0: float, w1: float, cuts: Sequence[float], count: int = 6,
                    clip_len: float = 3.0) -> List[Tuple[float, float]]:
    """Chronological mission clips from the last 40% of the window (post-intro)."""
    win_len = max(1.0, w1 - w0)
    region_start = w0 + 0.6 * win_len
    region_len = max(1.0, w1 - region_start)
    count = max(1, int(count))
    step = region_len / count
    out: List[Tuple[float, float]] = []
    for i in range(count):
        ideal = region_start + i * step
        start = ideal
        for c in cuts:
            if c >= ideal:
                if c - ideal <= step * 0.6:
                    start = c
                break
        end = min(w1, start + clip_len)
        if end - start >= 0.8:
            out.append((round(start, 2), round(end, 2)))
    return out


def plan_tail_clips_for(w0: float, w1: float, cuts: Sequence[float],
                        tail_seconds: float) -> List[Tuple[float, float]]:
    """Plan tail clips whose combined length stays within `tail_seconds`."""
    if not tail_seconds or tail_seconds <= 0:
        return []
    count = max(1, math.ceil(tail_seconds / 3.0))
    return plan_tail_clips(w0, w1, cuts, count=count, clip_len=tail_seconds / count)


def _history_path() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "upload_history.json")


def pick_unused_video(videos: List[dict], history_path: Optional[str] = None) -> Optional[dict]:
    """First Drive video not recorded in upload_history (daily rotation rule)."""
    used = set()
    try:
        with open(history_path or _history_path(), encoding="utf-8") as f:
            history = json.load(f)
    except Exception:
        history = []
    entries = history if isinstance(history, list) else history.get("entries", []) if isinstance(history, dict) else []
    for e in entries:
        if not isinstance(e, dict):
            continue
        for k in ("gdrive_file_id", "source_video_id", "video_id", "source_name", "drive_file"):
            v = e.get(k)
            if v:
                used.add(str(v))
        # Explainer entries nest the Drive ref under "extra" on some paths.
        extra = e.get("extra") if isinstance(e.get("extra"), dict) else {}
        for k in ("gdrive_file_id", "source_video_id"):
            if extra.get(k):
                used.add(str(extra[k]))
    for v in videos:
        if str(v.get("id")) not in used and str(v.get("name")) not in used:
            return v
    if not videos:
        return None
    # All files used: recycle the least-recently-used one instead of always
    # picking the first file in the folder.
    last_used = {}
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            continue
        ts = str(e.get("timestamp") or "")
        ep = e.get("extra") if isinstance(e.get("extra"), dict) else {}
        keys = [e.get(k) for k in ("gdrive_file_id", "source_video_id", "source_name", "drive_file")]
        keys += [ep.get(k) for k in ("gdrive_file_id", "source_video_id")]
        for key in keys:
            if key:
                last_used[str(key)] = (ts, i)

    def _lr_key(v):
        stamps = [last_used.get(k) for k in (str(v.get("id", "")), str(v.get("name", ""))) if k in last_used]
        return max(stamps) if stamps else ("", -1)

    return min(videos, key=_lr_key)


def _history_entries(history_path: Optional[str] = None) -> List[dict]:
    try:
        with open(history_path or _history_path(), encoding="utf-8") as f:
            history = json.load(f)
    except Exception:
        return []
    entries = history if isinstance(history, list) else history.get("entries", []) if isinstance(history, dict) else []
    return [e for e in entries if isinstance(e, dict)]


def _video_use_count(video: dict, history_path: Optional[str] = None) -> int:
    """How many times this Drive file has already been picked by the explainer."""
    vid, name = str(video.get("id", "")), str(video.get("name", ""))
    count = 0
    for e in _history_entries(history_path):
        if e.get("drive_file") == name or e.get("gdrive_file_id") == vid or e.get("source_video_id") == vid:
            if e.get("status") == "explainer_artifact" or e.get("drive_file"):
                count += 1
    return count


def mission_blocks(duration: float, black_spans_list: Sequence[Tuple[float, float]],
                   min_len: float = 60.0) -> List[Tuple[float, float]]:
    """Mission-sized blocks between long black spans (load screens)."""
    blocks: List[Tuple[float, float]] = []
    cur = 0.0
    for bs, be in sorted(black_spans_list):
        if bs > cur:
            blocks.append((round(cur, 2), round(min(bs, duration), 2)))
        cur = max(cur, be)
    if duration > cur:
        blocks.append((round(cur, 2), round(duration, 2)))
    return [(a, b) for a, b in blocks if b - a >= min_len]


def densest_in_span(start: float, end: float, cuts: Sequence[float],
                    target: float = 85.0) -> Tuple[float, float]:
    """Densest target-second window inside [start, end] by scene-cut count."""
    if end - start <= target:
        return (round(start, 2), round(end, 2))
    best_start, best_count = start, -1
    for s0 in [start] + [c for c in cuts if start <= c < end]:
        w_end = min(end, s0 + target)
        count = sum(1 for c in cuts if s0 <= c < w_end)
        if count > best_count:
            best_start, best_count = s0, count
    return (round(best_start, 2), round(min(end, best_start + target), 2))


def used_windows_for(video: dict, history_path: Optional[str] = None) -> List[Tuple[float, float]]:
    """Windows already rendered from this file (history "a-b" stamps)."""
    vid, name = str(video.get("id", "")), str(video.get("name", ""))
    out = []
    for e in _history_entries(history_path):
        if e.get("drive_file") != name and e.get("gdrive_file_id") != vid and e.get("source_video_id") != vid:
            continue
        m = re.match(r"([\d.]+)-([\d.]+)", str(e.get("window", "")))
        if m:
            out.append((float(m.group(1)), float(m.group(2))))
    return out


def choose_mission_window(duration: float, black_spans_list: Sequence[Tuple[float, float]],
                          cuts: Sequence[float], used_windows: Sequence[Tuple[float, float]],
                          window_seconds: float = 85.0, skip_blocks: int = 0) -> Tuple[float, float]:
    """First mission block whose densest window is not already used.

    A mission may run 30+ minutes: blocks come from black-screen breaks,
    not fixed chunks, so cycle 2 is the next mission, not a slice of the
    same one. Falls back to the first block when everything overlaps.
    """
    blocks = mission_blocks(duration, black_spans_list)
    if not blocks:
        return densest_in_span(0.0, duration, cuts, window_seconds)
    # Legacy history entries recorded before window stamps existed:
    # treat the first skip_blocks blocks as already used.
    blocks = blocks[max(0, int(skip_blocks)):] or blocks
    candidates = [densest_in_span(bs, be, cuts, window_seconds) for bs, be in blocks]

    def _overlap(cand):
        return max((min(cand[1], ue) - max(cand[0], us) for us, ue in used_windows), default=0.0)

    for cand in candidates:
        if _overlap(cand) <= 30.0:
            return cand
    # All densest block windows are used: look for another unused slice inside
    # the blocks (e.g. a long file with no black-screen breaks).
    import bisect

    sorted_cuts = sorted(cuts)
    for bs, be in blocks:
        starts = [bs] + [c for c in sorted_cuts if bs <= c < be]
        best, best_count = None, -1
        for s0 in starts:
            cand = (round(s0, 2), round(min(be, s0 + window_seconds), 2))
            if cand[1] - cand[0] < 30.0 or _overlap(cand) > 30.0:
                continue
            lo = bisect.bisect_left(sorted_cuts, s0)
            hi = bisect.bisect_left(sorted_cuts, cand[1])
            count = hi - lo
            if count > best_count:
                best, best_count = cand, count
        if best is not None:
            return best
    # Everything used: recycle the block whose matching used window is oldest.
    oldest = []
    for cand in candidates:
        idxs = [i for i, (us, ue) in enumerate(used_windows)
                if min(cand[1], ue) - max(cand[0], us) > 30.0]
        oldest.append((max(idxs) if idxs else -1, cand))
    return min(oldest, key=lambda x: x[0])[1]


def windowless_use_count(video: dict, history_path: Optional[str] = None) -> int:
    """Explainer uses of this file recorded before window stamps existed."""
    vid, name = str(video.get("id", "")), str(video.get("name", ""))
    count = 0
    for e in _history_entries(history_path):
        if e.get("drive_file") != name and e.get("gdrive_file_id") != vid and e.get("source_video_id") != vid:
            continue
        if e.get("status") == "explainer_artifact" and not re.match(r"[\d.]+-[\d.]+", str(e.get("window") or "")):
            count += 1
    return count


def record_explainer_use(video: dict, output_name: str, game: str, mission: str,
                         window: str = "", history_path: Optional[str] = None) -> None:
    """Append this Drive source to upload_history so rotation moves on."""
    import datetime

    entry = {
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "title": f"{mission} explainer",
        "game_name": game,
        "drive_file": video.get("name", ""),
        "gdrive_file_id": video.get("id", ""),
        "source_video_id": video.get("id", ""),
        "source_name": video.get("name", ""),
        "file": output_name,
        "window": window or str(video.get("_window", "")),
        "published": False,
        "status": "explainer_artifact",
    }
    path = history_path or _history_path()
    try:
        with open(path, encoding="utf-8") as f:
            history = json.load(f)
    except Exception:
        history = []
    if isinstance(history, dict):
        history = history.get("entries", [])
    for e in history:
        if (isinstance(e, dict) and e.get("drive_file") == entry["drive_file"]
                and e.get("file") == entry["file"] and e.get("window", "") == entry["window"]):
            return  # already recorded; rotation unaffected, avoid duplicate rows
    history.append(entry)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2)


def fetch_drive_window_ex(file_ref: str, out_path: str, window_seconds: float = 85.0,
                          scan_seconds: float = 600.0) -> Tuple[str, dict]:
    """Cut one auto-detected mission window from a Drive-hosted gameplay file.

    Lists the linked Drive folder, matches by id or name substring, scans
    scene cuts over the first `scan_seconds`, picks the densest mission
    span, and range-cuts just that window to a local file.
    shortcut: boundary detection scans from 0 to 600s past the last used block;
    raise it (or pass --start/--end windows) for missions deeper in the file.
    """
    from core.gdrive_source import list_folder_videos

    vids = list_folder_videos()
    match = None
    if not file_ref or file_ref in ("auto", "rotate"):
        match = pick_unused_video(vids)
        print(f"🔁 Auto-rotate Drive pick: {match.get('name') if match else None}")
    else:
        for v in vids:
            if v.get("id") == file_ref or file_ref.lower() in (v.get("name") or "").lower():
                match = v
                break
    if not match:
        raise FileNotFoundError(f"Drive file not found: {file_ref} (folder has {[v.get('name') for v in vids]})")
    url = f"https://drive.usercontent.google.com/download?id={match['id']}&export=download&confirm=t"
    proc = None

    def _stop_serve() -> None:
        nonlocal proc
        if proc is not None:
            try:
                from core.gdrive_source import stop_rclone_serve

                stop_rclone_serve(proc)
            except Exception:
                pass
            proc = None

    try:
        from core.gdrive_source import rclone_config_path as _rcp
        from core.gdrive_source import start_rclone_serve as _serve

        if _rcp():
            proc, base = _serve()
            if base and match.get("name"):
                import urllib.parse

                url = f"{base}/{urllib.parse.quote(match['name'])}"
                print("☁️ Using authenticated rclone serve for Drive file")
    except Exception:
        proc = None
    duration = probe_duration(url)
    if duration <= 0:
        _stop_serve()
        raise RuntimeError(f"could not probe Drive file {match.get('name')}")
    uses = _video_use_count(match)
    scan_end = min(duration, float(scan_seconds) * (uses + 1))
    cuts_abs = scene_times(url, limit_seconds=scan_end)
    blacks = black_spans(url, limit_seconds=scan_end)
    w0, w1 = choose_mission_window(scan_end, blacks, cuts_abs,
                                   used_windows_for(match), window_seconds,
                                   skip_blocks=windowless_use_count(match))
    a, b = max(0.0, w0 - 3.0), min(duration, w1 + 3.0)
    match = {**match, "_window": f"{a:.0f}-{b:.0f}", "_cycle": uses}
    print(f"☁️ Drive mission window {a:.0f}s-{b:.0f}s of {match.get('name')} ({duration:.0f}s)")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    cmd = ["ffmpeg", "-v", "error", "-y"]
    if a > 0:
        cmd += ["-ss", str(round(a, 2))]
    cmd += ["-i", url, "-t", str(round(b - a, 2)),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", out_path]
    last_err = ""
    for attempt in range(3):
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0 and os.path.isfile(out_path):
            _stop_serve()
            return out_path, (match or {})
        last_err = (res.stderr or "")[-400:]
        print(f"⚠️ Drive window cut attempt {attempt + 1} failed: {last_err.strip()[-200:]}")
        import time as _time

        _time.sleep(5)
    _stop_serve()
    raise RuntimeError(f"Drive window cut failed after 3 attempts: {last_err}")


def fetch_drive_window(file_ref: str, out_path: str, window_seconds: float = 85.0,
                       scan_seconds: float = 600.0) -> str:
    path, _video = fetch_drive_window_ex(file_ref, out_path, window_seconds, scan_seconds)
    return path


def explainer_title(script: str, game: str, mission: str) -> str:
    """Short title from the script's first sentence (the claim), capped for YouTube."""
    first = (script or "").strip().split(".")[0].strip()
    placeholder = (mission or "").strip().lower() in {"", "mission", "the mission", "main story", "the main story"}
    fallback = "A Mission Worth Watching" if placeholder else f"{mission} | {game}"
    title = first if len(first.split()) >= 3 else fallback
    return title[:90].strip()


def build_explainer(source: str, output: str, script: Optional[str] = None,
                    transcript: str = "", game: str = "Epic Game", mission: str = "mission",
                    voice: str = "en-US-ChristopherNeural",
                    mission_window: Optional[Tuple[float, float]] = None,
                    source_words: Optional[List[dict]] = None,
                    engine: str = "auto",
                    tail_seconds: float = 18.0,
                    game_bed_volume: float = 0.0,
                    workdir: Optional[str] = None,
                    script_variant: int = 0) -> Tuple[str, str]:
    """Render a narrated one-mission explainer Short (see module docstring).

    Structure: narration explains the mission over its opening scenes
    (voice only, no bed/music), then the mission's own clips play with
    original audio for `tail_seconds`."""
    if mission_window is not None:
        if len(mission_window) != 2:
            raise ValueError(f"mission_window must be (start, end); got {mission_window!r}")
        mw0, mw1 = mission_window
        if not (math.isfinite(mw0) and math.isfinite(mw1)) or mw0 < 0 or mw1 <= mw0:
            raise ValueError(f"mission_window must satisfy 0 <= start < end; got {mission_window!r}")
    if not os.path.isfile(source):
        raise FileNotFoundError(source)
    duration = probe_duration(source)
    if duration <= 0:
        raise RuntimeError(f"could not probe duration of {source}")
    cuts = scene_times(source)
    w0, w1 = mission_window or detect_mission_window(duration, cuts)
    print(f"🎯 Mission window: {w0}s-{w1}s of {duration:.1f}s")

    script = (script or "").strip() or write_mission_script(game, mission, transcript, variant=script_variant)
    print(f"📝 Script ({len(script.split())} words): {script[:120]}...")

    workdir = workdir or tempfile.mkdtemp(prefix="explainer_")
    os.makedirs(workdir, exist_ok=True)
    resolved = resolve_engine(engine)
    ext = "wav" if resolved in ("kokoro", "piper") else "mp3"
    raw_narr = os.path.join(workdir, f"narration_raw.{ext}")
    words = tts_narrate(script, engine, voice, raw_narr)
    # Locked voice rule: trim silences first, then speed up only as much
    # as needed to reach ~205 wpm. Applied to every engine incl. Kokoro
    # (its speed variation stays; dead air between words does not).
    tight_path = os.path.join(workdir, "narration_tight.wav")
    words = humanize_take(raw_narr, words, tight_path)
    narr_path = os.path.join(workdir, "narration.wav")
    words = fit_pace(tight_path, words, narr_path)
    words = align_words_to_audio(narr_path, words, script)
    print(f"🎚️ Humanized take ({resolved}, tighten3 + pace fit) -> {len(words)} timed words")
    cues = group_words(words)
    narr_end = probe_duration(narr_path) or (words[-1]["e"] + 0.4 if words else 10.0)
    print(f"🎙️ Narration: {len(words)} words, {len(cues)} beats, {narr_end:.1f}s")

    # Visuals: narration over the mission's opening 60%, one segment per beat in order.
    seg_paths = []
    win_len = max(1.0, w1 - w0)
    nw1 = w0 + 0.6 * win_len
    raw_lens = [max(0.8, min(4.5, cue[-1]["e"] - cue[0]["s"] + 0.4)) for cue in cues]
    scale = narr_end / sum(raw_lens) if raw_lens and sum(raw_lens) > 0 else 1.0
    for i, cue in enumerate(cues):
        seg_len = raw_lens[i] * scale
        ideal = w0 + (i + 0.5) * (nw1 - w0) / max(1, len(cues))
        start = pick_matched_start(cue, source_words, cuts, w0, nw1, ideal)
        if start == ideal:
            for c in cuts:
                if c >= ideal:
                    if c - ideal <= (nw1 - w0) / max(1, len(cues)) * 0.6:
                        start = c
                    break
        end = min(nw1, start + seg_len)
        if end - start < seg_len:
            start = max(w0, end - seg_len)
        seg = os.path.join(workdir, f"scene_{i:02d}.mp4")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-ss", str(round(start, 2)), "-i", source,
             "-t", str(round(end - start, 2)), "-an",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", seg],
            check=True,
        )
        seg_paths.append(seg)

    # Tail: the mission's own later clips play with original audio after the narration.
    tail_clips = plan_tail_clips_for(w0, w1, cuts, tail_seconds)
    tail_audio_parts: List[str] = []
    tail_words: List[dict] = []
    tail_offset = 0.0
    for j, (a, b) in enumerate(tail_clips):
        seg = os.path.join(workdir, f"tail_{j:02d}.mp4")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-ss", str(a), "-i", source,
             "-t", str(round(b - a, 2)), "-an",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", seg],
            check=True,
        )
        seg_paths.append(seg)
        apart = os.path.join(workdir, f"tail_audio_{j:02d}.wav")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-ss", str(a), "-i", source,
             "-t", str(round(b - a, 2)), "-vn", "-ac", "2", "-ar", "48000", apart],
            check=True,
        )
        tail_audio_parts.append(apart)
        if source_words:
            for sw in source_words:
                if a <= sw["s"] < b:
                    tail_words.append({
                        "w": sw["w"],
                        "s": round(narr_end + tail_offset + (sw["s"] - a), 2),
                        "e": round(narr_end + tail_offset + (sw["e"] - a), 2),
                    })
        tail_offset += b - a
    total_end = narr_end + tail_offset

    list_path = os.path.join(workdir, "scenes.txt")
    with open(list_path, "w", encoding="utf-8") as f:
        for seg in seg_paths:
            safe = seg.replace("'", "'\\''")
            f.write(f"file '{safe}'\n")
    raw = os.path.join(workdir, "explainer_raw.mp4")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", list_path,
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", raw],
        check=True,
    )

    ass_path = os.path.join(workdir, "explainer.ass")
    # Subtitles use main's AniDoc logic/style (karaoke bursts synced to the
    # aligned narration words) + the reference progress bar; no counter.
    SubtitleBuilder.generate_anidoc_ass(
        words + tail_words, ass_path, aspect_ratio_key="vertical_blurred_square",
        max_duration=total_end, top_question=None, progress_bar=True,
    )

    out_dir = os.path.dirname(os.path.abspath(output)) or "."
    renderer = VideoRenderer(output_dir=out_dir, temp_dir=workdir)
    silent = renderer.render_short(
        raw, os.path.basename(output) + ".silent.mp4",
        aspect_ratio="vertical_blurred_square", ass_subtitle_path=ass_path,
    )

    # Audio: narration only (no bed/music by default), then tail clips'
    # original audio. game_bed_volume > 0 re-enables the ducked bed.
    def _loudnorm(src_path: str, dst_path: str, polish: bool = False) -> None:
        if polish:
            # in-this-town voice polish: clean low end, gentle compression, -14 LUFS.
            af = ("highpass=f=70,acompressor=threshold=-24dB:ratio=3:attack=5:release=80:makeup=1,"
                  "aresample=48000,loudnorm=I=-14:TP=-1.5:LRA=11")
        else:
            af = "aresample=48000,loudnorm=I=-14:TP=-1.5:LRA=11"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", src_path, "-af", af,
             "-ac", "2", "-ar", "48000", dst_path],
            check=True,
        )

    narr48 = os.path.join(workdir, "narr48.wav")
    if game_bed_volume and game_bed_volume > 0:
        game_wav = os.path.join(workdir, "game_audio.wav")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-ss", str(w0), "-t", str(win_len), "-i", source,
             "-vn", "-ac", "2", "-ar", "48000", game_wav],
            check=True,
        )
        bed_mix = os.path.join(workdir, "bed_mix.wav")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", narr_path, "-i", game_wav,
             "-filter_complex",
             f"[0:a]aresample=48000,asplit[narr][sc];"
             f"[1:a]volume={game_bed_volume},apad,atrim=0:{narr_end:.2f}[bed0];"
             f"[bed0][sc]sidechaincompress=threshold=0.04:ratio=8:attack=20:release=250[bed];"
             f"[narr][bed]amix=inputs=2:duration=first:normalize=0[a]",
             "-map", "[a]", "-ar", "48000", bed_mix],
            check=True,
        )
        _loudnorm(bed_mix, narr48, polish=True)
    else:
        _loudnorm(narr_path, narr48, polish=True)

    audio_parts = [narr48]
    if tail_audio_parts:
        tail_list = os.path.join(workdir, "tail_audio.txt")
        with open(tail_list, "w", encoding="utf-8") as f:
            for part in tail_audio_parts:
                f.write(f"file '{part.replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n")
        tail_raw = os.path.join(workdir, "tail_raw.wav")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", tail_list,
             "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", tail_raw],
            check=True,
        )
        tail48 = os.path.join(workdir, "tail48.wav")
        _loudnorm(tail_raw, tail48)
        audio_parts.append(tail48)

    mixed = os.path.join(workdir, "mixed.wav")
    if len(audio_parts) == 1:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", audio_parts[0],
                        "-c:a", "pcm_s16le", mixed], check=True)
    else:
        mix_list = os.path.join(workdir, "audio_parts.txt")
        with open(mix_list, "w", encoding="utf-8") as f:
            for part in audio_parts:
                f.write(f"file '{part.replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'\n")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", mix_list,
             "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", mixed],
            check=True,
        )
    final = os.path.join(out_dir, os.path.basename(output))
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", silent, "-i", mixed,
         "-map", "0:v", "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
         "-movflags", "+faststart", final],
        check=True,
    )
    print(f"🎬 Mission explainer rendered ({len(cues)} beats, window {w0}-{w1}s) -> {final}")
    return final, script


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(description="Build a narrated one-mission explainer Short")
    p.add_argument("source", nargs="?", default="", help="Long gameplay video (omit with --drive-file)")
    p.add_argument("--output", default="output/mission_explainer.mp4")
    p.add_argument("--voice", default="en-US-ChristopherNeural")
    p.add_argument("--engine", default="auto", choices=["auto", "kokoro", "elevenlabs", "piper", "edge"],
                   help="Narration engine (elevenlabs = in-this-town voice, piper/edge = fallbacks)")
    p.add_argument("--script", default="", help="Explanation script text (else auto-written)")
    p.add_argument("--script-file", default="", help="File containing the explanation script")
    p.add_argument("--transcript-file", default="", help="Mission transcript text file for auto-script")
    p.add_argument("--source-words-json", default="", help="Timed source dialogue JSON [{w,s,e}] for scene matching")
    p.add_argument("--game", default="Epic Game")
    p.add_argument("--mission", default="mission")
    p.add_argument("--start", type=float, default=None, help="Mission start override (auto-detect default)")
    p.add_argument("--end", type=float, default=None, help="Mission end override")
    p.add_argument("--drive-file", default="", help="Take the mission from this Drive file (name/id) in the linked folder")
    p.add_argument("--tail-seconds", type=float, default=18.0, help="Seconds of original-audio mission clips after narration")
    args = p.parse_args(argv)

    script = args.script
    if args.script_file:
        with open(args.script_file, encoding="utf-8") as f:
            script = f.read()
    transcript = ""
    if args.transcript_file:
        with open(args.transcript_file, encoding="utf-8") as f:
            transcript = f.read()
    source_words = None
    if args.source_words_json:
        with open(args.source_words_json, encoding="utf-8") as f:
            source_words = json.load(f)
    window = None
    if (args.start is None) != (args.end is None):
        raise ValueError("--start and --end must be provided together")
    if args.start is not None and args.end is not None:
        window = (args.start, args.end)
    source = args.source or ""
    drive_video = None
    if not source and not args.drive_file:
        args.drive_file = "auto"
    if args.drive_file:
        fetched = os.path.join(os.environ.get("TMPDIR", "temp"), "drive_mission_source.mp4")
        source, drive_video = fetch_drive_window_ex(args.drive_file, fetched)
    out, _script = build_explainer(
        source, args.output, script=script or None, transcript=transcript,
        game=args.game, mission=args.mission, voice=args.voice, mission_window=window,
        source_words=source_words, engine=args.engine, tail_seconds=args.tail_seconds,
    )
    if drive_video:
        record_explainer_use(drive_video, os.path.basename(out), args.game, args.mission)
    print(f"✅ Mission explainer rendered: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
