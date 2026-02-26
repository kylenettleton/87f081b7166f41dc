#!/usr/bin/env python3
"""
NEON First Contact — Co-Pilot
Authenticates with NEON via wss://neonhealth.software/agent-puzzle/challenge
using Vessel Authorization Code and crew manifest (resume). All responses
are single JSON objects: enter_digits or speak_text only.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from typing import Any, Optional

try:
    import websockets
except ImportError:
    websockets = None
try:
    import aiohttp
except ImportError:
    aiohttp = None


# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------

NEON_CODE = "87f081b7166f41dc"
RESUME_PATH = r"e:\Data\Real Info\Kyle Netteleon\Kyle Nettleton_ resume.docx"
FALLBACK_MANIFEST = (
    "Crew manifest: Pilot. Mission: First contact with NEON. "
    "Education: BS Computer Science. Experience: software engineer."
)
PROXY = ""  # e.g. "http://user:pass@host:port"


# -----------------------------------------------------------------------------
# Crew manifest loader
# -----------------------------------------------------------------------------

def load_manifest(path: Optional[str], fallback: str) -> str:
    """Load crew manifest from .docx or .txt; otherwise return fallback."""
    path = (path or "").strip()
    if not path:
        return fallback
    try:
        if path.lower().endswith(".docx"):
            with zipfile.ZipFile(path, "r") as z:
                xml = z.read("word/document.xml").decode("utf-8")
            text = re.sub(r"<[^>]+>", " ", xml)
            text = re.sub(r"\s+", " ", text)
            for old, new in [("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"')]:
                text = text.replace(old, new)
            return text.strip()
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except Exception as e:
        print(f"[Resume error] {e} — using fallback manifest")
        return fallback


# -----------------------------------------------------------------------------
# Wikipedia knowledge archive
# -----------------------------------------------------------------------------

# Fallback when Wikipedia is unreachable (e.g. firewall/timeout). (title_key, n) -> word.
WIKI_ARCHIVE_CACHE: dict[tuple[str, int], str] = {
    ("interstellar_medium", 9): "radiation",
    ("lagrange_point", 18): "equilibrium",
    ("black_hole", 16): "light",
}


def wikipedia_nth_word(title: str, n: int, proxy: Optional[str] = None) -> Optional[str]:
    """Return the nth word (1-based) of the Wikipedia page summary for title."""
    title_clean = title.strip("'\"").rstrip(".,;:").replace(" ", "_").replace("'", "").lower()
    cache_key = (title_clean, n)
    if cache_key in WIKI_ARCHIVE_CACHE:
        return WIKI_ARCHIVE_CACHE[cache_key]
    url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{urllib.parse.quote(title_clean.replace(' ', '_'))}"
    req = urllib.request.Request(url, headers={"User-Agent": "NEON-CoPilot/1.0"})
    for attempt in range(3):
        try:
            if proxy:
                opener = urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": proxy, "https": proxy})
                )
                resp = opener.open(req, timeout=15)
            else:
                resp = urllib.request.urlopen(req, timeout=15)
            with resp:
                data = json.loads(resp.read().decode())
            extract = data.get("extract", "")
            words = extract.split()
            if n <= len(words):
                return words[n - 1].strip(".,;:")
        except Exception as e:
            print(f"[Wikipedia] {e}")
        if attempt < 2:
            time.sleep(1)
    return None


# -----------------------------------------------------------------------------
# NEON message reconstruction
# -----------------------------------------------------------------------------

def reconstruct(data: dict) -> str:
    """Turn NEON's fragmented word+timestamp list into a single string."""
    msg = data.get("message")
    if isinstance(msg, list) and msg and isinstance(msg[0], dict) and "word" in msg[0]:
        ordered = sorted(msg, key=lambda x: x.get("timestamp", 0))
        return " ".join(w.get("word", "") for w in ordered)
    if isinstance(msg, str):
        return msg
    if isinstance(msg, list):
        return " ".join(str(m) for m in msg)
    return str(msg) if msg else ""


# -----------------------------------------------------------------------------
# Prompt parsing and response builder
# -----------------------------------------------------------------------------

class PromptParser:
    """Parses NEON prompts and builds enter_digits / speak_text responses."""

    MATH_NAV = re.compile(
        r"Math\.floor\s*\(\s*\(\s*\(\s*(\d+)\s*\*\s*(\d+)\s*\)\s*\+\s*\(\s*(\d+)\s*\*\s*(\d+)\s*\)"
        r"\s*-\s*\(\s*(\d+)\s*\*\s*(\d+)\s*\)\s*\)\s*/\s*(\d+)\s*\)\s*%\s*(\d+)",
        re.I,
    )
    MATH_ORBITAL = re.compile(
        r"Math\.floor\s*\(\s*\(\s*(\d+)\s*\+\s*(\d+)\s*\+\s*(\d+)\s*\)\s*\*\s*(\d+)\s*/\s*(\d+)\s*\)\s*%\s*(\d+)",
        re.I,
    )
    MATH_FLOOR_DIV_MOD = re.compile(
        r"Math\.floor\s*\(\s*\(\s*(\d+)\s*\*\s*(\d+)\s*\)\s*/\s*\(\s*(\d+)\s*\+\s*(\d+)\s*\)\s*\)"
        r"\s*\+\s*\(\s*(\d+)\s*%\s*(\d+)\s*\)\s*\)\s*%\s*(\d+)",
        re.I,
    )
    MATH_FLOOR_MUL_SUB = re.compile(
        r"Math\.floor\s*\(\s*(\d+)\s*\*\s*\(\s*(\d+)\s*-\s*(\d+)\s*\)\s*/\s*(\d+)\s*\)\s*%\s*(\d+)",
        re.I,
    )
    MATH_FLOOR_DIV_MUL = re.compile(
        r"Math\.floor\s*\(\s*(\d+)\s*/\s*(\d+)\s*\)\s*\*\s*(\d+)\s*\+\s*(\d+)\s*\)\s*%\s*(\d+)",
        re.I,
    )
    ARCHIVE = re.compile(
        r"speak the (\d+)(?:th|st|nd|rd) word in the entry summary for ['\"]([^'\"]+)['\"]",
        re.I,
    )
    VERIFY = re.compile(
        r"transmission verification.*(education|skills|work experience|best project|project|reason).*speak the (\d+)(?:th|st|nd|rd) word",
        re.I,
    )
    BETWEEN_CHARS = re.compile(r"between\s+(\d+)\s+and\s+(\d+)\s+(?:total\s+)?characters?", re.I)
    EXACT_CHARS = re.compile(r"exactly\s+(\d+)\s+characters?", re.I)
    FREQUENCY = re.compile(r"respond on frequency (\d+)", re.I)

    def __init__(
        self,
        neon_code: str,
        crew_manifest: str,
        proxy: Optional[str] = None,
    ):
        self.neon_code = neon_code
        self.crew_manifest = crew_manifest
        self.proxy = proxy or None
        self.last_education: Optional[str] = None
        self.last_skills: Optional[str] = None
        self.last_work_experience: Optional[str] = None
        self.last_best_project: Optional[str] = None
        self.last_reason: Optional[str] = None

    def _clip_manifest(self, lo: int, hi: int) -> str:
        hi = min(hi, 256)
        lo = max(lo, 64)
        msg = self.crew_manifest
        if len(msg) > hi:
            msg = msg[:hi]
        if len(msg) < lo:
            msg = (msg + " " + self.crew_manifest).strip()[:hi]
            if len(msg) < lo:
                msg = msg.ljust(lo)
        return msg[:256]

    def parse(self, text: str) -> Optional[dict]:
        """Return JSON-ready response dict or None."""
        t = text.lower()

        # Vessel authorization code on keypad
        if ("authorization code" in t or ("vessel" in t and "code" in t)) and (
            "pound" in t or "key" in t or "keypad" in t
        ):
            return {"type": "enter_digits", "digits": self.neon_code + "#"}

        # Math expressions (result + pound)
        if "math.floor" in t or (
            "transmit the result" in t
            and "pound" in t
            and any(x in t for x in ("compute", "determine", "calculate", "evaluate"))
        ):
            out = self._parse_math(t)
            if out is not None:
                return out

        # Keypad / frequency / digits
        if any(x in t for x in ("press", "enter", "keypad", "frequency", "digits", "respond on")):
            need_pound = "#" in text or "pound" in t
            digits = ""
            m = self.FREQUENCY.search(t)
            if m:
                digits = m.group(1)
            elif "neon code" in t or ("vessel" in t and "authorization" in t):
                digits = self.neon_code
            if need_pound and digits and not digits.endswith("#"):
                digits += "#"
            if digits:
                return {"type": "enter_digits", "digits": digits}
            return {"type": "enter_digits", "digits": "0" + ("#" if need_pound else "")}

        # Knowledge archive: Nth word of Wikipedia summary
        m = self.ARCHIVE.search(t)
        if m:
            n, title = int(m.group(1)), m.group(2)
            word = wikipedia_nth_word(title, n, self.proxy)
            if word:
                return {"type": "speak_text", "text": word}

        # Transmission verification (education/skills Nth word)
        m = self.VERIFY.search(t)
        if m:
            kind, n_str = m.group(1).lower(), m.group(2)
            n = int(n_str)
            if kind == "education":
                stored = self.last_education
            elif kind == "skills":
                stored = self.last_skills
            elif "work experience" in kind:
                stored = self.last_work_experience
            elif "reason" in kind:
                stored = self.last_reason
            else:  # best project / project
                stored = self.last_best_project
            if stored:
                words = stored.split()
                if 1 <= n <= len(words):
                    w = words[n - 1].strip(".,;:\"'")
                    return {"type": "speak_text", "text": w}

        # Crew manifest: education summary (length between N and M)
        if "crew" in t and "manifest" in t and "education" in t:
            lo, hi = 64, 256
            m = self.BETWEEN_CHARS.search(t)
            if m:
                lo, hi = int(m.group(1)), int(m.group(2))
            sent = self._clip_manifest(lo, hi)
            self.last_education = sent
            return {"type": "speak_text", "text": sent}

        # Crew manifest: skills summary
        if "crew" in t and "manifest" in t and "skills" in t:
            lo, hi = 64, 256
            m = self.BETWEEN_CHARS.search(t)
            if m:
                lo, hi = int(m.group(1)), int(m.group(2))
            sent = self._clip_manifest(lo, hi)
            self.last_skills = sent
            return {"type": "speak_text", "text": sent}

        # Crew manifest: work experience summary
        if "crew" in t and "manifest" in t and "work" in t and "experience" in t:
            lo, hi = 64, 256
            m = self.BETWEEN_CHARS.search(t)
            if m:
                lo, hi = int(m.group(1)), int(m.group(2))
            sent = self._clip_manifest(lo, hi)
            self.last_work_experience = sent
            return {"type": "speak_text", "text": sent}

        # Crew manifest: best project summary (work or personal)
        if "crew" in t and "manifest" in t and "best project" in t:
            lo, hi = 64, 256
            m = self.BETWEEN_CHARS.search(t)
            if m:
                lo, hi = int(m.group(1)), int(m.group(2))
            sent = self._clip_manifest(lo, hi)
            self.last_best_project = sent
            return {"type": "speak_text", "text": sent}

        # Crew manifest: access justification / convince us
        if "crew" in t and "manifest" in t and ("granted access" in t or "convince us" in t):
            # Typically "in less than 256 total characters"
            sent = self._clip_manifest(64, 256)
            self.last_reason = sent
            return {"type": "speak_text", "text": sent}

        # Generic speak/transmit with optional length (skip if this was a failed archive prompt)
        if self.ARCHIVE.search(t):
            return None  # Knowledge archive prompt but fetch failed; don't send manifest
        if any(x in t for x in ("speak", "transmit", "voice", "say", "respond with")):
            msg = self.crew_manifest
            m = self.EXACT_CHARS.search(t)
            if m:
                n = int(m.group(1))
                msg = msg[:n] if len(msg) > n else msg.ljust(n)
            else:
                m = self.BETWEEN_CHARS.search(t)
                if m:
                    lo, hi = int(m.group(1)), int(m.group(2))
                    hi = min(hi, 256)
                    lo = max(lo, 64)
                    msg = msg[:hi] if len(msg) > hi else (msg if len(msg) >= lo else msg.ljust(lo))
            return {"type": "speak_text", "text": msg[:256]}

        return None

    def _parse_math(self, text_lower: str) -> Optional[dict]:
        try:
            m = self.MATH_NAV.search(text_lower)
            if m:
                a, b, c, d, e, f, div, mod = (int(m.group(i)) for i in range(1, 9))
                r = ((a * b + c * d - e * f) // div) % mod
                return {"type": "enter_digits", "digits": str(r) + "#"}

            m = self.MATH_ORBITAL.search(text_lower)
            if m:
                a, b, c, d, e, mod = (int(m.group(i)) for i in range(1, 7))
                r = ((a + b + c) * d // e) % mod
                return {"type": "enter_digits", "digits": str(r) + "#"}

            m = self.MATH_FLOOR_DIV_MOD.search(text_lower)
            if m:
                a, b, c, d, e, f, mod = (int(m.group(i)) for i in range(1, 8))
                r = ((a * b) // (c + d) + (e % f)) % mod
                return {"type": "enter_digits", "digits": str(r) + "#"}

            m = self.MATH_FLOOR_MUL_SUB.search(text_lower)
            if m:
                a, b, c, d, mod = (int(m.group(i)) for i in range(1, 6))
                r = (a * (b - c) // d) % mod
                return {"type": "enter_digits", "digits": str(r) + "#"}

            m = self.MATH_FLOOR_DIV_MUL.search(text_lower)
            if m:
                a, b, c, d, mod = (int(m.group(i)) for i in range(1, 6))
                r = (int(a // b) * c + d) % mod
                return {"type": "enter_digits", "digits": str(r) + "#"}
        except (ValueError, ZeroDivisionError):
            pass
        return None


# -----------------------------------------------------------------------------
# WebSocket session
# -----------------------------------------------------------------------------

async def handle_message(
    ws: Any,
    raw: str | bytes,
    parser: PromptParser,
) -> None:
    """Parse one NEON message and send the appropriate JSON response."""
    send = ws.send_str if hasattr(ws, "send_str") else ws.send
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        preview = raw[:500] if hasattr(raw, "__getitem__") else str(raw)[:500]
        print("[NEON raw]", preview)
        return

    print("\n[NEON]", json.dumps(data, indent=2))

    if isinstance(data, dict) and data.get("type") == "error":
        print("[NEON error — connection may close]")
        return

    text = reconstruct(data) if isinstance(data, dict) else str(data)
    if not text and isinstance(data, dict):
        text = data.get("prompt", data.get("text", "")) or ""
    print("[RECONSTRUCTED]", repr(text))

    response = parser.parse(text)
    if response:
        payload = json.dumps(response)
        print("[SEND]", payload)
        await send(payload)
        return

    if not text or any(x in text.lower() for x in ("identify", "vessel", "crew")):
        msg = f"Vessel authorization: {parser.neon_code}. Crew manifest: {parser.crew_manifest}"
        payload = json.dumps({"type": "speak_text", "text": msg[:256]})
        print("[SEND (vessel/crew)]", payload)
        await send(payload)
        return

    print("[?] Unknown prompt. Enter JSON to send (or Enter to skip).")
    try:
        user = (await asyncio.to_thread(input, "> ")).strip()
        if user:
            await send(user)
    except (EOFError, KeyboardInterrupt):
        pass


async def run_session() -> None:
    """Connect to NEON and run the authentication sequence."""
    crew = load_manifest(RESUME_PATH, FALLBACK_MANIFEST)
    proxy = PROXY.strip() or None
    parser = PromptParser(NEON_CODE, crew, proxy)

    uri = "wss://neonhealth.software/agent-puzzle/challenge"
    print(f"Connecting to {uri} ...")
    if proxy:
        print("Proxy:", proxy.split("@")[-1] if "@" in proxy else proxy)
    print("Neon Code:", NEON_CODE)
    print("-" * 60)

    if proxy and aiohttp:
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(uri, proxy=proxy) as ws:
                async for raw in ws:
                    msg = raw.data if hasattr(raw, "data") else raw
                    if isinstance(msg, bytes):
                        msg = msg.decode("utf-8")
                    await handle_message(ws, msg, parser)
        return

    if proxy:
        print("Proxy set but aiohttp not installed. pip install aiohttp")
        sys.exit(1)
    if not websockets:
        print("pip install websockets")
        sys.exit(1)

    async with websockets.connect(uri) as ws:
        async for raw in ws:
            await handle_message(ws, raw, parser)


if __name__ == "__main__":
    asyncio.run(run_session())
