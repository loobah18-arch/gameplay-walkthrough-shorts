"""YouTube Shorts SEO optimizer for gameplay cutscene channels (YT ABHINAV)."""
import json
import os
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from config.settings import ROOT_DIR

CATALOG_PATH = os.path.join(ROOT_DIR, "config", "game_catalog.json")

# Known high-volume search aliases and hashtags per game (ASCII-safe keys)
GAME_SEO_ALIASES: Dict[str, Dict[str, Any]] = {
    "grand theft auto vi": {
        "short_name": "GTA 6",
        "aliases": ["GTA 6", "GTA VI", "Grand Theft Auto 6", "Vice City", "Leonida"],
        "hashtags": ["GTA6", "GTAVI", "GrandTheftAuto6", "ViceCity"],
    },
    "grand theft auto v": {
        "short_name": "GTA 5",
        "aliases": ["GTA 5", "GTA V", "Grand Theft Auto 5", "Los Santos"],
        "hashtags": ["GTA5", "GTAV", "GrandTheftAuto5"],
    },
    "red dead redemption 2": {
        "short_name": "RDR2",
        "aliases": ["RDR2", "Red Dead 2", "Red Dead Redemption II", "Arthur Morgan"],
        "hashtags": ["RDR2", "RedDeadRedemption2", "ArthurMorgan"],
    },
    "detroit become human": {
        "short_name": "Detroit: Become Human",
        "aliases": ["Detroit Become Human", "Detroit Game", "Connor Detroit"],
        "hashtags": ["DetroitBecomeHuman", "DBH", "Connor"],
    },
    "god of war ragnarok": {
        "short_name": "God of War Ragnarök",
        "aliases": ["God of War Ragnarok", "GOW Ragnarok", "God of War", "Kratos"],
        "hashtags": ["GodOfWarRagnarok", "GodOfWar", "Kratos"],
    },
    "cyberpunk 2077": {
        "short_name": "Cyberpunk 2077",
        "aliases": ["Cyberpunk", "Cyberpunk 2077 Phantom Liberty", "Night City"],
        "hashtags": ["Cyberpunk2077", "PhantomLiberty", "NightCity"],
    },
    "the last of us part 1": {
        "short_name": "The Last of Us",
        "aliases": ["The Last of Us", "TLOU", "The Last of Us Remake", "Joel and Ellie"],
        "hashtags": ["TheLastOfUs", "TLOU", "JoelAndEllie"],
    },
}

GENERIC_SCENE_TITLES = {
    "",
    "story",
    "cutscene",
    "climax cutscene",
    "epic game cutscene",
    "the final decision",
    "final decision",
    "final confrontation",
    "the final showdown",
    "final showdown",
    "ending",
    "ending 1",
    "ending 2",
    "ending 3",
    "the interrogation",
    "interrogation",
    "gameplay",
    "walkthrough",
    "mission",
    "the mission",
    "main story",
    "the main story",
    "main mission",
    "story mission",
}

_BOILERPLATE_RE = re.compile(
    r"\b(?:all\s+cutscenes?|full\s+game\s+movie|game\s+movie|full\s+movie|"
    r"full\s+gameplay|gameplay\s+walkthrough|walkthrough|no\s+commentary|"
    r"ps5\s+pro|ps5|ps4\s+pro|ps4|xbox\s+series\s+x|pc\s+gameplay|"
    r"4k\s*60\s*fps|60\s*fps|4k\s+hdr|4k|1080p\s*hd|1080p|uhd|hdr)\b",
    re.I,
)


def ascii_fold(text: str) -> str:
    """Normalizes diacritics to clean ASCII (e.g. 'Ragnarök' -> 'Ragnarok')."""
    nfkd = unicodedata.normalize("NFKD", str(text or ""))
    return nfkd.encode("ascii", "ignore").decode("ascii")


def slug_tag(text: str) -> str:
    """Lowercase alphanumeric tag/hashtag slug with preserved ASCII vowels."""
    return re.sub(r"[^a-z0-9]+", "", ascii_fold(text).lower())


def camel_hashtag(text: str) -> str:
    """CamelCase hashtag token from ASCII-folded words."""
    words = re.findall(r"[A-Za-z0-9]+", ascii_fold(text))
    return "".join(w[:1].upper() + w[1:] for w in words if w)


def _load_catalog(catalog_path: str = CATALOG_PATH) -> Dict[str, Any]:
    if os.path.isfile(catalog_path):
        try:
            with open(catalog_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"games": {}}


def _game_profile(game_name: str, catalog_path: str = CATALOG_PATH) -> Dict[str, Any]:
    folded_key = re.sub(r"[^a-z0-9 ]+", " ", ascii_fold(game_name).lower())
    folded_key = re.sub(r"\s+", " ", folded_key).strip()
    alias_info = dict(GAME_SEO_ALIASES.get(folded_key, {}))

    characters: List[str] = []
    themes: List[str] = []
    catalog = _load_catalog(catalog_path)
    for gdata in (catalog.get("games") or {}).values():
        gname = re.sub(r"[^a-z0-9 ]+", " ", ascii_fold(gdata.get("name", "")).lower())
        gname = re.sub(r"\s+", " ", gname).strip()
        if gname == folded_key or (folded_key and gname in folded_key):
            characters = list(gdata.get("characters") or [])
            themes = list(gdata.get("dramatic_themes") or [])
            break

    return {
        "short_name": alias_info.get("short_name") or game_name,
        "aliases": alias_info.get("aliases") or [],
        "hashtags": alias_info.get("hashtags") or [camel_hashtag(game_name)],
        "characters": characters,
        "themes": themes,
    }


def clean_scene_title(raw_title: str, game_name: str = "") -> str:
    """Strips full-movie SEO clutter, duplicate game names, and file artifacts."""
    t = str(raw_title or "")
    t = re.sub(r"_(?:letterbox|square)\.mp4$", "", t, flags=re.I)
    t = t.replace("_", " ")
    if "|" in t:
        parts = [p.strip() for p in t.split("|") if p.strip()]
        g_norm = slug_tag(game_name)
        non_game = [p for p in parts if not g_norm or slug_tag(p) != g_norm]
        t = non_game[0] if non_game else parts[0]

    if game_name:
        # Remove leading/trailing game title mentions and known aliases
        profile = _game_profile(game_name)
        for cand in [game_name, profile["short_name"], *profile["aliases"]]:
            if cand and len(cand) >= 4:
                t = re.sub(rf"\b{re.escape(cand)}\b", " ", t, flags=re.I)

    # Strip bracketed clutter and full-movie uploader tags
    t = re.sub(r"\([^)]*(?:movie|cutscene|walkthrough|ps4|ps5|1080p|4k|60fps|hd|ending)[^)]*\)", " ", t, flags=re.I)
    t = re.sub(r"\[[^\]]*\]", " ", t)
    t = _BOILERPLATE_RE.sub(" ", t)
    t = re.sub(r"\b(?:part|ep\.?|episode)\s*#?\d+\b", " ", t, flags=re.I)
    t = re.sub(r"[\s\-–—:|/]+$", "", t)
    t = re.sub(r"^[\s\-–—:|/]+", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) <= 2 or t.lower() in GENERIC_SCENE_TITLES:
        return ""
    if t.isupper():
        t = t.title()
    return t


def _match_characters(text: str, characters: Sequence[str]) -> List[str]:
    low = ascii_fold(text).lower()
    matched = []
    for ch in characters:
        c_fold = ascii_fold(ch).lower()
        if not c_fold:
            continue
        if re.search(rf"\b{re.escape(c_fold)}\b", low):
            matched.append(ch)
            continue
        first_tok = c_fold.split()[0]
        if len(first_tok) >= 4 and re.search(rf"\b{re.escape(first_tok)}\b", low):
            matched.append(ch)
    return matched[:3]


def _humanize_hook(top_question: str) -> str:
    """Converts ALL-CAPS on-screen hook into clean Title Case for YouTube titles."""
    q = str(top_question or "").strip()
    if "|" in q:
        parts = [p.strip() for p in q.split("|") if p.strip()]
        q = parts[-1] if parts else q
    q = re.sub(r"\s+", " ", q).strip()
    if not q:
        return ""
    minor = {"a", "an", "and", "at", "for", "from", "in", "of", "on", "or", "the", "to", "with"}
    words = q.split()
    out = []
    for idx, w in enumerate(words):
        lw = w.lower()
        if idx > 0 and idx < len(words) - 1 and lw in minor:
            out.append(lw)
        elif lw in {"gta", "vi", "v", "iv", "npc", "1v1", "ai"}:
            out.append(lw.upper())
        else:
            out.append(lw[:1].upper() + lw[1:])
    return " ".join(out)


def _is_generic_scene(scene: str) -> bool:
    s = re.sub(r"[^a-z0-9 ]+", " ", ascii_fold(scene).lower())
    s = re.sub(r"\s+", " ", s).strip()
    return s in GENERIC_SCENE_TITLES or len(s) < 6


def _fit_short_title(lead: str, game_name: str, short_name: str, suffix: str = " #Shorts") -> str:
    lead = re.sub(r"\s+", " ", lead).strip(" -|:")
    for g in (game_name, short_name):
        cand = f"{lead} | {g}{suffix}"
        if len(cand) <= 82:
            return cand
    for g in (short_name, game_name):
        cand = f"{lead} | {g}"
        if len(cand) <= 95:
            return cand
    avail = max(20, 95 - len(short_name) - 3 - len(suffix))
    trimmed = lead[:avail].rsplit(" ", 1)[0].strip(" -|:,")
    return f"{trimmed} | {short_name}{suffix}"[:100]


def build_seo_metadata(
    title: str,
    game_name: str,
    source_video_id: str = "",
    cutscene_title: str = "",
    top_question: str = "",
    transcript: str = "",
    history_records: Optional[Sequence[Dict[str, Any]]] = None,
    catalog_path: str = CATALOG_PATH,
) -> Dict[str, Any]:
    """Builds search-optimized YouTube Shorts title, description, tags, and hashtags."""
    profile = _game_profile(game_name, catalog_path=catalog_path)
    short_name = profile["short_name"]
    clean_scene = clean_scene_title(cutscene_title, game_name) or clean_scene_title(title, game_name)
    hook_title = _humanize_hook(top_question)
    context_blob = f"{title} {cutscene_title} {top_question} {transcript}"
    matched_chars = _match_characters(context_blob, profile["characters"])

    # 1. Pick strongest lead without duplicating game names or generic "The Final Decision"
    lead = ""
    if clean_scene and not _is_generic_scene(clean_scene):
        lead = clean_scene
        if matched_chars and not any(c.lower() in lead.lower() for c in matched_chars):
            if len(f"{matched_chars[0]}: {lead}") <= 44:
                lead = f"{matched_chars[0]}: {lead}"
    elif hook_title:
        lead = hook_title
        if matched_chars and not any(c.lower() in lead.lower() for c in matched_chars):
            if len(f"{matched_chars[0]}: {lead}") <= 46:
                lead = f"{matched_chars[0]}: {lead}"
    elif matched_chars:
        lead = f"{matched_chars[0]}'s Intense Confrontation"
    else:
        lead = "Unforgettable Story Cutscene"

    seo_title = _fit_short_title(lead, game_name, short_name)
    used_titles = {str(r.get("title") or "").lower() for r in (history_records or []) if isinstance(r, dict)}
    if seo_title.lower() in used_titles:
        candidates = []
        if hook_title and hook_title.lower() not in seo_title.lower():
            candidates.append(hook_title)
        if matched_chars and matched_chars[0].lower() not in lead.lower():
            candidates.append(f"{matched_chars[0]}: {hook_title or lead}")
        candidates.extend([f"{lead} Scene", f"{lead} Moment", f"{short_name} Iconic Moment"])
        for alt in candidates:
            trial = _fit_short_title(alt, game_name, short_name)
            if trial.lower() not in used_titles:
                seo_title = trial
                break

    # 2. Search-rich, human-readable description (strong first 150 chars, zero spam)
    char_phrase = f" featuring {' & '.join(matched_chars[:2])}" if matched_chars else ""
    hook_sentence = (
        f"{hook_title} " if hook_title and hook_title.lower() not in seo_title.lower() else ""
    )
    lead_summary = clean_scene if (clean_scene and not _is_generic_scene(clean_scene)) else "one of the most intense story cutscenes"
    first_para = (
        f"{hook_sentence}Watch {lead_summary} in {game_name}{char_phrase}. "
        f"What decision would you make in this moment?"
    ).strip()

    hashtags: List[str] = ["#Shorts"]
    for h in [*profile["hashtags"], camel_hashtag(game_name), "Gaming", "Cutscene", "StoryGames"]:
        clean_h = "#" + re.sub(r"[^A-Za-z0-9]", "", h)
        if len(clean_h) > 1 and clean_h.lower() not in {x.lower() for x in hashtags}:
            hashtags.append(clean_h)
        if len(hashtags) >= 6:
            break

    desc_lines = [
        first_para,
        "",
        f"Game: {game_name}",
    ]
    if clean_scene and not _is_generic_scene(clean_scene):
        desc_lines.append(f"Scene: {clean_scene}")
    if matched_chars:
        desc_lines.append(f"Characters: {', '.join(matched_chars)}")
    # Only link a real YouTube video id (Drive ids / hash fallbacks are not YouTube URLs).
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", str(source_video_id or "").strip()):
        desc_lines.append(f"Source walkthrough: https://www.youtube.com/watch?v={source_video_id}")
    desc_lines.extend([
        "",
        "Drop your choice in the comments and subscribe for daily gaming cutscene Shorts.",
        "",
        " ".join(hashtags),
    ])
    description = "\n".join(desc_lines)[:4900]

    # 3. Accurately spelled, high-intent tags (up to 15 tags, <= 480 chars)
    folded_game = re.sub(r"\s+", " ", ascii_fold(game_name)).strip().lower()
    raw_tags = [
        folded_game,
        slug_tag(game_name),
        *[ascii_fold(a).lower() for a in profile["aliases"]],
        *[ascii_fold(c).lower() for c in matched_chars],
        f"{short_name.lower()} cutscene" if ascii_fold(short_name) else "",
        f"{folded_game} cutscenes",
        f"{folded_game} story",
        f"{folded_game} shorts",
        "gaming shorts",
        "game cutscenes",
        "story games",
        "walkthrough",
        "shorts",
    ]
    tags: List[str] = []
    total_chars = 0
    for t in raw_tags:
        t_clean = re.sub(r"\s+", " ", ascii_fold(t)).strip().lower()
        if not t_clean or t_clean in tags:
            continue
        if len(tags) >= 15 or total_chars + len(t_clean) + 1 > 460:
            break
        tags.append(t_clean)
        total_chars += len(t_clean) + 1

    return {
        "title": seo_title[:100],
        "description": description,
        "tags": tags,
        "hashtags": hashtags,
        "characters": matched_chars,
    }
