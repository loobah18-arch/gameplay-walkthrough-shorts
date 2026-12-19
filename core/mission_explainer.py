"""
Mission explainer builder (GTA reference format).

Unlike the cutscene pipeline and the fast-cut montage, this mode explains
ONE mission: an auto-detected mission window is narrated by a human-sounding
Edge TTS voice, the picture shows only scenes from that mission cut to the
narration beats, keyword pops land on the spoken words, and the mix is
voice over quiet original game audio. No extra background music is added.

shortcut: mission boundaries are detected by scene-cut density ( densest
~75s span ); upgrade to objective/chapter detection when windows misfire.
Word timings inside a sentence are char-proportional between Edge TTS
sentence boundaries (word-boundary events are not emitted by this version).
"""
import asyncio
import json
import os
import re
import subprocess
from typing import List, Optional, Sequence, Tuple

from core.gameplay_montage import probe_duration, scene_times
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


def tts_narrate(text: str, engine: str, voice: str, out_path: str) -> List[dict]:
    """Dispatch narration: Piper (human neural voice) preferred, Edge fallback."""
    if engine == "piper" or (engine == "auto" and piper_available()):
        return piper_narrate(text, out_path)
    return edge_narrate(text, voice, out_path)


def write_mission_script(game: str, mission: str, transcript: str) -> str:
    """Auto-write the explanation from the mission transcript (LLM, else template)."""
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
    # Fallback template from the transcript's most frequent long words.
    freq = {}
    for tok in re.findall(r"[A-Za-z]{4,}", (transcript or "").upper()):
        freq[tok] = freq.get(tok, 0) + 1
    top = [w for w, _ in sorted(freq.items(), key=lambda kv: -kv[1])[:4]]
    detail = ", ".join(top[:3]).lower() if top else "the key decision"
    return (
        f"Never take the obvious way through the {mission} mission. "
        f"In {game}, the goal looks simple at first, but everything hinges on {detail}. "
        f"The danger builds step by step, and one wrong move changes the outcome. "
        f"That is why this choice matters: it decides who makes it out, and what the mission costs."
    )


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
    best_pos, best_score = fallback, 0
    for sw in source_words:
        if sw["w"] not in keys or not (w0 <= sw["s"] <= w1):
            continue
        lo, hi = sw["s"] - 3.0, sw["s"] + 3.0
        score = sum(1 for x in source_words if lo <= x["s"] <= hi and x["w"] in keys)
        if score > best_score:
            best_pos, best_score = sw["s"], score
    if best_score == 0:
        return fallback
    # Snap forward to the next scene cut so the segment starts on a fresh shot.
    for c in cuts:
        if c >= best_pos:
            return c if c - best_pos <= 2.0 else best_pos
    return best_pos


def build_explainer(source: str, output: str, script: Optional[str] = None,
                    transcript: str = "", game: str = "Epic Game", mission: str = "mission",
                    voice: str = "en-US-ChristopherNeural",
                    mission_window: Optional[Tuple[float, float]] = None,
                    source_words: Optional[List[dict]] = None,
                    engine: str = "auto",
                    workdir: Optional[str] = None) -> str:
    """Render a narrated one-mission explainer Short (see module docstring)."""
    if not os.path.isfile(source):
        raise FileNotFoundError(source)
    duration = probe_duration(source)
    if duration <= 0:
        raise RuntimeError(f"could not probe duration of {source}")
    cuts = scene_times(source)
    w0, w1 = mission_window or detect_mission_window(duration, cuts)
    print(f"🎯 Mission window: {w0}s-{w1}s of {duration:.1f}s")

    script = (script or "").strip() or write_mission_script(game, mission, transcript)
    print(f"📝 Script ({len(script.split())} words): {script[:120]}...")

    workdir = workdir or os.path.join(os.path.dirname(os.path.abspath(output)), "explainer_work")
    os.makedirs(workdir, exist_ok=True)
    use_piper = engine == "piper" or (engine == "auto" and piper_available())
    narr_path = os.path.join(workdir, "narration.wav" if use_piper else "narration.mp3")
    words = tts_narrate(script, engine, voice, narr_path)
    cues = group_words(words)
    narr_end = words[-1]["e"] + 0.4 if words else 10.0
    print(f"🎙️ Narration: {len(words)} words, {len(cues)} beats, {narr_end:.1f}s")

    # Visuals: mission scenes only, one segment per narration beat, in order.
    seg_paths = []
    win_len = max(1.0, w1 - w0)
    raw_lens = [max(0.8, min(4.5, cue[-1]["e"] - cue[0]["s"] + 0.4)) for cue in cues]
    scale = narr_end / sum(raw_lens) if raw_lens and sum(raw_lens) > 0 else 1.0
    for i, cue in enumerate(cues):
        seg_len = raw_lens[i] * scale
        ideal = w0 + (i + 0.5) * win_len / max(1, len(cues))
        start = pick_matched_start(cue, source_words, cuts, w0, w1, ideal)
        if start == ideal:
            for c in cuts:
                if c >= ideal:
                    if c - ideal <= win_len / max(1, len(cues)) * 0.6:
                        start = c
                    break
        end = min(w1, start + seg_len)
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
    SubtitleBuilder.generate_gta_ass(
        words, ass_path, aspect_ratio_key="vertical_blurred_square",
        max_duration=narr_end, hook=None, plain_subs=False,
    )

    out_dir = os.path.dirname(os.path.abspath(output)) or "."
    renderer = VideoRenderer(output_dir=out_dir, temp_dir=workdir)
    silent = renderer.render_short(
        raw, os.path.basename(output) + ".silent.mp4",
        aspect_ratio="vertical_blurred_square", ass_subtitle_path=ass_path,
    )

    # Mix: narration over quiet original mission audio. No added music.
    game_wav = os.path.join(workdir, "game_audio.wav")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-ss", str(w0), "-t", str(win_len), "-i", source,
         "-vn", "-ac", "2", "-ar", "48000", game_wav],
        check=True,
    )
    mixed = os.path.join(workdir, "mixed.wav")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-i", narr_path, "-i", game_wav,
         "-filter_complex",
         f"[0:a]aresample=48000,asplit[narr][sc];"
         f"[1:a]volume=0.12,apad,atrim=0:{narr_end:.2f}[bed0];"
         f"[bed0][sc]sidechaincompress=threshold=0.04:ratio=8:attack=20:release=250[bed];"
         f"[narr][bed]amix=inputs=2:duration=first:normalize=0,"
         f"loudnorm=I=-14:TP=-1.5:LRA=11[a]",
         "-map", "[a]", "-ar", "48000", mixed],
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
    return final


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(description="Build a narrated one-mission explainer Short")
    p.add_argument("source", help="Long gameplay video containing the mission")
    p.add_argument("--output", default="output/mission_explainer.mp4")
    p.add_argument("--voice", default="en-US-ChristopherNeural")
    p.add_argument("--engine", default="auto", choices=["auto", "piper", "edge"],
                   help="Narration engine (piper = human neural voice, edge = Edge TTS)")
    p.add_argument("--script", default="", help="Explanation script text (else auto-written)")
    p.add_argument("--script-file", default="", help="File containing the explanation script")
    p.add_argument("--transcript-file", default="", help="Mission transcript text file for auto-script")
    p.add_argument("--source-words-json", default="", help="Timed source dialogue JSON [{w,s,e}] for scene matching")
    p.add_argument("--game", default="Epic Game")
    p.add_argument("--mission", default="mission")
    p.add_argument("--start", type=float, default=None, help="Mission start override (auto-detect default)")
    p.add_argument("--end", type=float, default=None, help="Mission end override")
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
    if args.start is not None and args.end is not None:
        window = (args.start, args.end)
    out = build_explainer(
        args.source, args.output, script=script or None, transcript=transcript,
        game=args.game, mission=args.mission, voice=args.voice, mission_window=window,
        source_words=source_words, engine=args.engine,
    )
    print(f"✅ Mission explainer rendered: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
