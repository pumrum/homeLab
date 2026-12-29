#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "numpy",
#     "soundfile",
#     "mutagen",
#     "certifi",
# ]
# ///
"""
music_ripCheck.py: verify that a folder holding one audio CD's rip is bit-perfect,
then convert it to tagged Apple Lossless (.m4a) and prove the conversion is exact.

Usage:
    uv run music_ripCheck.py [FOLDER] [-o OUT_ROOT] [--verify-only] [--release MBID]
    (without FOLDER it asks for one; run with --help for every option)

FOLDER is one album, or a folder of albums at any depth, such as Artist/Album. Every
folder in it that has audio files is then checked as an album of its own, and the run
ends with a summary, which is also saved in OUT_ROOT/_reports.

Input: one folder per CD, as FLAC, WAV, AIFF, or Apple Lossless files, one file per
track or a single disc image with a cue sheet. Cue sheets, rip logs (XLD, EAC, and
CUERipper), and SFV files are used as evidence when present. Lossy files are listed
and ignored. Track order comes from track number tags or from the numbers in the file
names, which can have other text before them ("clean_01_title.flac").

What it does, in order (the source folder is only ever read, never changed):
  1. Intake:   SHA-256 of every file received; pick the best complete lossless set
               and check any other lossless copies against it.
  2. Inspect:  44.1 kHz / 16-bit / stereo, whole CD sectors, FLAC's internal
               MD5 (for FLAC files) matches the decoded audio, track order,
               existing tags.
  3. Disc IDs: rebuild the disc layout from track lengths, plus any gap before
               track 1 that a log or cue sheet records; compute the AccurateRip,
               freedb, MusicBrainz, and CUETools (CTDB) IDs.
  4. Verify:   AccurateRip v1/v2 checksums for every track, with a read-offset
               scan (rips from other drives are often a few samples off), and
               a second opinion from the CUETools database. A failed or weak
               match is retried with known gaps before track 1, and so is a
               good one if the best CUETools match has a gap. Checksums in
               rip logs are compared with the audio as it is now.
  5. Decide:   continue only if every track matches AccurateRip. If AccurateRip
               has no result, a full CUETools match is accepted, or a clean
               rip log with --trust-log. A rejection gets a detailed diagnosis,
               including signs of MP3, a volume change (normalization), or a
               rip of a burned copy.
  6. Identify: MusicBrainz release, then CTDB's copy of its metadata, then the
               cue sheet or the files' own tags (flagged for review).
  7. Convert:  fresh Apple Lossless files built from the decoded audio (so none
               of the old tags carry over), new tags, cover art.
  8. Recheck:  decode every .m4a and compare its audio MD5 with the source's.
  9. Report:   .txt and .json in OUT_ROOT/_reports, also copied into the
               converted album's folder.

Requirements: the dependency list in the block at the top of this file.
`uv run music_ripCheck.py ...` reads it and installs them in a cached environment
(no requirements.txt needed). Any venv with those four packages also works:
`python music_ripCheck.py ...`.
Encoding uses macOS's built-in `afconvert`; ffmpeg is used instead if
afconvert is not present (e.g. on Linux).
"""

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib

import numpy as np
import soundfile as sf
from mutagen.flac import FLAC
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm

try:  # python.org builds on macOS ship without CA certificates; certifi supplies them
    import certifi
    SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())
except ImportError:
    SSL_CONTEXT = ssl.create_default_context()

TOOL = "music_ripCheck"
VERSION = "2.6"
USER_AGENT = f"{TOOL}/{VERSION} (personal CD collection tool)"
SECTOR = 588                    # stereo samples per CD sector
MASK = 0xFFFFFFFF
AR_EDGE = (2352 * 5) // 4       # AccurateRip ignores this edge of first/last track
# CUETools database track CRCs: track 1 skips its first 10 sectors (5880 samples);
# the final track stops at the last multiple of 5880 samples that is at least 5880
# samples before the end of the disc. Determined by matching real CTDB entries
# on two discs. CTDB is a second opinion here; AccurateRip is the verdict.
CTDB_STRIDE = 10 * SECTOR
BURN_GAP = 2 * 75                # sectors of silence that CD burning software adds between tracks
RARE = 10                       # below this many submissions, a disc layout may not be the normal CD
DEFAULT_MAX_OFFSET = 3000       # samples; real drive offsets fall well inside this


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

class Rejected(Exception):
    """The album failed a check; nothing is converted."""


QUIET = False                   # set while checking many albums: only their results are printed


def log(msg=""):
    if not QUIET:
        print(msg, flush=True)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def safe_name(s, limit=120):
    s = re.sub(r'[/\\:*?"<>|\x00-\x1f]', "_", s).strip().strip(".")
    return (s or "_")[:limit]


def tag1(tags, key):
    if not tags:
        return None
    v = tags.get(key)
    return v[0] if v else None


class Net:
    """HTTP GET with an optional on-disk cache (handy for re-runs and tests)."""

    def __init__(self, cache_dir=None, offline=False):
        self.cache_dir = cache_dir
        self.offline = offline
        self._last_mb = 0.0
        self._ctdb_down = False
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)

    def _cache_path(self, url):
        return os.path.join(self.cache_dir, hashlib.sha1(url.encode()).hexdigest()[:16] + ".bin")

    def get(self, url, accept=None):
        """Returns bytes, or None for 404. Raises on other failures."""
        if self.cache_dir:
            cp = self._cache_path(url)
            if os.path.exists(cp):
                with open(cp, "rb") as f:
                    data = f.read()
                return None if data == b"__404__" else data
        if self.offline:
            raise RuntimeError("offline and not cached")
        if "musicbrainz.org" in url:  # MusicBrainz asks for <= 1 request/second
            wait = 1.1 - (time.time() - self._last_mb)
            if wait > 0:
                time.sleep(wait)
            self._last_mb = time.time()
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        if accept:
            req.add_header("Accept", accept)
        # CUETools has long outages. Once it has failed, later albums give it one short try each.
        is_ctdb = "db.cuetools.net" in url
        hurry = is_ctdb and self._ctdb_down
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=10 if hurry else 30, context=SSL_CONTEXT) as r:
                    data = r.read()
                self._ctdb_down = self._ctdb_down and not is_ctdb
                break
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    data = None
                    break
                if e.code in (429, 500, 502, 503, 504) and attempt < 3 and not hurry:
                    time.sleep(2 * (attempt + 1))  # busy server: wait 2, 4, 6 seconds
                    continue
                self._ctdb_down = self._ctdb_down or is_ctdb
                raise
            except (urllib.error.URLError, TimeoutError, OSError):
                if attempt < 2 and not hurry:  # timeouts and dropped connections: two more tries
                    time.sleep(2 * (attempt + 1))
                    continue
                self._ctdb_down = self._ctdb_down or is_ctdb
                raise
        if self.cache_dir:
            with open(self._cache_path(url), "wb") as f:
                f.write(b"__404__" if data is None else data)
        return data


# --------------------------------------------------------------------------
# 1-2. Intake and inspection
# --------------------------------------------------------------------------

def leading_number(name):
    m = re.match(r"\s*(\d{1,3})", name)
    return int(m.group(1)) if m else None


def parse_tracknumber(v):
    if not v:
        return None
    m = re.match(r"\s*(\d+)", v)
    return int(m.group(1)) if m else None


def describe_numbering(nums):
    """Plain-language description of what is wrong with a list of track numbers."""
    if None in nums:
        return "%d of %d files have no number" % (nums.count(None), len(nums))
    s = sorted(nums)
    parts = ["numbers found: " + compact_ranges(s)]
    missing = [k for k in range(1, max(s) + 1) if k not in s]
    dups = sorted({k for k in s if s.count(k) > 1})
    if missing:
        parts.append("missing: " + compact_ranges(missing))
    if dups:
        parts.append("duplicated: " + compact_ranges(dups))
    return "; ".join(parts)


def tracks_phrase(nums):
    nums = sorted(set(nums))
    return ("Track " if len(nums) == 1 else "Tracks ") + compact_ranges(nums)


def compact_ranges(nums):
    nums = sorted(set(nums))
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f"{nums[i]}-{nums[j]}")
        i = j + 1
    return ", ".join(out)


AUDIO_KINDS = {".flac": "FLAC", ".wav": "WAV", ".aif": "AIFF", ".aiff": "AIFF", ".m4a": "M4A", ".mp4": "M4A"}
LOSSY_EXTS = (".mp3", ".ogg", ".opus", ".aac", ".wma", ".mpc", ".m4b", ".mp2")
SOURCE_PREFERENCE = ["FLAC", "WAV", "AIFF", "ALAC"]   # closest to what a ripper writes first


def embedded_numbers(names):
    """Track numbers that come after other text in the file names, like "clean_01_title.flac",
    "Artist - 01 - Title.flac", or "1-01 Title.flac". Compares the same number position (first,
    second, ..., last) across all the files, so a number in a title or artist name is not mistaken
    for the track number. Returns (numbers, complete, reason): complete means they are exactly
    1 to n, and if not, numbers is the closest position, for the error message."""
    n = len(names)
    want = list(range(1, n + 1))
    stems = [os.path.splitext(x)[0] for x in names]
    found = [list(re.finditer(r"(?<![0-9])[0-9]{1,3}(?![0-9])", x)) for x in stems]
    shared = min(len(f) for f in found)
    if not shared:
        return [int(f[0].group()) if f else None for f in found], False, None
    for k in range(shared):
        nums = [int(f[k].group()) for f in found]
        if len({x[:f[k].start()] for x, f in zip(stems, found)}) > 1:
            break
        if sorted(nums) == want:
            return nums, True, None  # the same text comes before every number: no doubt
        if n > 1 and len(set(nums)) == n:
            return nums, False, None  # clearly the track numbers, but some are missing
    full, partial = [], []
    for k in list(range(shared)) + [-j for j in range(1, shared + 1)]:
        nums = [int(f[k].group()) for f in found]
        if sorted(nums) != want:
            partial.append(nums)
        elif nums not in full:
            full.append(nums)
    if len(full) == 1:
        return full[0], True, None
    if full:
        return full[0], False, "the file names contain more than one set of numbers that could be the track numbers"
    return max(partial, key=lambda x: len(set(x))), False, None


def try_order(names, tagsets):
    """Track order from TRACKNUMBER tags and/or filename numbers (compared as integers, so 2
    comes before 10). A number at the start of the name is preferred; if those don't work,
    numbers after other text are tried. Returns (order, note) or (None, reason)."""
    n = len(names)
    want = list(range(1, n + 1))
    by_tag = [parse_tracknumber((t or {}).get("tracknumber")) for t in tagsets]
    by_name = [leading_number(x) for x in names]
    tag_ok = None not in by_tag and sorted(by_tag) == want
    name_ok = None not in by_name and sorted(by_name) == want
    where, unclear = "", None
    # Different numbers at the start of every name are the track numbers, even if some are missing.
    if not name_ok and not tag_ok and (None in by_name or len(set(by_name)) < n):
        numbers, name_ok, unclear = embedded_numbers(names)
        if name_ok or None in by_name:
            by_name = numbers
        if name_ok:
            where = " (after other text in the names)"
    if tag_ok and name_ok and by_tag != by_name:
        bad = [f"{x} (tag {a})" for x, a, b in zip(names, by_tag, by_name) if a != b]
        return None, "track number tags and file name numbers disagree: " + ", ".join(bad[:5])
    if tag_ok:
        key, note = by_tag, "Track order taken from track number tags" + (" (file names agree)." if name_ok else ".")
    elif name_ok:
        key, note = by_name, f"Track order taken from file name numbers{where}."
    elif unclear:
        return None, f"could not put the {n} files in order as tracks 1-{n}: {unclear}"
    else:
        return None, (f"could not put the {n} files in order as tracks 1-{n} (file names: "
                      f"{describe_numbering(by_name)}; track number tags: {describe_numbering(by_tag)})")
    return sorted(range(n), key=lambda i: key[i]), note


def probe(path):
    """Format, stream properties and tags of one audio file, without decoding it."""
    ext = os.path.splitext(path)[1].lower()
    p = {"path": path, "file": os.path.basename(path), "kind": AUDIO_KINDS.get(ext), "tags": {},
         "old_tags": {}, "stored_md5": None, "samples": None, "lossless": True, "embedded_cuesheet": False}
    try:
        if p["kind"] == "FLAC":
            f = FLAC(path)
            i = f.info
            p.update(sample_rate=i.sample_rate, bits=i.bits_per_sample, channels=i.channels,
                     samples=i.total_samples, embedded_cuesheet=f.cuesheet is not None,
                     stored_md5=("%032x" % i.md5_signature) if i.md5_signature else None)
            if f.tags:
                p["old_tags"] = {k: v for k, v in f.tags.items()}
                p["tags"] = {k.lower(): v[0] for k, v in f.tags.items() if v}
        elif p["kind"] in ("WAV", "AIFF"):
            i = sf.info(path)
            p.update(sample_rate=i.samplerate, channels=i.channels, samples=i.frames,
                     bits={"PCM_16": 16, "PCM_24": 24, "PCM_32": 32, "PCM_S8": 8, "PCM_U8": 8}.get(i.subtype),
                     subtype=i.subtype)
        elif p["kind"] == "M4A":
            m = MP4(path)
            i = m.info
            codec = getattr(i, "codec", "") or ""
            p["codec"] = codec
            p["kind"] = "ALAC" if codec.startswith("alac") else "AAC"
            p["lossless"] = p["kind"] == "ALAC"
            p.update(sample_rate=i.sample_rate, channels=i.channels, bits=getattr(i, "bits_per_sample", 16) or 16)
            t = m.tags or {}
            tags = {}
            if "trkn" in t:
                tags["tracknumber"] = str(t["trkn"][0][0])
            if "disk" in t:
                tags["discnumber"] = str(t["disk"][0][0])
            for k, key in (("\xa9alb", "album"), ("\xa9ART", "artist"), ("aART", "albumartist"), ("\xa9nam", "title"),
                           ("\xa9day", "date")):
                if k in t:
                    tags[key] = str(t[k][0])
            p["tags"] = tags
            p["old_tags"] = {key: [v] for key, v in tags.items()}
    except Exception as e:
        p["error"] = str(e)
    return p


def decode_file(p, tmpdir):
    """Decode to one uint32 per stereo sample (left | right << 16)."""
    if p["kind"] in ("FLAC", "WAV", "AIFF"):
        data, _ = sf.read(p["path"], dtype="int16", always_2d=True)
    else:
        wav = os.path.join(tmpdir, "dec.wav")
        if shutil.which("afconvert"):
            cmd = ["afconvert", "-f", "WAVE", "-d", "LEI16", p["path"], wav]
        else:
            cmd = ["ffmpeg", "-v", "error", "-y", "-i", p["path"], "-map", "0:a:0", "-c:a", "pcm_s16le", wav]
        subprocess.run(cmd, check=True)
        data, _ = sf.read(wav, dtype="int16", always_2d=True)
        os.remove(wav)
    data = np.ascontiguousarray(data).astype("<i2", copy=False)
    return data.view("<u4").reshape(-1)


def read_text(path):
    """Logs and cue sheets come as UTF-8, UTF-16 (EAC) or old Windows code pages."""
    with open(path, "rb") as f:
        raw = f.read()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8", errors="replace")
    if raw[1:200:2].count(0) > 50:  # UTF-16 without a byte-order mark
        return raw.decode("utf-16-le", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def msf_to_frames(s):
    m, sec, fr = (int(x) for x in s.split(":"))
    return (m * 60 + sec) * 75 + fr


def parse_cue(path):
    """Tracks with their file, INDEX points (in CD frames), PREGAP, ISRC; plus CATALOG and DISCID."""
    cue = {"file": os.path.basename(path), "tracks": [], "files": [], "catalog": None, "discid": None,
           "title": None, "performer": None, "date": None}
    cur_file, cur = None, None
    for line in read_text(path).splitlines():
        s = line.strip()
        up = s.upper()
        if up.startswith("REM DISCID"):
            cue["discid"] = s.split()[-1].lower()
        elif up.startswith("CATALOG"):
            cue["catalog"] = s.split()[-1]
        elif up.startswith("FILE"):
            m = re.match(r'FILE\s+"(.*)"\s+\S+', s, re.I) or re.match(r"FILE\s+(\S+)\s+\S+", s, re.I)
            cur_file = os.path.basename(m.group(1).replace("\\", "/")) if m else None
            cue["files"].append(cur_file)
        elif up.startswith("TRACK"):
            parts = s.split()
            cur = {"number": int(parts[1]), "type": parts[2].upper() if len(parts) > 2 else "AUDIO",
                   "file": cur_file, "index": {}, "index_file": {}, "pregap": 0, "isrc": None, "flags": ""}
            cue["tracks"].append(cur)
        elif cur and up.startswith("INDEX"):
            parts = s.split()
            cur["index"][int(parts[1])] = msf_to_frames(parts[2])
            cur["index_file"][int(parts[1])] = cur_file
        elif cur and up.startswith("PREGAP"):
            cur["pregap"] = msf_to_frames(s.split()[1])
        elif cur and up.startswith("ISRC"):
            cur["isrc"] = s.split()[1]
        elif cur and up.startswith("FLAGS"):
            cur["flags"] = s[5:].strip()
        elif up.startswith("TITLE") or up.startswith("PERFORMER"):
            m = re.match(r'(\w+)\s+"?(.*?)"?\s*$', s)
            if m and m.group(2):
                key = m.group(1).lower()
                (cur if cur else cue)[key] = m.group(2)
        elif up.startswith("REM DATE") and not cur:
            cue["date"] = s.split(None, 2)[2].strip('"') if len(s.split()) > 2 else None
    return cue


def parse_log(path):
    """XLD or EAC extraction log: ripper, drive, offset, mode, TOC, per-track checksums and errors."""
    text = read_text(path)
    lg = {"file": os.path.basename(path), "ripper": None, "tracks": {}, "toc": []}
    first = text.lstrip().splitlines()[0] if text.strip() else ""
    if "X Lossless Decoder" in first or "XLD extraction logfile" in text:
        lg["ripper"] = first.strip()
    elif "Exact Audio Copy" in text[:500] or "EAC extraction logfile" in text:
        lg["ripper"] = next((l.strip() for l in text.splitlines() if "Exact Audio Copy" in l), "Exact Audio Copy")
    elif "CUERipper" in text[:500]:
        lg["ripper"] = next((l.strip() for l in text.splitlines() if "CUERipper" in l), "CUERipper")
    else:
        return None

    def field(*pats):
        for pat in pats:
            m = re.search(pat, text, re.I | re.M)
            if m:
                return m.group(1).strip()
        return None

    lg["drive"] = field(r"^Used drive\s*:\s*(.+)$")
    if lg["drive"]:
        lg["drive"] = re.sub(r"\s+Adapter:.*$", "", lg["drive"])
        lg["drive"] = re.sub(r"\s{2,}", " ", lg["drive"]).strip()
    off = field(r"^Read offset correction\s*:\s*(-?\d+)")
    lg["read_offset"] = int(off) if off is not None else None
    lg["mode"] = field(r"^Ripper mode\s*:\s*(.+)$", r"^Read mode\s*:\s*(.+)$")
    lg["gaps"] = field(r"^Gap status\s*:\s*(.+)$", r"^Gap handling\s*:\s*(.+)$")
    lg["media"] = field(r"^Media type\s*:\s*(.+)$")
    lg["ar_discid"] = field(r"AccurateRip Summary \(DiscID:\s*([0-9a-f-]+)\)")
    lg["signed"] = bool(re.search(r"==== Log checksum|BEGIN XLD SIGNATURE", text))
    lg["range_rip"] = bool(re.search(r"^Range status and errors", text, re.M))
    rng = re.search(r"Range status and errors.*?Copy CRC\s+([0-9A-F]{8})", text, re.S | re.I)
    lg["range_crc"] = rng.group(1).lower() if rng else None
    for m in re.finditer(r"^\s*(\d+)\s*\|\s*[\d:.]+\s*\|\s*[\d:.]+\s*\|\s*(\d+)\s*\|\s*(\d+)\s*$", text, re.M):
        lg["toc"].append({"track": int(m.group(1)), "start": int(m.group(2)), "end": int(m.group(3))})
    parts = re.split(r"^Track\s+(\d+)\s*$", text, flags=re.M)
    for num, body in zip(parts[1::2], parts[2::2]):
        t = {}

        def grab(key, *pats):
            for pat in pats:
                m = re.search(pat, body, re.I | re.M)
                if m:
                    t[key] = m.group(1).strip()
                    return
        grab("crc", r"CRC32 hash\s*:\s*([0-9A-F]{8})", r"Copy CRC\s+([0-9A-F]{8})")
        grab("crc_skip_zero", r"CRC32 hash \(skip zero\)\s*:\s*([0-9A-F]{8})")
        grab("test_crc", r"Test CRC\s+([0-9A-F]{8})", r"CRC32 hash \(test run\)\s*:\s*([0-9A-F]{8})")
        grab("ar_v1", r"AccurateRip v1 signature\s*:\s*([0-9A-F]{8})")
        grab("ar_v2", r"AccurateRip v2 signature\s*:\s*([0-9A-F]{8})")
        grab("ar_result", r"->\s*(Accurately ripped.*|Rip may not be accurate.*|Track not present.*)$",
             r"^\s*(Accurately ripped.*|Cannot be verified as accurate.*|Track not present.*)$")
        grab("filename", r"Filename\s*:?\s*(.+)$")
        for key, pat in (("read_errors", r"Read error\s*:\s*(\d+)"), ("damaged", r"Damaged sector count\s*:\s*(\d+)"),
                         ("retries", r"Retry sector count\s*:\s*(\d+)"), ("jitter", r"Jitter error.*?:\s*(\d+)")):
            m = re.search(pat, body, re.I)
            if m:
                t[key] = int(m.group(1))
        t["suspicious"] = len(re.findall(r"Suspicious position", body, re.I))
        for k in ("crc", "crc_skip_zero", "test_crc", "ar_v1", "ar_v2"):
            if k in t:
                t[k] = t[k].lower()
        lg["tracks"][int(num)] = t
    lg["no_errors_line"] = bool(re.search(r"^No errors occurr?ed", text, re.M | re.I))
    return lg


def parse_sfv(path):
    out = []
    for line in read_text(path).splitlines():
        s = line.strip()
        if not s or s.startswith(";"):
            continue
        m = re.match(r"(.+?)\s+([0-9A-Fa-f]{8})$", s)
        if m:
            out.append((os.path.basename(m.group(1).replace("\\", "/")), m.group(2).lower()))
    return out


def crc32_file(path):
    c = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            c = zlib.crc32(chunk, c)
    return "%08x" % c


def intake(album_dir, report):
    """Inventory the folder, choose the best lossless source, decode it, and gather the cue,
    log and SFV evidence. Returns (tracks, pcm, evidence)."""
    problems, notes = report["problems"], report["notes"]
    entries = sorted(os.listdir(album_dir))
    files = [e for e in entries if os.path.isfile(os.path.join(album_dir, e)) and not e.startswith(".")]
    report["intake"] = {
        "folder": os.path.abspath(album_dir),
        "files": [{"name": e, "bytes": os.path.getsize(os.path.join(album_dir, e)),
                   "sha256": sha256_file(os.path.join(album_dir, e))} for e in files],
    }
    low = {e: e.lower() for e in files}
    cue_files = [e for e in files if low[e].endswith(".cue")]
    log_files = [e for e in files if low[e].endswith(".log")]
    sfv_files = [e for e in files if low[e].endswith(".sfv")]
    lossy = [e for e in files if low[e].endswith(LOSSY_EXTS)]
    probes = [probe(os.path.join(album_dir, e)) for e in files if os.path.splitext(low[e])[1] in AUDIO_KINDS]
    lossy += [p["file"] for p in probes if p["kind"] == "AAC"]
    broken = [p for p in probes if p.get("error")]
    probes = [p for p in probes if p["lossless"] and not p.get("error")]
    ev = {"cues": [], "logs": [], "sfv": []}
    for c in cue_files:
        try:
            ev["cues"].append(parse_cue(os.path.join(album_dir, c)))
        except Exception as e:
            notes.append(f"Could not read cue sheet {c}: {e}")
    for lgf in log_files:
        try:
            parsed = parse_log(os.path.join(album_dir, lgf))
            if parsed:
                ev["logs"].append(parsed)
            else:
                notes.append(f"{lgf} is not a recognized rip log (XLD, EAC or CUERipper); ignored.")
        except Exception as e:
            notes.append(f"Could not read log {lgf}: {e}")
    src = {"sets": [], "lossy_ignored": sorted(set(lossy)), "unreadable": [p["file"] for p in broken],
           "cue_sheets": cue_files, "logs": log_files, "sfv": sfv_files}
    report["sources"] = src
    for p in broken:
        notes.append(f"Could not read {p['file']}: {p['error']}")
    if lossy:
        notes.append(f"Lossy files ignored ({len(set(lossy))}): they cannot be verified as CD audio.")

    # Group the lossless files by format and try each as a full track set.
    groups = {}
    for p in probes:
        groups.setdefault(p["kind"], []).append(p)
    candidates = []
    reasons = []
    for kind in SOURCE_PREFERENCE:
        g = groups.get(kind)
        if not g:
            continue
        # A single file described by a multi-track cue sheet is a whole-disc image.
        if len(g) == 1:
            cue = next((c for c in ev["cues"] if len([t for t in c["tracks"] if t["type"] == "AUDIO"]) > 1
                        and set(c["files"]) <= {g[0]["file"]}), None)
            if cue:
                candidates.append({"kind": kind, "image": True, "files": g, "cue": cue})
                src["sets"].append({"format": kind, "files": 1, "status": f"disc image split by {cue['file']}"})
                continue
        order, msg = try_order([p["file"] for p in g], [p["tags"] for p in g])
        if order is None:
            reasons.append(f"{kind} files: {msg}")
            src["sets"].append({"format": kind, "files": len(g), "status": "unusable: " + msg})
        else:
            candidates.append({"kind": kind, "image": False, "files": [g[i] for i in order], "note": msg})
            src["sets"].append({"format": kind, "files": len(g), "status": "complete track set"})
    if not candidates:
        if not probes:
            problems.append("No lossless audio found (FLAC, WAV, AIFF, or Apple Lossless)." +
                            (" Only lossy files are present." if lossy else ""))
            raise Rejected("no lossless audio")
        for r in reasons:
            problems.append("Could not use the " + r + ".")
        listed = set()
        for c in ev["cues"]:
            listed |= {f for f in c["files"] if f}
        for s in sfv_files:
            listed |= {n for n, _ in parse_sfv(os.path.join(album_dir, s))}
        for e in files:
            if low[e].endswith((".m3u", ".m3u8")):
                listed |= {os.path.basename(l.strip().replace("\\", "/")) for l in read_text(os.path.join(album_dir, e)).splitlines()
                           if l.strip() and not l.startswith("#")}
        missing = sorted(x for x in listed if x not in entries and os.path.splitext(x.lower())[1] in AUDIO_KINDS)
        if missing:
            problems.append("The release's own playlist/checksum/cue files list files that are not here: "
                            + ", ".join(missing[:6]) + ("..." if len(missing) > 6 else ""))
        for e in entries:
            pth = os.path.join(album_dir, e)
            if os.path.isdir(pth) and not e.startswith("."):
                k = sum(1 for x in os.listdir(pth) if os.path.splitext(x.lower())[1] in AUDIO_KINDS)
                if k:
                    problems.append(f'Subfolder "{e}" contains {k} audio files; it may hold the complete set. '
                                    f"Try running {TOOL} on that folder.")
        raise Rejected("incomplete or unnumbered tracks")

    primary = candidates[0]
    src["primary"] = primary["kind"] + (" image" if primary["image"] else "")
    if primary.get("note"):
        notes.append(primary["note"])
    if len(candidates) > 1:
        notes.append(f"Using the {primary['kind']} files as the source; other copies are checked against them.")
    for p in primary["files"]:
        if (p.get("sample_rate"), p.get("bits"), p.get("channels")) != (44100, 16, 2):
            problems.append(f"{p['file']}: {p.get('sample_rate')} Hz / {p.get('bits')}-bit / {p.get('channels')} ch "
                            "is not CD audio (44100 / 16 / 2).")
    if problems:
        raise Rejected("not CD audio")
    tags_all = [p["tags"] for p in primary["files"]]
    albums = {t.get("album") for t in tags_all} - {None}
    discs = {t.get("discnumber") for t in tags_all} - {None}
    if len(albums) > 1:
        notes.append(f"Warning: files have different album tags: {sorted(albums)}")
    if len(discs) > 1:
        problems.append(f"Files carry several disc numbers {sorted(discs)}; multi-disc sets are not handled.")
        raise Rejected("multi-disc")

    tracks, pcm = [], []
    with tempfile.TemporaryDirectory() as tmp:
        for p in primary["files"]:
            arr = decode_file(p, tmp)
            md5 = hashlib.md5(arr.tobytes()).hexdigest()
            p["decoded_md5"] = md5
            p["md5_ok"] = None if not p["stored_md5"] else (md5 == p["stored_md5"])
            if p["md5_ok"] is False:
                problems.append(f"{p['file']}: decoded audio does not match the FLAC's own MD5 (file damaged).")
            pcm.append(arr)
        if primary["image"]:
            pcm, cue_note = split_image(pcm[0], primary["cue"], report)
            if cue_note:
                notes.append(cue_note)
            base = primary["files"][0]
            for i in range(len(pcm)):
                tracks.append({"track": i + 1, "file": f"{base['file']} (track {i + 1})", "kind": base["kind"],
                               "samples": len(pcm[i]), "old_tags": {}, "md5_ok": base["md5_ok"],
                               "decoded_md5": hashlib.md5(pcm[i].tobytes()).hexdigest(),
                               "whole_sectors": len(pcm[i]) % SECTOR == 0, "embedded_cuesheet": False})
        else:
            for i, p in enumerate(primary["files"], 1):
                tracks.append({"track": i, "file": p["file"], "kind": p["kind"], "samples": len(pcm[i - 1]),
                               "old_tags": p["old_tags"], "flac_md5": p["stored_md5"], "md5_ok": p["md5_ok"],
                               "decoded_md5": p["decoded_md5"], "whole_sectors": len(pcm[i - 1]) % SECTOR == 0,
                               "embedded_cuesheet": p["embedded_cuesheet"]})
                log(f"  decoded track {i:2d}  {len(pcm[i - 1]) / 44100 / 60:5.2f} min  {p['kind']}"
                    + ("" if p["md5_ok"] is None else f"  MD5 {'ok' if p['md5_ok'] else 'MISMATCH'}"))
        # Other complete copies in the folder must be bit-identical to the source.
        for other in candidates[1:]:
            if other["image"] or len(other["files"]) != len(pcm):
                src.setdefault("copies", []).append({"format": other["kind"], "result": "not compared (different layout)"})
                continue
            diff = []
            for i, p in enumerate(other["files"]):
                try:
                    if hashlib.md5(decode_file(p, tmp).tobytes()).hexdigest() != tracks[i]["decoded_md5"]:
                        diff.append(i + 1)
                except Exception:
                    diff.append(i + 1)
            src.setdefault("copies", []).append({"format": other["kind"], "differs": diff,
                                                 "result": "identical" if not diff else "DIFFERENT"})
            if diff:
                report["review"].append(f"The {other['kind']} copies differ from the {primary['kind']} source on "
                                        f"{tracks_phrase(diff).lower()}; only the {primary['kind']} files were verified.")
            else:
                notes.append(f"The {other['kind']} copies are bit-identical to the {primary['kind']} source.")
                for i, p in enumerate(other["files"]):
                    if not tracks[i]["old_tags"] and p.get("old_tags"):
                        tracks[i]["old_tags"] = p["old_tags"]
                        tracks[i]["tags_from"] = p["file"]
    report["tracks"] = tracks
    if any(t.get("embedded_cuesheet") for t in tracks):
        notes.append("An embedded cue sheet is present; it is recorded but not used.")

    # SFV: are the files exactly as packaged?
    for s in sfv_files:
        rows = []
        for name, want in parse_sfv(os.path.join(album_dir, s)):
            pth = os.path.join(album_dir, name)
            if not os.path.isfile(pth):
                rows.append({"file": name, "result": "missing"})
                continue
            got = crc32_file(pth)
            t = next((t for t in tracks if t["file"] == name), None)
            if got == want:
                res = "ok"
            elif t is not None and t.get("md5_ok"):
                res = "changed"
            else:
                res = "CHANGED"
            rows.append({"file": name, "result": res, "track": t["track"] if t is not None else None})
        ev["sfv"].append({"file": s, "rows": rows})
    report["sfv"] = ev["sfv"]
    return tracks, pcm, ev


def split_image(arr, cue, report):
    """Cut a whole-disc image at each track's INDEX 01 (gaps stay with the track before,
    as AccurateRip expects). Audio before track 1's INDEX 01 is a hidden track and is left out."""
    tr = [t for t in cue["tracks"] if t["type"] == "AUDIO"]
    starts = [t["index"].get(1, 0) * SECTOR for t in tr]
    out = []
    for i, st in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(arr)
        out.append(arr[st:end])
    note = f"Disc image split into {len(out)} tracks using {cue['file']}."
    if starts[0] > 0:
        note += f" {starts[0] / SECTOR / 75:.2f} s of audio before track 1 (a hidden track) was left out."
        report["review"].append("The image has a hidden track before track 1; it is not part of the verified "
                                "tracks and is not converted.")
    return out, note


def layout_hints(ev, n):
    """Gap before track 1, from the log's table of contents or the cue sheet."""
    for lg in ev["logs"]:
        toc = [t for t in lg["toc"]]
        if len(toc) >= n and toc[0]["track"] == 1 and toc[0]["start"] > 0:
            return toc[0]["start"], f"the rip log's table of contents ({lg['file']})"
    for c in ev["cues"]:
        tr = [t for t in c["tracks"] if t["type"] == "AUDIO"]
        if tr and tr[0]["pregap"]:
            return tr[0]["pregap"], f"the cue sheet's PREGAP ({c['file']})"
        if tr and 0 in tr[0]["index"] and 1 in tr[0]["index"] and tr[0]["index_file"].get(0) == tr[0]["index_file"].get(1):
            gap = tr[0]["index"][1] - tr[0]["index"][0]
            if gap > 0 and len(c["files"]) > 1:
                return gap, f"the cue sheet's track 1 index points ({c['file']})"
    return 0, None


def check_logs(ev, pcm, ids, report):
    """Compare each log's per-track checksums with the audio as it is now."""
    n = len(pcm)
    out = []
    for lg in ev["logs"]:
        res = {"file": lg["file"], "ripper": lg["ripper"], "drive": lg.get("drive"),
               "read_offset": lg.get("read_offset"), "mode": lg.get("mode"), "gaps": lg.get("gaps"),
               "signed": lg.get("signed"), "tracks": [], "errors": 0}
        if lg.get("ar_discid"):
            ours = ids["accuraterip_id"][4:]
            res["ar_discid_matches"] = lg["ar_discid"].lower() == ours.lower()
        if lg.get("range_rip") and not lg["tracks"]:
            whole = np.concatenate(pcm)
            c = "%08x" % zlib.crc32(whole.tobytes())
            res["range_crc_matches"] = (c == lg.get("range_crc")) if lg.get("range_crc") else None
        for k in range(1, n + 1):
            t = lg["tracks"].get(k)
            if not t:
                res["tracks"].append({"track": k, "result": "not in log"})
                continue
            row = {"track": k}
            raw = pcm[k - 1].tobytes()
            if "crc" in t:
                c = "%08x" % zlib.crc32(raw)
                nz = np.frombuffer(raw, "<i2")
                cz = "%08x" % zlib.crc32(nz[nz != 0].tobytes())
                row["crc_match"] = t["crc"] in (c, cz)
            if "ar_v1" in t or "ar_v2" in t:
                v1, v2 = ar_checksums(pcm[k - 1], k == 1, k == n)
                row["ar_sig_match"] = ("%08x" % v1) == t.get("ar_v1") or ("%08x" % v2) == t.get("ar_v2")
            if t.get("test_crc") and t.get("crc"):
                row["test_copy_agree"] = t["test_crc"] == t["crc"]
            errs = sum(t.get(x, 0) for x in ("read_errors", "damaged")) + t.get("suspicious", 0)
            row["errors"] = errs
            res["errors"] += errs
            if t.get("ar_result"):
                row["ar_at_rip"] = t["ar_result"]
            matched = row.get("crc_match")
            row["result"] = ("matches log" if matched else "DIFFERS from log" if matched is False else "no checksum in log")
            res["tracks"].append(row)
        res["all_match"] = all(r.get("crc_match") for r in res["tracks"])
        res["clean"] = res["errors"] == 0 and all(r.get("test_copy_agree", True) for r in res["tracks"])
        secure = (lg.get("mode") or "").lower()
        res["secure"] = "secure" in secure or "paranoid" in secure or "cdparanoia" in secure
        out.append(res)
    report["logs"] = out
    return out


# --------------------------------------------------------------------------
# 3. Disc layout and IDs
# --------------------------------------------------------------------------

def ar_ids(offs, lead):
    """AccurateRip disc IDs and URL for a layout given as LBA track offsets and leadout."""
    n = len(offs)
    id1 = (sum(offs) + lead) & MASK
    id2 = (sum(max(o, 1) * (k + 1) for k, o in enumerate(offs)) + lead * (n + 1)) & MASK

    def digits(x):
        return sum(int(c) for c in str(x))

    cs = sum(digits((o + 150) // 75) for o in offs)
    freedb = ((cs % 255) << 24) | ((((lead + 150) // 75) - ((offs[0] + 150) // 75)) << 8) | n
    url = ("http://www.accuraterip.com/accuraterip/%x/%x/%x/dBAR-%03d-%08x-%08x-%08x.bin"
           % (id1 & 15, (id1 >> 4) & 15, (id1 >> 8) & 15, n, id1, id2, freedb))
    return "%03d-%08x-%08x-%08x" % (n, id1, id2, freedb), url, freedb


def disc_ids(lengths, pregap=0):
    """Layout rebuilt from track lengths. Track 1 starts at `pregap` sectors (0 unless
    the disc has a gap before track 1 that the rip left out); data tracks are not modeled."""
    n = len(lengths)
    offs = [pregap]
    for L in lengths[:-1]:
        offs.append(offs[-1] + L // SECTOR)
    lead = offs[-1] + lengths[-1] // SECTOR
    arid, arurl, freedb = ar_ids(offs, lead)
    s = "%02X%02X%08X" % (1, n, lead + 150) + "".join("%08X" % (o + 150) for o in offs) + "%08X" % 0 * (99 - n)
    mbid = base64.b64encode(hashlib.sha1(s.encode()).digest()).decode().translate(str.maketrans("+/=", "._-"))
    return {
        "lba_offsets": offs,
        "leadout": lead,
        "accuraterip_id": arid,
        "accuraterip_url": arurl,
        "freedb_id": "%08x" % freedb,
        "musicbrainz_discid": mbid,
        "musicbrainz_toc": " ".join(map(str, [1, n, lead + 150] + [o + 150 for o in offs])),
        "ctdb_toc": ":".join(map(str, offs + [lead])),
    }


class Disc:
    """The whole disc as one continuous stream of samples, read through the tracks.
    Reads outside the disc return silence, as a drive would for the overread area."""

    def __init__(self, pcm):
        self.pcm = pcm
        self.lengths = [len(p) for p in pcm]
        self.starts = np.cumsum([0] + self.lengths[:-1]).tolist()
        self.total = sum(self.lengths)

    def get(self, a, b):
        out = np.zeros(b - a, dtype=np.uint32)
        for st, arr in zip(self.starts, self.pcm):
            lo, hi = max(a, st), min(b, st + len(arr))
            if lo < hi:
                out[lo - a:hi - a] = arr[lo - st:hi - st]
        return out

    def track(self, i, offset=0):
        st = self.starts[i]
        return self.get(st + offset, st + offset + self.lengths[i])


# --------------------------------------------------------------------------
# 4. AccurateRip and CUETools database
# --------------------------------------------------------------------------

def ar_checksums(v, first, last):
    """AccurateRip v1 and v2 checksums of one track."""
    n = len(v)
    lo = AR_EDGE if first else 0
    hi = n - AR_EDGE if last else n
    v1 = v2 = 0
    step = 1 << 20
    for s in range(0, n, step):
        c = v[s:s + step].astype(np.uint64)
        m = np.arange(s + 1, s + 1 + len(c), dtype=np.uint64)
        sel = (m >= lo) & (m <= hi)
        p = c[sel] * m[sel]
        low = p & np.uint64(MASK)
        v1 += int(low.sum())
        v2 += int((low + (p >> np.uint64(32))).sum())
    return v1 & MASK, v2 & MASK


def parse_ar_bin(data, ntracks):
    """Returns, per track, a list of (crc, confidence, block_index).
    Each block is one set of results (typically one pressing, as v1 or v2 CRCs)."""
    per_track = [[] for _ in range(ntracks)]
    i = block = 0
    while i + 13 <= len(data):
        n = data[i]
        i += 13
        for t in range(n):
            conf = data[i]
            crc = int.from_bytes(data[i + 1:i + 5], "little")
            i += 9
            if t < ntracks and crc:
                per_track[t].append((crc, conf, block))
        block += 1
    return per_track


def scan_window_v1(disc, start, n, targets, max_off, first=False, last=False):
    """Slide an n-sample window starting near `start` across +/- max_off samples,
    updating the AccurateRip v1 sum in O(1) per step (first/last-track edge rules
    included). Returns [(offset, crc)] for windows whose checksum is in targets."""
    lo = AR_EDGE if first else 1
    hi = n - AR_EDGE if last else n
    w = disc.get(start - max_off, start + n + max_off + 1).astype(np.int64)
    k = np.arange(1, n + 1, dtype=np.uint64)
    sel = (k >= lo) & (k <= hi)
    seg = w[:n].astype(np.uint64)[sel]
    C = int(((seg * k[sel]) & np.uint64(MASK)).sum()) & MASK
    S = int(seg.sum()) & MASK
    hits = []
    for j in range(2 * max_off + 1):
        if C in targets:
            hits.append((j - max_off, C))
        a, b = int(w[j + lo - 1]), int(w[j + hi])
        C = (C - S - (lo - 1) * a + hi * b) & MASK
        S = (S - a + b) & MASK
    return hits


def scan_offsets_v1(disc, i, targets, max_off):
    return [off for off, _ in scan_window_v1(disc, disc.starts[i], disc.lengths[i], targets, max_off)]


def verify_at(disc, ar, offset):
    n = len(disc.lengths)
    rows = []
    for i in range(n):
        v1, v2 = ar_checksums(disc.track(i, offset), i == 0, i == n - 1)
        hits = []
        for crc, conf, block in ar[i]:
            if crc == v1:
                hits.append({"crc": "%08x" % crc, "confidence": conf, "version": "v1", "block": block})
            elif crc == v2:
                hits.append({"crc": "%08x" % crc, "confidence": conf, "version": "v2", "block": block})
        rows.append({"track": i + 1, "v1": "%08x" % v1, "v2": "%08x" % v2, "matches": hits,
                     "best_confidence": max((h["confidence"] for h in hits), default=0)})
    return rows


def accuraterip(disc, ids, net, max_off, report):
    res = {"url": ids["accuraterip_url"]}
    report["accuraterip"] = res
    try:
        data = net.get(ids["accuraterip_url"])
    except Exception as e:
        res["status"] = "UNREACHABLE"
        res["error"] = str(e)
        return res
    if not data:
        res["status"] = "NOT_IN_DATABASE"
        return res
    n = len(disc.lengths)
    ar = parse_ar_bin(data, n)
    res["_entries"] = ar  # removed before the report is saved
    res["entries_per_track"] = [len(x) for x in ar]

    # Find candidate read offsets using middle tracks (first/last have edge rules).
    candidates = {0: 0}
    middles = list(range(1, n - 1))
    if middles:
        k = len(middles)
        picks = sorted({middles[k // 4], middles[k // 2], middles[(3 * k) // 4], middles[-1]})
        for i in picks:
            targets = {crc for crc, _, _ in ar[i]}
            for off in scan_offsets_v1(disc, i, targets, max_off):
                candidates[off] = candidates.get(off, 0) + 1
    order = sorted(candidates, key=lambda o: (-candidates[o], abs(o)))[:8]
    if 0 not in order:
        order.append(0)

    tried = []
    for off in order:
        rows = verify_at(disc, ar, off)
        matched = sum(1 for r in rows if r["matches"])
        confs = sorted(r["best_confidence"] for r in rows if r["matches"])
        med = confs[len(confs) // 2] if confs else 0
        tried.append((off, matched, med, rows))
    tried.sort(key=lambda t: (-t[1], -t[2], abs(t[0])))
    off, matched, _, rows = tried[0]
    res["alignments"] = [{"offset": t[0], "tracks_matched": t[1], "typical_confidence": t[2],
                          "tracks": [r["track"] for r in t[3] if r["matches"]]}
                         for t in tried if t[1]][:6]
    res.update({"offset": off, "tracks_matched": matched, "tracks": rows})
    common = set.intersection(*[{h["block"] for h in r["matches"]} for r in rows]) if matched == n else set()
    res["same_pressing_all_tracks"] = bool(common)
    if matched == n:
        res["status"] = "PASS"
    elif matched:
        res["status"] = "PARTIAL"
    else:
        res["status"] = "NO_MATCH"
    return res


def ctdb(disc, ids, net, offset, max_off, report):
    url = ("http://db.cuetools.net/lookup2.php?version=3&ctdb=1&metadata=default&fuzzy=1&toc="
           + ids["ctdb_toc"])
    res = {"url": url}
    report["ctdb"] = res
    try:
        data = net.get(url)
    except Exception as e:
        res["status"] = "UNREACHABLE"
        res["error"] = str(e)
        return res, None
    if not data:
        res["status"] = "NOT_IN_DATABASE"
        return res, None
    ns = {"c": "http://db.cuetools.net/ns/mmd-1.0#"}
    root = ET.fromstring(data)
    meta = root.find("c:metadata", ns)
    res["_mb_ids"] = [m.get("id") for m in root.findall("c:metadata", ns)
                      if m.get("source") == "musicbrainz" and m.get("id")]
    n = len(disc.lengths)
    entries = []
    ours = [int(x) for x in ids["ctdb_toc"].split(":")]
    our_lens = [b - a for a, b in zip(ours, ours[1:])]
    for e in root.findall("c:entry", ns):
        crcs = (e.get("trackcrcs") or "").split()
        try:
            toc = [int(x) for x in (e.get("toc") or "").split(":")]
        except ValueError:
            continue
        # Same disc if every track has the same length; a different start means a pregap.
        if len(crcs) == n and [b - a for a, b in zip(toc, toc[1:])] == our_lens:
            entries.append({"id": e.get("id"), "confidence": int(e.get("confidence", 0)),
                            "crcs": [int(c, 16) for c in crcs], "pregap": toc[0] - ours[0]})
    res["pregap_layouts"] = sorted({e["pregap"] for e in entries if e["pregap"] > 0},
                                   key=lambda p: -sum(e["confidence"] for e in entries if e["pregap"] == p))
    res["entries"] = len(entries)
    res["top_confidence"] = max((e["confidence"] for e in entries), default=0)
    res["total_confidence_all_entries"] = sum(x["confidence"] for x in entries)
    if not entries:
        res["status"] = "NOT_IN_DATABASE"
        return res, meta

    # CTDB entries can be stored at a different read offset than AccurateRip's,
    # so find candidate offsets by scanning middle tracks for any entry's CRC.
    candidates = {}
    middles = list(range(1, n - 1))
    if middles:
        k = len(middles)
        for i in sorted({middles[k // 4], middles[k // 2], middles[(3 * k) // 4]}):
            targets = {e["crcs"][i] for e in entries if e["confidence"] >= 2} or {e["crcs"][i] for e in entries}
            for off in scan_offsets_crc(disc, i, targets, max_off):
                candidates[off] = candidates.get(off, 0) + 1
    order = sorted(candidates, key=lambda o: (-candidates[o], abs(o)))[:6]
    for must in (offset, 0):
        if must not in order:
            order.append(must)

    best = {}  # entry id -> (tracks matched, offset, matching track numbers)
    for off in order:
        mine = ctdb_track_crcs(disc, off)
        for e in entries:
            which = [k + 1 for k, (a, b) in enumerate(zip(mine, e["crcs"])) if a == b]
            if len(which) > best.get(e["id"], (-1, 0, []))[0]:
                best[e["id"]] = (len(which), off, which)
    rows = sorted(({"id": e["id"], "confidence": e["confidence"], "tracks_matched": best[e["id"]][0],
                    "offset": best[e["id"]][1], "tracks": best[e["id"]][2], "pregap": e["pregap"]}
                   for e in entries),
                  key=lambda x: (-(x["tracks_matched"] == n), -x["confidence"], -x["tracks_matched"]))
    full = [r for r in rows if r["tracks_matched"] == n]
    res["best"] = rows[0]
    res["matching_confidence"] = sum(r["confidence"] for r in full)
    if full:
        res["status"] = "PASS"
    elif rows[0]["tracks_matched"] or any(r["tracks_matched"] for r in rows):
        res["status"] = "PARTIAL"
        res["best"] = max(rows, key=lambda r: (r["tracks_matched"], r["confidence"]))
        top = max(rows, key=lambda r: r["confidence"])
        if top is not res["best"] and top["tracks_matched"]:
            res["main_entry"] = top
    else:
        res["status"] = "NO_MATCH"
    return res, meta


def ctdb_track_crcs(disc, offset):
    n = len(disc.lengths)
    end = ((disc.total - CTDB_STRIDE) // CTDB_STRIDE) * CTDB_STRIDE
    out = []
    for i in range(n):
        a = disc.starts[i]
        b = a + disc.lengths[i]
        if i == 0:
            a += CTDB_STRIDE
        if i == n - 1:
            b = end
        out.append(crc_range(disc, a + offset, b + offset))
    return out


def crc_range(disc, a, b, crc=0):
    step = 1 << 20
    for s in range(a, b, step):
        crc = zlib.crc32(disc.get(s, min(b, s + step)).astype("<u4", copy=False).tobytes(), crc)
    return crc


def _gf2_times(mat, vec):
    s = i = 0
    while vec:
        if vec & 1:
            s ^= mat[i]
        vec >>= 1
        i += 1
    return s


def _gf2_square(mat):
    return [_gf2_times(mat, mat[k]) for k in range(32)]


def _crc_zeros_operator(nbytes):
    """Matrix that advances a CRC-32 over nbytes zero bytes (as in zlib's crc32_combine)."""
    op = [0xEDB88320] + [1 << k for k in range(31)]   # one zero bit
    for _ in range(3):                                # 2, 4, 8 bits
        op = _gf2_square(op)
    res = [1 << k for k in range(32)]
    while nbytes:
        if nbytes & 1:
            res = [_gf2_times(op, res[k]) for k in range(32)]
        nbytes >>= 1
        if nbytes:
            op = _gf2_square(op)
    return res


def scan_offsets_crc(disc, i, targets, max_off):
    """CRC-32 of one track's window at every offset in +/- max_off, in O(1) per step:
    crc(window) = crc(prefix + window) xor shift(crc(prefix), window length)."""
    n = disc.lengths[i]
    s0 = disc.starts[i] - max_off
    steps = 2 * max_off + 1
    head = disc.get(s0, s0 + steps).astype("<u4", copy=False).tobytes()
    tail = disc.get(s0 + n, s0 + n + steps).astype("<u4", copy=False).tobytes()
    shift = _crc_zeros_operator(4 * n)
    a = 0                          # crc of prefix (empty at first)
    b = crc_range(disc, s0, s0 + n)  # crc of prefix + window
    hits = []
    for k in range(steps):
        if (b ^ _gf2_times(shift, a)) in targets:
            hits.append(k - max_off)
        a = zlib.crc32(head[4 * k:4 * k + 4], a)
        b = zlib.crc32(tail[4 * k:4 * k + 4], b)
    return hits


# --------------------------------------------------------------------------
# Review checks for albums that pass
# --------------------------------------------------------------------------

def confidence_review(ar_res, report):
    """Flag tracks whose AccurateRip confidence is far below the rest of the album
    within the same result set, and albums whose tracks matched different result sets.
    A clean rip of a popular pressing normally shows near-identical numbers on every track."""
    rows = ar_res.get("tracks") or []
    if not rows or not all(r.get("matches") for r in rows):
        return
    common = set.intersection(*[{h["block"] for h in r["matches"]} for r in rows])
    out = {"same_result_set": bool(common)}
    report["confidence_check"] = out
    if not common:
        report["review"].append(
            "Mixed result sets: the tracks matched different AccurateRip entries, so they may come from "
            "different pressings or rips spliced together. Per-track best confidence: "
            + ", ".join(f"{r['track']}:{r['best_confidence']}" for r in rows) + ".")
        return
    # Use the shared result set with the highest typical confidence.
    best = None
    for b in common:
        confs = [next(h["confidence"] for h in r["matches"] if h["block"] == b) for r in rows]
        med = sorted(confs)[len(confs) // 2]
        if best is None or med > best[1]:
            best = (b, med, confs)
    b, med, confs = best
    out.update(median=med, min=min(confs), max=max(confs), per_track=confs)
    low = [(i + 1, c) for i, c in enumerate(confs) if med >= 4 and c < 0.5 * med]
    if low:
        report["review"].append(
            "Uneven confidence: " + ", ".join(f"track {t} has {c}" for t, c in low)
            + f" while the album's typical track has {med}. Fewer people got a perfect copy of "
            "those tracks (often a hard-to-read spot on the disc), so it is still a verified match, "
            "but the evidence for them is thinner.")
    if max(confs) < 3:
        report["review"].append(
            f"Very low confidence ({max(confs)}): only a handful of people have submitted this pressing. "
            "The match is still exact, but this is an uncommon edition.")


def original_review(md, report):
    """Say when the verified disc is a later edition rather than the album's first release."""
    first = (md.get("first_release_date") or "")[:4]
    this = (md.get("date") or "")[:4]
    if not first or not this:
        return
    report["edition"] = {"album_first_released": md.get("first_release_date"), "this_release": md.get("date"),
                         "other_releases_with_this_disc": md.get("candidate_dates", [])}
    same_disc_years = sorted({d[:4] for d in md.get("candidate_dates", []) if d})
    if this > first and same_disc_years and same_disc_years[0] == first:
        report["review"].append(
            f"Tagged as the {this} edition, but this exact disc was also released in {first}, the album's "
            "first release year, so the audio is the original CD audio. Rerun with --release to tag it as "
            "that edition if you prefer.")
    elif this > first:
        report["review"].append(
            f"Not an original pressing: this album was first released in {first}, and this disc matches "
            f"a {this} edition" + (f" (releases using this exact disc: {', '.join(same_disc_years)})"
                                   if same_disc_years else "")
            + ". A later edition can be a remaster with different sound, so it will not match an "
            f"original {first} CD.")


# --------------------------------------------------------------------------
# Diagnostics: run only when an album fails, to explain why in detail
# --------------------------------------------------------------------------

def recut_to_sectors(pcm):
    """Join the tracks into one stream and cut it again at the nearest CD sector
    boundaries. Returns (new_pcm, info). The audio stream itself is unchanged."""
    lengths = [len(p) for p in pcm]
    total = sum(lengths)
    bounds = np.cumsum([0] + lengths).tolist()
    rb = [int(round(b / SECTOR)) * SECTOR for b in bounds]
    rb[0] = 0
    rb[-1] = (total // SECTOR) * SECTOR
    x = np.concatenate(pcm)
    new = [x[rb[i]:rb[i + 1]] for i in range(len(pcm))]
    info = {
        "total_whole_sectors": total % SECTOR == 0,
        "dropped_samples_at_end": total - rb[-1],
        "track_length_remainders": [((L + SECTOR // 2) % SECTOR) - SECTOR // 2 for L in lengths],
        "boundary_shifts": [rb[i] - bounds[i] for i in range(1, len(bounds) - 1)],
    }
    return new, info


def audio_hints(arr):
    """Peak level and a lossy-encoding hint: a sharp, flat-floored high-frequency
    cutoff (MP3 encoders low-pass at about 16-20 kHz). Calibrated on real CD
    tracks (no false alarms) and on MP3 128/192/320 copies (all caught). High
    quality AAC/Ogg usually leave no such trace, so absence proves nothing."""
    x = arr.view("<i2").reshape(-1, 2)
    if len(x) == 0:
        return {"peak": None, "peak_db": None, "full_scale_samples": 0, "cutoff_khz": None}
    peak = int(np.abs(x.astype(np.int32)).max())
    out = {"peak": peak, "peak_db": round(20 * np.log10(peak / 32768), 1) if peak else None,
           "full_scale_samples": int(np.count_nonzero((x == 32767) | (x == -32768)))}
    mono = x.astype(np.float32).mean(axis=1)
    n, W = len(mono), 8192
    win = np.hanning(W).astype(np.float32)
    acc = np.zeros(W // 2 + 1)
    for c in (0.2, 0.4, 0.6, 0.8):
        seg = mono[int(n * c): int(n * c) + 44100 * 6]
        for k in range(0, len(seg) - W, W):
            acc += np.abs(np.fft.rfft(seg[k:k + W] * win)) ** 2
    f = np.fft.rfftfreq(W, 1 / 44100)
    db = 10 * np.log10(acc + 1e-3)
    centers = np.arange(12000, 21750, 250)
    lev = np.array([db[(f >= c) & (f < c + 250)].mean() for c in centers])
    cutoff = None
    for i in range(len(centers) - 3):
        if centers[i] < 14000:
            continue
        rest = lev[i + 2:]
        if lev[i] - lev[i + 2] >= 15 and rest.max() - rest.min() <= 12 and lev[i] - rest.max() >= 12:
            cutoff = (centers[i] + 250) / 1000
            break
    out["cutoff_khz"] = cutoff
    return out


def volume_change(arr):
    """The gain, such as 0.98, if this audio's volume was changed in software, else None.
    Multiplying whole-number samples and going back to whole numbers leaves a regular mark:
    turning down makes evenly spaced values twice as common as their neighbors, and turning
    up leaves evenly spaced values unused. Misses changes that add dither and cuts of more
    than about 2 dB. Some genuine CDs were mastered this way, so this proves nothing alone."""
    counts = np.bincount(arr.view("<i2").astype(np.int32) + 32768, minlength=65536).astype(float)
    value = np.arange(-32768, 32768)
    quiet = np.abs(value) <= 25  # silence piles up here and would throw off the neighboring counts
    counts[quiet] = np.median(counts[(np.abs(value) > 25) & (np.abs(value) <= 50)])
    window = np.hanning(67)[1:-1]
    window /= window.sum()
    usual = counts
    for _ in range(2):  # what each value's count would be if it were in line with its neighbors
        usual = np.convolve(np.pad(usual, 32, mode="reflect"), window, "valid")
    best, most = None, 0
    for sign in (1, -1):
        usable = (value * sign > 0) & ~quiet & (usual >= 100)  # skip rarely used values too
        unused = counts < 0.4 * usual
        # Turning down never leaves values unused, so if a fair share are, it was turned up.
        turned_down = np.count_nonzero(usable & unused) < 0.005 * np.count_nonzero(usable)
        at = np.sort(np.abs(value[usable & ((counts > 1.5 * usual) if turned_down else unused)]))
        if len(at) < 8:
            continue
        gaps = np.diff(at)
        step = float(np.median(gaps))
        if step < 2:
            continue
        steps = np.maximum(np.rint(gaps / step), 1)
        even = np.abs(gaps - steps * step) <= 1.01
        if even.mean() < 0.9 or len(at) < 0.6 * steps.sum() or len(at) <= most:
            continue
        step = gaps.sum() / steps.sum()
        best, most = float(step / (step + 1) if turned_down else step / (step - 1)), len(at)
    return best


def burned_from(disc, layouts):
    """The known pressing this rip looks like a burned copy of, else None: every track except
    the last is exactly 2 seconds longer than on the CD, and ends in that much silence."""
    ours = [L // SECTOR for L in disc.lengths]
    if len(ours) < 3:
        return None
    # A few sectors of slack, because a drive's read offset can shift where the silence starts
    if any(np.any(p[-(BURN_GAP - 5) * SECTOR:]) for p in disc.pcm[:-1]):
        return None
    found = [lay for lay in layouts if len(lay["lens"]) == len(ours)
             and all(a - b == BURN_GAP for a, b in zip(ours[:-1], lay["lens"]))
             and ours[-1] - lay["lens"][-1] in (0, BURN_GAP)]
    return max(found, key=lambda lay: len(lay["releases"]), default=None)


def known_layouts(net, mb_ids, ids, report):
    """Every disc layout MusicBrainz knows for this album (all its releases)."""
    jget = lambda u: json.loads(net.get(u, accept="application/json") or b"{}")
    rel_id = mb_ids[0] if mb_ids else None
    if not rel_id:
        j = jget("https://musicbrainz.org/ws/2/discid/-?toc=%s&fmt=json" % urllib.parse.quote(ids["musicbrainz_toc"]))
        rels = j.get("releases") or []
        rel_id = rels[0]["id"] if rels else None
    if not rel_id:
        return None
    rg = (jget(f"https://musicbrainz.org/ws/2/release/{rel_id}?inc=release-groups&fmt=json")
          .get("release-group") or {}).get("id")
    if not rg:
        return None
    j = jget(f"https://musicbrainz.org/ws/2/release?release-group={rg}&inc=discids&limit=100&fmt=json")
    layouts = {}
    for rel in j.get("releases", []):
        label = " ".join(x for x in (rel.get("country") or "?", rel.get("date") or "",
                                     rel.get("disambiguation") or "") if x)
        for m in rel.get("media", []):
            for d in m.get("discs", []):
                offs = [o - 150 for o in d["offsets"]]
                lead = d["sectors"] - 150
                key = (tuple(offs), lead)
                lay = layouts.setdefault(key, {"offsets": offs, "lead": lead, "releases": [],
                                               "lens": [b - a for a, b in zip(offs, offs[1:] + [lead])]})
                if label not in lay["releases"]:
                    lay["releases"].append(label)
    return list(layouts.values())


def diagnose(disc, ids, net, ar_res, ct_res, max_off, report):
    """Per-track explanation of a failed verification. Cheap: one pass per track."""
    n = len(disc.lengths)
    ours = [L // SECTOR for L in disc.lengths]
    rows = [{"track": i + 1, "sectors": ours[i], "verified": False, "how": None} for i in range(n)]
    diag = {"tracks": rows, "summary": [], "reasons": [], "layouts_compared": 0}
    report["diagnosis"] = diag

    # (a) AccurateRip had this layout: retry each failed track on its own, any offset, any pressing.
    ar = ar_res.get("_entries")
    if ar:
        for i, r in enumerate(ar_res.get("tracks", [])):
            if r["matches"]:
                rows[i].update(verified=True, how="AccurateRip conf %d at offset %+d"
                               % (r["best_confidence"], ar_res["offset"]))
                continue
            targets = {crc: (conf, blk) for crc, conf, blk in ar[i]}
            hits = scan_window_v1(disc, disc.starts[i], disc.lengths[i], set(targets), max_off,
                                  i == 0, i == n - 1)
            if hits:
                off, crc = max(hits, key=lambda h: targets[h[1]][0])
                rows[i].update(verified=True, how="AccurateRip conf %d at offset %+d (a different pressing "
                               "or read offset than the other tracks)" % (targets[crc][0], off))
        for i in range(n):
            rows[i]["cd_sectors"] = ours[i]  # the layout itself is a known pressing

    # A layout almost nobody has submitted may be a copy, so do not take it for the normal CD.
    submissions = max([conf for t in ar or [] for _, conf, _ in t] + [ct_res.get("top_confidence") or 0])
    rare = ar_res.get("status") == "NO_MATCH" and submissions < RARE
    burned = None
    if rare:
        try:
            burned = burned_from(disc, known_layouts(net, ct_res.get("_mb_ids", []), ids, report) or [])
        except Exception as e:
            diag["summary"].append(f"Could not fetch known pressings from MusicBrainz ({e}).")

    # (b) Layout unknown to AccurateRip: compare with every pressing MusicBrainz knows.
    if ar_res.get("status") == "NOT_IN_DATABASE":
        try:
            layouts = known_layouts(net, ct_res.get("_mb_ids", []), ids, report)
        except Exception as e:
            layouts = None
            diag["summary"].append(f"Could not fetch known pressings from MusicBrainz ({e}).")
        burned = burned_from(disc, layouts or [])
        same_n = [l for l in (layouts or []) if len(l["lens"]) == n]
        diag["layouts_known"] = len(layouts or [])
        diag["layouts_compared"] = len(same_n)
        if layouts is not None and not same_n:
            counts = sorted({len(l["lens"]) for l in layouts})
            diag["summary"].append(f"MusicBrainz knows {len(layouts)} pressings of this album, but none has {n} "
                                   f"tracks (they have {', '.join(map(str, counts))}). Tracks may be missing, "
                                   "split, or merged.")
        ranked = sorted(same_n, key=lambda l: (-sum(a == b for a, b in zip(ours, l["lens"])),
                                               sum(abs(a - b) for a, b in zip(ours, l["lens"]))))
        if ranked:
            best = ranked[0]
            diag["closest_pressing"] = {"releases": best["releases"][:4], "lens": best["lens"]}
            for i in range(n):
                rows[i]["cd_sectors"] = best["lens"][i]
        seen = set()
        for lay in ranked[:3]:
            arid, url, _ = ar_ids(lay["offsets"], lay["lead"])
            if url in seen:
                continue
            seen.add(url)
            try:
                data = net.get(url)
            except Exception:
                data = None
            if not data:
                continue
            ent = parse_ar_bin(data, n)
            for i in range(n):
                if rows[i]["verified"] or ours[i] != lay["lens"][i]:
                    continue
                targets = {crc: conf for crc, conf, _ in ent[i]}
                hits = scan_window_v1(disc, disc.starts[i], disc.lengths[i], set(targets), max_off,
                                      i == 0, i == n - 1)
                if hits:
                    off, crc = max(hits, key=lambda h: targets[h[1]])
                    rows[i].update(verified=True, cd_sectors=lay["lens"][i],
                                   how="AccurateRip conf %d (pressing: %s)"
                                   % (targets[crc], ", ".join(lay["releases"][:2])))

    if burned:
        diag["burned_copy_of"] = {"releases": burned["releases"][:4], "lens": burned["lens"]}
        for i in range(n):
            rows[i]["cd_sectors"] = burned["lens"][i]

    # (c) Audio hints for every track.
    for i in range(n):
        rows[i].update(audio_hints(disc.pcm[i]))
        gain = volume_change(disc.pcm[i])
        rows[i]["volume_change"] = round(gain, 4) if gain else None

    # (d) Plain-language verdicts.
    S, short = diag["summary"], diag["reasons"]
    good = [r["track"] for r in rows if r["verified"]]
    bad = [r for r in rows if not r["verified"]]
    if good:
        short.append(f"{len(good)} of {n} tracks verified")
        S.append(f"{tracks_phrase(good)}: verified bit-perfect copies of a real CD.")
    length_off = [r for r in bad if r.get("cd_sectors") is not None and r["cd_sectors"] != r["sectors"]]
    if burned:
        short.append("rip of a burned copy")
        S.append(f"This looks like a rip of a burned copy, not of the original CD. {tracks_phrase(range(1, n))} are each "
                 f"exactly 2 seconds longer than on the CD (pressing: {', '.join(burned['releases'][:2])}) and end in "
                 "that much silence, which is the gap CD burning software adds between tracks. It cannot be a "
                 "straight copy of the CD, and ripping the same disc again won't help.")
    elif length_off:
        short.append("track lengths match no known pressing")
        detail = ", ".join("%d (%+d sectors, %+.2f s)" % (r["track"], r["sectors"] - r["cd_sectors"],
                                                          (r["sectors"] - r["cd_sectors"]) / 75)
                           for r in length_off)
        S.append("Tracks whose length matches no known pressing, so they cannot be a straight copy of "
                 "this CD: " + detail + ".")
    same_len = [r["track"] for r in bad if r.get("cd_sectors") == r["sectors"]]
    if same_len and not burned:
        S.append(f"{tracks_phrase(same_len)}: the length matches the CD exactly, but the audio matches "
                 "no rip of it at any read offset. The sound itself was changed (volume change, normalization, "
                 "EQ, or a lossy round trip) or the rip has read errors.")
        if rare:
            S.append(f"Very few people have submitted a disc with these track lengths (highest confidence {submissions}), "
                     "so this may be an unusual edition or a copy, not the normal CD.")
    # Only when nothing verified and every length is right: some genuine CDs carry this mark too.
    gains = sorted(r["volume_change"] for r in rows if r["volume_change"])
    if (len(same_len) == n or burned) and len(gains) * 2 > n:
        short.append("volume changed (normalized)")
        peaks = [r["peak"] for r in rows]
        peak = max(set(peaks), key=peaks.count)
        S.append("Volume changed in software: %d of %d tracks show the regular pattern this leaves in the sample "
                 "values, as if the volume was set to about %.1f%% of the original." % (len(gains), n, 100 * gains[len(gains) // 2])
                 + (" %d tracks also peak at exactly the same level, %.1f%% of full scale." %
                    (peaks.count(peak), 100 * peak / 32768) if peaks.count(peak) * 2 > n else "")
                 + " This usually means the audio was normalized. For an exact copy, "
                 + ("use a rip of an original CD." if burned else
                    "the CD has to be ripped again with normalization turned off."))
    unknown = [r["track"] for r in bad if r.get("cd_sectors") is None]
    if unknown and not length_off and not same_len:
        S.append(f"{tracks_phrase(unknown)}: could not be checked against any known pressing.")
    cb = ct_res.get("best") if ct_res else None
    main = (ct_res or {}).get("main_entry") or cb
    if main and main.get("tracks_matched"):
        S.append(f"CUETools database: {tracks_phrase(main['tracks'])} match its "
                 + ("most popular" if main["confidence"] >= (ct_res.get("top_confidence") or 0) else "closest")
                 + f" entry (confidence {main['confidence']} of {ct_res.get('total_confidence_all_entries')}, "
                 f"offset {main['offset']:+d}).")
    alts = [a for a in ar_res.get("alignments", []) if a["offset"] != ar_res.get("offset")]
    if alts and ar_res.get("tracks"):
        hi = max(alts, key=lambda a: a["typical_confidence"])
        if hi["typical_confidence"] > ar_res["tracks"][0].get("best_confidence", 0):
            S.append(f"AccurateRip stores this disc at several alignments (different pressings of the same audio). "
                     f"The highest-confidence one (offset {hi['offset']:+d}, confidence {hi['typical_confidence']}) "
                     f"matches {tracks_phrase(hi['tracks']).lower()}; a damaged track can also spoil its neighbor "
                     "at shifted alignments, because the shifted window reaches into it.")
    for lr in report.get("logs", []):
        by = {r["track"]: r for r in lr["tracks"]}
        changed = [r["track"] for r in bad if by.get(r["track"], {}).get("crc_match") is False]
        as_ripped = [r["track"] for r in bad if by.get(r["track"], {}).get("crc_match")]
        if changed:
            S.append(f"Rip log {lr['file']}: {tracks_phrase(changed).lower()} no longer {'matches' if len(set(changed)) == 1 else 'match'} the checksums the ripper "
                     "recorded, so the audio was changed after ripping.")
        if as_ripped:
            errs = sum(by[t].get("errors", 0) for t in as_ripped)
            S.append(f"Rip log {lr['file']}: {tracks_phrase(as_ripped).lower()} match what the ripper wrote, so the "
                     "problem was already there at rip time" + (f" (the log records {errs} errors on them)." if errs
                     else " (a damaged or different disc, or a drive problem the log did not catch)."))
    cut = [r for r in rows if r.get("cutoff_khz")]
    if cut:
        if len(cut) * 2 > n and not good:
            short.append("probably made from MP3s")
        S.append("Sharp high-frequency cutoff, a common sign of MP3 in the file's history: "
                 + ", ".join(f"track {r['track']} at {r['cutoff_khz']:.2f} kHz" for r in cut)
                 + (" (these tracks did verify, so treat this as a false alarm there)"
                    if any(r["verified"] for r in cut) else "") + ".")
    elif bad:
        S.append("No sharp high-frequency cutoff found (rules out low/medium-bitrate MP3, but not "
                 "high-quality AAC/Ogg or other edits).")
    peaks = [r["peak_db"] for r in rows if r.get("peak_db") is not None]
    if peaks:
        top = max(peaks)
        clipped = sum(r["full_scale_samples"] for r in rows)
        S.append(f"Loudest sample on the album: {top:+.1f} dBFS"
                 + (f"; {clipped} samples at full scale." if clipped else ".")
                 + (" Nothing reaches near full scale, which fits an album turned down in volume "
                    "(or a quietly mastered original)." if top < -1.0 else ""))
    return diag


# --------------------------------------------------------------------------
# 6. Metadata
# --------------------------------------------------------------------------

def credit_string(credits):
    return "".join(c.get("name", c.get("artist", {}).get("name", "")) + c.get("joinphrase", "")
                   for c in credits or [])


def official_string(credits):
    """The artists' own MusicBrainz names (e.g. "Goo Goo Dolls"), ignoring how a release printed
    them ("The Goo Goo Dolls"), so one artist's albums file together in a library."""
    return "".join(((c.get("artist") or {}).get("name") or c.get("name", "")) + c.get("joinphrase", "")
                   for c in credits or [])


def musicbrainz(ids, net, n, want_release, country, report, catalog=None):
    url = ("https://musicbrainz.org/ws/2/discid/%s?toc=%s&inc=artist-credits+recordings+labels+release-groups&fmt=json"
           % (ids["musicbrainz_discid"], urllib.parse.quote(ids["musicbrainz_toc"])))
    mb = {"url": url}
    report["musicbrainz"] = mb
    try:
        data = net.get(url, accept="application/json")
    except Exception as e:
        mb["status"] = "UNREACHABLE"
        mb["error"] = str(e)
        return None
    if not data:
        mb["status"] = "NOT_FOUND"
        return None
    releases = json.loads(data).get("releases", [])
    cands = []
    for r in releases:
        for m in r.get("media", []):
            if m.get("track-count") != n:
                continue
            has_id = any(d.get("id") == ids["musicbrainz_discid"] for d in m.get("discs", []))
            cands.append((r, m, has_id))
    mb["candidates"] = [{"id": r["id"], "title": r.get("title"), "date": r.get("date"),
                         "country": r.get("country"), "barcode": r.get("barcode"),
                         "exact_discid": has_id} for r, m, has_id in cands]
    if not cands:
        mb["status"] = "NOT_FOUND"
        return None
    if want_release:
        chosen = [c for c in cands if c[0]["id"] == want_release]
        if not chosen:
            mb["status"] = "REQUESTED_RELEASE_NOT_A_CANDIDATE"
            return None
        pick, how = chosen[0], "chosen with --release"
    elif len(cands) == 1:
        pick, how = cands[0], "only candidate"
    else:
        def rank(c):
            r, _, exact = c
            bc = (r.get("barcode") or "").lstrip("0")
            return (not (catalog and bc and bc == catalog.lstrip("0")), not exact,
                    r.get("country") != country, r.get("date") or "9999")
        pick = sorted(cands, key=rank)[0]
        how = f"picked from {len(cands)} candidates (exact disc ID, country {country}, earliest date)"
        report["review"].append(f"MusicBrainz has {len(cands)} releases for this disc; {how}. "
                                "Rerun with --release MBID to choose another.")
    r, m, _ = pick
    mb["status"] = "OK"
    mb["chosen"] = r["id"]
    mb["how"] = how
    labels = r.get("label-info") or []
    return {
        "source": "musicbrainz",
        "release_id": r["id"],
        "album": r.get("title", ""),
        "album_artist": official_string(r.get("artist-credit")) or credit_string(r.get("artist-credit")),
        "album_artist_credit": credit_string(r.get("artist-credit")),
        "date": r.get("date", ""),
        "country": r.get("country", ""),
        "barcode": r.get("barcode", "") or "",
        "label": (labels[0].get("label") or {}).get("name", "") if labels else "",
        "catalog": labels[0].get("catalog-number", "") if labels else "",
        "tracks": [{"title": t.get("title") or t.get("recording", {}).get("title", ""),
                    "artist": credit_string(t.get("artist-credit")) or credit_string(r.get("artist-credit"))}
                   for t in sorted(m.get("tracks", []), key=lambda t: t.get("position", 0))],
        "cover_urls": [],
        "first_release_date": (r.get("release-group") or {}).get("first-release-date", "") or "",
        "candidate_dates": sorted(c[0].get("date") or "" for c in cands if c[0].get("date")),
    }


def metadata_from_ctdb(meta, n):
    if meta is None:
        return None
    ns = "{http://db.cuetools.net/ns/mmd-1.0#}"
    trk = meta.findall(ns + "track")
    titles = [t.get("name", "") for t in trk]
    if len(titles) != n:
        return None
    lab = meta.find(ns + "label")
    rel = meta.find(ns + "release")
    covers = [c.get("uri") for c in meta.findall(ns + "coverart") if c.get("primary") == "1"]
    artist = meta.get("artist", "")
    return {
        "source": "ctdb (" + meta.get("source", "") + ")",
        "release_id": meta.get("id", "") if meta.get("source") == "musicbrainz" else "",
        "album": meta.get("album", ""),
        "album_artist": artist,
        "date": (rel.get("date") if rel is not None else "") or meta.get("year", ""),
        "country": rel.get("country", "") if rel is not None else "",
        "barcode": meta.get("barcode", ""),
        "label": lab.get("name", "") if lab is not None else "",
        "catalog": lab.get("catno", "") if lab is not None else "",
        "tracks": [{"title": t.get("name", ""), "artist": t.get("artist") or artist} for t in trk],
        "cover_urls": covers,
    }


def metadata_local(ev, tracks):
    """Last resort when no database has the disc: titles from the cue sheet, else from the files' own tags."""
    n = len(tracks)
    for c in ev["cues"]:
        aud = [t for t in c["tracks"] if t["type"] == "AUDIO"]
        if len(aud) == n and all(t.get("title") for t in aud):
            artist = c.get("performer") or ""
            return {"source": "cue sheet " + c["file"], "release_id": "", "album": c.get("title") or "",
                    "album_artist": artist, "date": c.get("date") or "", "country": "", "barcode": c.get("catalog") or "",
                    "label": "", "catalog": "", "cover_urls": [],
                    "tracks": [{"title": t["title"], "artist": t.get("performer") or artist} for t in aud]}

    def tag(t, k):
        v = t["old_tags"].get(k) or t["old_tags"].get(k.upper())
        return str(v[0]) if isinstance(v, list) and v else (str(v) if v else "")
    if all(tag(t, "title") for t in tracks):
        albums = {tag(t, "album") for t in tracks}
        aa = {tag(t, "albumartist") or tag(t, "album artist") for t in tracks}
        arts = {tag(t, "artist") for t in tracks}
        album_artist = next(iter(aa)) if len(aa) == 1 and "" not in aa else (
            next(iter(arts)) if len(arts) == 1 else "Various Artists")
        return {"source": "existing file tags", "release_id": "", "album": next(iter(albums)) if len(albums) == 1 else "",
                "album_artist": album_artist, "date": tag(tracks[0], "date")[:10], "country": "", "barcode": "",
                "label": "", "catalog": "", "cover_urls": [],
                "tracks": [{"title": tag(t, "title"), "artist": tag(t, "artist") or album_artist} for t in tracks]}
    return None


def fetch_cover(md, net, report):
    urls = []
    if md.get("release_id"):
        base = "https://coverartarchive.org/release/" + md["release_id"]
        urls += [base + "/front-1200", base + "/front-500", base + "/front"]
    urls += [u.replace("http://", "https://", 1) for u in md.get("cover_urls", [])]
    for u in urls:
        try:
            data = net.get(u)
        except Exception:
            continue
        if data and (data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n"):
            report["cover"] = {"url": u, "bytes": len(data)}
            return data
    report["cover"] = None
    report["review"].append("No cover art was found; files are tagged without artwork.")
    return None


# --------------------------------------------------------------------------
# 7-8. Convert, tag, and round-trip check
# --------------------------------------------------------------------------

def encoder():
    if shutil.which("afconvert"):
        return "afconvert"
    if shutil.which("ffmpeg"):
        return "ffmpeg"
    raise SystemExit("Need afconvert (built into macOS) or ffmpeg to write Apple Lossless.")


def encode_alac(tool, wav, out):
    if tool == "afconvert":
        cmd = ["afconvert", "-f", "m4af", "-d", "alac", wav, out]
    else:
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", wav, "-map_metadata", "-1", "-c:a", "alac", out]
    subprocess.run(cmd, check=True)


def decode_to_md5(tool, m4a, tmpdir):
    wav = os.path.join(tmpdir, "check.wav")
    if tool == "afconvert":
        cmd = ["afconvert", "-f", "WAVE", "-d", "LEI16", m4a, wav]
    else:
        cmd = ["ffmpeg", "-v", "error", "-y", "-i", m4a, "-c:a", "pcm_s16le", wav]
    subprocess.run(cmd, check=True)
    data, rate = sf.read(wav, dtype="int16", always_2d=True)
    os.remove(wav)
    data = np.ascontiguousarray(data)
    return hashlib.md5(data.astype("<i2", copy=False).tobytes()).hexdigest(), int(data.shape[0]), rate


def tag_m4a(path, md, i, n, cover, ar_res):
    f = MP4(path)
    f.delete()
    f = MP4(path)
    t = md["tracks"][i]
    f["\xa9nam"] = [t["title"]]
    f["\xa9ART"] = [t["artist"]]
    f["aART"] = [md["album_artist"]]
    if md.get("album_artist_credit") and md["album_artist_credit"] != md["album_artist"]:
        f["----:com.apple.iTunes:ALBUMARTISTCREDIT"] = [md["album_artist_credit"].encode("utf-8")]
    f["\xa9alb"] = [md["album"]]
    if md.get("date"):
        f["\xa9day"] = [md["date"]]
    f["trkn"] = [(i + 1, n)]
    f["disk"] = [(1, 1)]
    if cover:
        fmt = MP4Cover.FORMAT_PNG if cover[:4] == b"\x89PNG" else MP4Cover.FORMAT_JPEG
        f["covr"] = [MP4Cover(cover, imageformat=fmt)]
    ff = {
        "MusicBrainz Album Id": md.get("release_id", ""),
        "MusicBrainz Album Release Country": md.get("country", ""),
        "BARCODE": md.get("barcode", ""),
        "CATALOGNUMBER": md.get("catalog", ""),
        "LABEL": md.get("label", ""),
        "ACCURATERIPRESULT": "AccurateRip: %s, track confidence %d, read offset %+d"
                            % (ar_res["status"], ar_res["tracks"][i]["best_confidence"], ar_res["offset"]),
    }
    for k, v in ff.items():
        if v:
            f["----:com.apple.iTunes:" + k] = [MP4FreeForm(v.encode("utf-8"))]
    f.save()


def convert(tracks, pcm, md, cover, ar_res, out_root, report):
    tool = encoder()
    n = len(tracks)
    year = (md.get("date") or "")[:4]
    folder = safe_name(f"{md['album_artist']} - {md['album']}" + (f" ({year})" if year else ""))
    final = os.path.join(out_root, folder)
    if os.path.exists(final):
        raise Rejected(f"output folder already exists: {final}")
    work = final + ".partial"
    if os.path.exists(work):
        shutil.rmtree(work)
    os.makedirs(work)
    report["output"] = {"folder": final, "encoder": tool, "files": []}
    with tempfile.TemporaryDirectory() as tmp:
        for i, t in enumerate(tracks):
            name = "%02d - %s.m4a" % (i + 1, safe_name(md["tracks"][i]["title"], 100))
            out = os.path.join(work, name)
            wav = os.path.join(tmp, "src.wav")
            sf.write(wav, pcm[i].view("<i2").reshape(-1, 2), 44100, subtype="PCM_16")
            encode_alac(tool, wav, out)
            os.remove(wav)
            tag_m4a(out, md, i, n, cover, ar_res)
            md5, samples, rate = decode_to_md5(tool, out, tmp)
            want = hashlib.md5(pcm[i].astype("<u4", copy=False).tobytes()).hexdigest()
            ok = md5 == want and samples == len(pcm[i]) and rate == 44100
            report["output"]["files"].append({"file": name, "audio_md5": md5, "matches_flac": ok})
            log(f"  {name}: round-trip {'ok' if ok else 'MISMATCH'}")
            if not ok:
                report["problems"].append(f"{name}: decoded ALAC audio does not match the source.")
                raise Rejected("ALAC round-trip mismatch (partial output left in %s)" % work)
    os.rename(work, final)
    return final


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def report_name(name, limit=200):
    """A file name for an album's report. A long one loses its start, not its end, because the
    end names the album. Counted in bytes, as file systems do."""
    name = safe_name(name, len(name) or 1)
    while len(name.encode("utf-8")) > limit:
        name = name[1:]
    return name.strip(" -") or "_"


def write_reports(report, out_root, album_dir, final_folder, name=None):
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    rdir = os.path.join(out_root, "_reports")
    os.makedirs(rdir, exist_ok=True)
    name = f"{report_name(name or os.path.basename(os.path.abspath(album_dir)))}-{stamp}"
    base, k = os.path.join(rdir, name), 2
    while os.path.exists(base + ".json"):  # same name in the same second (many albums in one run)
        base, k = os.path.join(rdir, f"{name}-{k}"), k + 1
    for sec in ("accuraterip", "ctdb"):
        for k in [k for k in report.get(sec, {}) if k.startswith("_")]:
            report[sec].pop(k)
    txt = render_text(report)
    for t in report.get("tracks", []):
        t.pop("path", None)
    with open(base + ".json", "w") as f:
        json.dump(report, f, indent=2, default=str)
    with open(base + ".txt", "w") as f:
        f.write(txt)
    if final_folder:
        shutil.copy(base + ".json", os.path.join(final_folder, f"{TOOL}-report.json"))
        shutil.copy(base + ".txt", os.path.join(final_folder, f"{TOOL}-report.txt"))
    return base + ".txt", txt


def ct_summary(c, n):
    b = c["best"]
    if c["status"] == "PASS":
        return (f"matches entries with total confidence {c['matching_confidence']} of "
                f"{c['total_confidence_all_entries']}; top entry {b['confidence']} at offset {b['offset']:+d}")
    return f"closest entry: {b['tracks_matched']}/{n} tracks, confidence {b['confidence']}, offset {b['offset']:+d}"


RED, YELLOW, GREEN, BOLD, RESET = "\033[1;91m", "\033[1;93m", "\033[1;92m", "\033[1m", "\033[0m"


def colorize(txt):
    """Terminal colors for the printed report (the saved .txt stays plain):
    problems and failures in red, review items and warnings in yellow, success in green."""
    out, in_diag = [], False
    for line in txt.split("\n"):
        s = line.strip()
        c = None
        if s.startswith("RESULT:"):
            c = RED if ("REJECTED" in s or "ERROR" in s) else (YELLOW if "review" in s else GREEN)
        elif s.startswith("problem:") or s.startswith("DIAGNOSIS"):
            c = RED
        elif s.startswith("review:"):
            c = YELLOW
        elif in_diag and s.startswith("* "):
            c = RED if ("cannot be" in s or "changed" in s) else (GREEN if "verified bit-perfect" in s else YELLOW)
        elif in_diag and re.match(r"\d+\s+\d+", s):
            c = GREEN if " yes " in f" {s} " else RED
        elif re.search(r"\bNO MATCH\b|: (PARTIAL|NO_MATCH|NOT_IN_DATABASE|UNREACHABLE)\b|^BAD ", s):
            c = RED
        elif re.search(r"\bDIFFER(S)?\b|^CHANGED since|\bmissing:", s):
            c = RED
        elif re.search(r": PASS\b", s):
            c = GREEN
        if s.startswith("DIAGNOSIS"):
            in_diag = True
        elif in_diag and line and not line.startswith(" "):
            in_diag = False
        out.append(f"{c}{line}{RESET}" if c and line else line)
    return "\n".join(out)


def render_text(r):
    L = []
    L.append(f"{TOOL} {VERSION}   {r['started']}")
    L.append(f"Source: {r['source']}")
    L.append(f"RESULT: {r['result']}")
    for p in r["problems"]:
        L.append(f"  problem: {p}")
    for p in r["review"]:
        L.append(f"  review:  {p}")
    for p in r["notes"]:
        L.append(f"  note:    {p}")
    sr = r.get("sources")
    if sr and (sr.get("sets") or sr.get("lossy_ignored")):
        L.append("")
        L.append("Source files: " + "; ".join(f"{x['format']} x{x['files']} ({x['status']})" for x in sr.get("sets", []))
                 + (f"; lossy ignored: {len(sr['lossy_ignored'])}" if sr.get("lossy_ignored") else ""))
        for c in sr.get("copies", []):
            L.append(f"  {c['format']} copies vs source: {c['result']}"
                     + (f" (tracks {compact_ranges(c['differs'])})" if c.get("differs") else ""))
    for lr in r.get("logs", []):
        L.append("")
        L.append(f"Rip log {lr['file']}: {lr['ripper']}")
        L.append(f"  Drive {lr.get('drive') or '?'}; read offset {lr.get('read_offset')}; mode {lr.get('mode') or '?'}; "
                 f"gaps {lr.get('gaps') or '?'}; " + ("signed" if lr.get("signed") else "no signature"))
        rows = lr["tracks"]
        m = [x["track"] for x in rows if x.get("crc_match")]
        d = [x["track"] for x in rows if x.get("crc_match") is False]
        L.append(f"  Logged checksums vs audio now: " + (f"match on {tracks_phrase(m).lower()}" if m else "no matches")
                 + (f"; DIFFER on {tracks_phrase(d).lower()}" if d else "")
                 + f"; errors recorded: {lr['errors']}"
                 + ("" if "ar_discid_matches" not in lr else
                    "; AccurateRip disc ID " + ("matches" if lr["ar_discid_matches"] else "DIFFERS")))
        if lr.get("range_crc_matches") is not None:
            L.append("  Whole-disc checksum vs audio now: " + ("matches" if lr["range_crc_matches"] else "DIFFERS"))
    for c in r.get("cues", []):
        L.append("")
        L.append(f"Cue sheet {c['file']}: {c['tracks']} audio tracks"
                 + (f", {c['data_tracks']} data track" if c["data_tracks"] else "")
                 + (f", barcode {c['catalog']}" if c.get("catalog") else "")
                 + (f", {c['isrc']} ISRC codes" if c["isrc"] else "")
                 + ("" if "discid_matches" not in c else ", disc ID " + ("matches" if c["discid_matches"] else "DIFFERS"))
                 + (", hidden track before track 1" if c["hidden_track"] else ""))
    ev_sfv = r.get("sfv") or []
    ar_ok = {t["track"] for t in (r.get("accuraterip") or {}).get("tracks", []) if t.get("matches")}
    for sv in ev_sfv:
        rows = sv["rows"]
        ok = [x for x in rows if x["result"] == "ok"]
        miss = [x for x in rows if x["result"] == "missing"]
        ch = [x for x in rows if x["result"] in ("changed", "CHANGED")]
        tagonly = [x for x in ch if x["result"] == "changed" and x.get("track") in ar_ok]
        unsure = [x for x in ch if x not in tagonly]
        L.append("")
        L.append(f"SFV {sv['file']}: {len(ok)}/{len(rows)} files exactly as packaged")
        if tagonly:
            L.append(f"  {len(tagonly)} changed since packaging, audio still verified by AccurateRip (tags or artwork edited)")
        if unsure:
            L.append("  CHANGED since packaging, audio not verified: "
                     + ", ".join(x["file"] for x in unsure[:6]) + (" ..." if len(unsure) > 6 else ""))
        if miss:
            L.append(f"  missing: " + ", ".join(x["file"] for x in miss[:6]) + (" ..." if len(miss) > 6 else ""))
    if r.get("disc_ids"):
        d = r["disc_ids"]
        L.append("")
        L.append(f"Disc: {len(d['lba_offsets'])} tracks, leadout {d['leadout']}")
        L.append(f"  AccurateRip ID {d['accuraterip_id']}   MusicBrainz {d['musicbrainz_discid']}")
    ar = r.get("accuraterip")
    if ar:
        L.append("")
        L.append(f"AccurateRip: {ar.get('status')}"
                 + (f"  ({ar.get('tracks_matched', 0)}/{len(ar['tracks'])} tracks, read offset {ar['offset']:+d} samples)"
                    if "tracks" in ar else "")
                 + (f"  [disc layout with {ar['pregap_sectors']}-sector gap before track 1]"
                    if ar.get("pregap_sectors") else ""))
        alts = [a for a in ar.get("alignments", []) if a["offset"] != ar.get("offset")]
        if alts:
            L.append("  Other alignments in the database: " + "; ".join(
                f"offset {a['offset']:+d}: tracks {compact_ranges(a['tracks'])}, confidence {a['typical_confidence']}"
                for a in alts[:4]))
        for t in ar.get("tracks", []):
            if "matches" not in t:
                continue
            m = ", ".join(f"{h['version']} conf {h['confidence']}" for h in t["matches"]) or "NO MATCH"
            L.append(f"  {t['track']:2d}  v1 {t['v1']}  v2 {t['v2']}  {m}")
        cc = r.get("confidence_check")
        if cc and cc.get("same_result_set"):
            L.append(f"  Confidence across tracks: typical {cc['median']}, range {cc['min']}-{cc['max']} "
                     "(same result set on every track)")
        elif "tracks" in ar and ar["status"] == "PASS" and not ar.get("same_pressing_all_tracks"):
            L.append("  (tracks matched different result sets; possibly mixed pressings)")
    ed = r.get("edition")
    if ed:
        L.append(f"Edition: this release {ed['this_release']}; album first released {ed['album_first_released']}")
    c = r.get("ctdb")
    if c:
        L.append("")
        L.append(f"CUETools DB: {c.get('status')}"
                 + (f"  ({ct_summary(c, len(r['tracks']))})" if c.get("best") else ""))
    rc = r.get("recut")
    if rc:
        L.append("")
        L.append("Track boundaries: " + ", ".join(
            f"{i + 1}/{i + 2} moved {s:+d}" for i, s in enumerate(rc["boundary_shifts"]) if s)
            + " samples to the nearest CD sector boundary")
    dg = r.get("diagnosis")
    if dg:
        L.append("")
        L.append("DIAGNOSIS")
        for s in dg["summary"]:
            L.append(f"  * {s}")
        cp = dg.get("closest_pressing")
        if cp:
            L.append(f"  Closest known pressing ({dg['layouts_compared']} with this track count compared): "
                     + "; ".join(cp["releases"]))
        L.append("")
        L.append("  Trk  Sectors   CD   Diff  Verified  Peak dBFS  HF cutoff  Detail")
        for t in dg["tracks"]:
            cd = t.get("cd_sectors")
            diff = "" if cd is None else ("%+d" % (t["sectors"] - cd) if t["sectors"] != cd else "0")
            L.append("  %3d  %7d  %5s  %5s  %-8s  %9s  %9s  %s" % (
                t["track"], t["sectors"], "" if cd is None else cd, diff,
                "yes" if t["verified"] else "NO",
                "" if t.get("peak_db") is None else "%+.1f" % t["peak_db"],
                "%.2f kHz" % t["cutoff_khz"] if t.get("cutoff_khz") else "none",
                t.get("how") or ""))
    md = r.get("metadata")
    if md:
        L.append("")
        L.append(f"Metadata ({md['source']}): {md['album_artist']} - {md['album']}  {md.get('date', '')}  "
                 f"{md.get('country', '')}  {md.get('label', '')} {md.get('catalog', '')}  barcode {md.get('barcode', '')}")
        if md.get("release_id"):
            L.append(f"  https://musicbrainz.org/release/{md['release_id']}")
        for i, t in enumerate(md["tracks"], 1):
            L.append(f"  {i:2d}. {t['title']}")
    o = r.get("output")
    if o:
        L.append("")
        L.append(f"Output: {o['folder']}  (encoder: {o['encoder']})")
        for f in o["files"]:
            L.append(f"  {'ok ' if f['matches_flac'] else 'BAD'} {f['file']}")
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def pasted_folder(text):
    """The folder a pasted path means, or None. Accepts a plain path, one in quotes, and one with
    backslashes before spaces (what dragging a folder into a macOS terminal gives)."""
    text = text.strip()
    tries = [text]
    if len(text) > 1 and text[0] == text[-1] and text[0] in "\"'":
        tries.append(text[1:-1])
    try:
        parts = shlex.split(text)
        if len(parts) == 1:
            tries.append(parts[0])
    except ValueError:  # an apostrophe in a plain path, for example
        pass
    for t in tries:
        t = os.path.expanduser(t)
        if t and os.path.isdir(t):
            return t
    return None


def ask_for_folder():
    """Ask until a real folder is given. Blank lines are ignored, so a stray one pasted along
    with the command is not taken as the answer."""
    while True:
        text = input("Album folder, or a folder of albums (paste the path, or press Ctrl-C to quit): ").strip()
        if not text:
            continue
        folder = pasted_folder(text)
        if folder:
            return folder
        log(f"  Not a folder: {text}")


def wants_color(args):
    return sys.stdout.isatty() and not args.no_color and not os.environ.get("NO_COLOR")


def new_report(album_dir):
    return {"tool": f"{TOOL} {VERSION}", "started": dt.datetime.now().isoformat(timespec="seconds"),
            "source": os.path.abspath(album_dir), "result": None,
            "problems": [], "review": [], "notes": []}


def check_album(album_dir, args, out_root, net, report, name=None):
    """Check one album, convert it if it passes, and save its report. Returns the exit code.
    name: what to call the report instead of the folder's own name."""
    final = None
    try:
        log(f"[1-2] Inspecting {album_dir}")
        tracks, pcm, ev = intake(album_dir, report)
        if report["problems"]:
            raise Rejected("file checks failed")
        orig_pcm = list(pcm)
        if not all(len(p) % SECTOR == 0 for p in pcm):
            pcm, rc = recut_to_sectors(pcm)
            report["recut"] = rc
            moved = [s for s in rc["boundary_shifts"] if s]
            report["notes"].append(
                "Some tracks are not whole CD sectors long (remainders: %s samples), so the files were not cut "
                "at the CD's own track boundaries. Checking the album as one continuous stream re-cut at the "
                "nearest sector boundaries (%d boundaries moved by up to %d samples)."
                % (", ".join("%+d" % x for x in rc["track_length_remainders"]), len(moved),
                   max((abs(s) for s in moved), default=0)))
            if not rc["total_whole_sectors"]:
                report["problems"].append(
                    "The album's total length is not a whole number of CD sectors (%d extra samples), so it "
                    "is not a complete, unedited CD stream." % rc["dropped_samples_at_end"])
            if any(len(p) == 0 for p in pcm):
                raise Rejected("track too short to re-cut")

        log("[3] Disc layout")
        pg, pg_src = layout_hints(ev, len(pcm))
        ids = disc_ids([len(p) for p in pcm], pregap=pg)
        if pg:
            report["notes"].append(f"Gap of {pg} sectors ({pg / 75:.2f} s) before track 1, taken from {pg_src}; "
                                   "used for the AccurateRip and MusicBrainz lookups.")
        report["disc_ids"] = ids
        cue_info = []
        for c in ev["cues"]:
            tr = [t for t in c["tracks"] if t["type"] == "AUDIO"]
            ci = {"file": c["file"], "tracks": len(tr), "catalog": c["catalog"], "discid": c["discid"],
                  "isrc": sum(1 for t in tr if t["isrc"]), "data_tracks": len(c["tracks"]) - len(tr),
                  "hidden_track": bool(tr and tr[0]["index"].get(1, 0) > 0 and len(c["files"]) == 1),
                  "pre_emphasis": any("PRE" in t["flags"].split() for t in tr)}
            if c["discid"]:
                alt = disc_ids([len(p) for p in pcm], pregap=0)["freedb_id"]
                ci["discid_matches"] = c["discid"] in (ids["freedb_id"], alt)
            if len(tr) != len(pcm):
                report["review"].append(f"Cue sheet {c['file']} lists {len(tr)} audio tracks but there are {len(pcm)}.")
            if ci["data_tracks"]:
                report["notes"].append(f"Cue sheet {c['file']} lists a data track (enhanced CD); "
                                       "database lookups may need its layout.")
            if ci["pre_emphasis"]:
                report["review"].append("The cue sheet marks pre-emphasis on some tracks: that audio needs de-emphasis "
                                        "on playback, which most players do not apply.")
            cue_info.append(ci)
        report["cues"] = cue_info
        log(f"  AccurateRip {ids['accuraterip_id']}  MusicBrainz {ids['musicbrainz_discid']}")

        log("[4] AccurateRip (with read offset scan)")
        disc = Disc(pcm)
        ar = accuraterip(disc, ids, net, args.max_offset, report)
        log(f"  {ar['status']}" + (f": {ar['tracks_matched']}/{len(pcm)} tracks at offset {ar['offset']:+d}"
                                   if "tracks" in ar else ""))
        log("  CUETools database")
        ct, ct_meta = ctdb(disc, ids, net, ar.get("offset", 0), args.max_offset, report)
        pregaps = list(ct.get("pregap_layouts", []))
        # A weak pass (few submissions, or tracks matching different result sets) often means the
        # popular pressing has a gap before track 1 and sits under a different disc ID.
        _rows = [t for t in ar.get("tracks", []) if t.get("matches")]
        _med = sorted(t["best_confidence"] for t in _rows)[len(_rows) // 2] if _rows else 0
        weak = ar["status"] != "PASS" or _med < 10 or not ar.get("same_pressing_all_tracks", True)
        if weak and not pregaps:
            # CUETools unavailable or silent: ask MusicBrainz for known pressings with the same
            # track lengths but a gap before track 1.
            try:
                lays = known_layouts(net, ct.get("_mb_ids", []), ids, report) or []
            except Exception:
                lays = []
            our_lens = [len(p) // SECTOR for p in pcm]
            pregaps = sorted({l["offsets"][0] for l in lays if l["lens"] == our_lens and l["offsets"][0] > 0})
        # Even a solid pass can be a less common pressing: if the CUETools entry this rip matches
        # best has a gap, the popular pressing is probably under that layout, so try it too.
        top_gap = ct["best"]["pregap"] if ct["status"] == "PASS" else 0
        for pg in (pregaps[:2] if weak else [top_gap] if top_gap > 0 else []):
            alt_ids = disc_ids([len(p) for p in pcm], pregap=pg)
            alt = accuraterip(disc, alt_ids, net, args.max_offset, {})
            def score(r):
                rank = {"PASS": 3, "PARTIAL": 2, "NO_MATCH": 1}.get(r.get("status"), 0)
                rows = [t for t in r.get("tracks", []) if t["matches"]]
                med = sorted(t["best_confidence"] for t in rows)[len(rows) // 2] if rows else 0
                return (rank, r.get("tracks_matched", 0), med)
            log(f"  AccurateRip with a {pg}-sector gap before track 1: {alt.get('status')}"
                + (f" ({alt['tracks_matched']}/{len(pcm)} tracks)" if "tracks" in alt else ""))
            if score(alt) > score(ar):
                alt["pregap_sectors"] = pg
                alt["instead_of"] = {"url": ar.get("url"), "status": ar.get("status"),
                                     "tracks_matched": ar.get("tracks_matched")}
                ar = alt
                report["accuraterip"] = alt
                ids = dict(alt_ids, rebuilt_without_pregap=report["disc_ids"])
                report["disc_ids"] = ids
                report["notes"].append(
                    f"This disc has a {pg}-sector ({pg / 75:.2f} s) gap before track 1 that the rip does not "
                    "include (normal: rippers usually drop it). Matched AccurateRip and MusicBrainz using the "
                    "disc's full layout.")
        log(f"  {ct['status']}" + (f": {ct_summary(ct, len(pcm))}" if ct.get("best") else ""))

        logs = check_logs(ev, orig_pcm, ids, report) if ev["logs"] else []
        for lr in logs:
            differ = [r["track"] for r in lr["tracks"] if r.get("crc_match") is False]
            if differ:
                report["review"].append(f"{tracks_phrase(differ)} no longer {'matches' if len(set(differ)) == 1 else 'match'} the checksums in the rip log "
                                        f"{lr['file']}: the audio was changed after ripping (or the log belongs to another rip).")
            if lr["errors"]:
                report["review"].append(f"The rip log {lr['file']} records {lr['errors']} read errors or suspicious positions.")
        log("[5] Decision")
        if ar["status"] == "PASS" and report["problems"]:
            ar["status"] = "PARTIAL"  # stream is not a complete CD even though tracks matched
        if ar["status"] == "PASS":
            if report.get("recut"):
                report["review"].append(
                    "The files were cut a few samples away from the CD's track boundaries; the album was "
                    "verified as a continuous stream and the new files are cut at the true boundaries.")
        elif ar["status"] in ("NOT_IN_DATABASE", "UNREACHABLE") and ct["status"] == "PASS":
            report["review"].append("Verified by the CUETools database only (AccurateRip had no result).")
            ar.setdefault("offset", 0)
            ar.setdefault("tracks", [{"best_confidence": 0} for _ in pcm])
        elif (args.trust_log and ar["status"] == "NOT_IN_DATABASE"
              and ct["status"] in ("NOT_IN_DATABASE", "UNREACHABLE")
              and any(l["all_match"] and l["clean"] and l["secure"] for l in logs)):
            report["review"].append("Neither database knows this disc. Accepted with --trust-log: a secure-mode rip "
                                    "log with no errors whose checksums match every track. This proves the files "
                                    "are unchanged since that rip, not that the rip matches anyone else's.")
            ar.setdefault("offset", 0)
            ar.setdefault("tracks", [{"best_confidence": 0} for _ in pcm])
        else:
            if ar["status"] == "PARTIAL":
                bad = [t["track"] for t in ar["tracks"] if not t["matches"]]
                if bad:
                    report["problems"].append(f"{tracks_phrase(bad)} {'does' if len(bad) == 1 else 'do'} not match the AccurateRip "
                                              "results the other tracks matched.")
            elif ar["status"] == "NO_MATCH":
                report["problems"].append("No track matches AccurateRip at any read offset: altered, "
                                          "lossy-sourced, badly ripped, or a disc layout this tool can't rebuild.")
            elif ar["status"] == "NOT_IN_DATABASE":
                report["problems"].append("This exact track layout is in neither AccurateRip nor the CUETools database "
                                          "(see DIAGNOSIS for how it compares with known pressings).")
            else:
                report["problems"].append(f"AccurateRip check could not run ({ar.get('error', ar['status'])}).")
            if (ar["status"] == "NOT_IN_DATABASE" and ct["status"] in ("NOT_IN_DATABASE", "UNREACHABLE")
                    and any(l["all_match"] and l["clean"] and l["secure"] for l in logs)):
                report["problems"].append("The rip log is clean and matches every track: rerun with --trust-log to "
                                          "accept this disc on the strength of the log.")
            if ar["status"] != "UNREACHABLE":
                log("  Diagnosing (per-track checks against every known pressing)")
                diagnose(disc, ids, net, ar, ct, args.max_offset, report)
            raise Rejected("not verified")
        log("  verified")
        confidence_review(ar, report)

        if args.verify_only:
            report["result"] = "VERIFIED (verify-only, nothing converted)" + (" (see review items)" if report["review"] else "")
            return 0

        log("[6] Metadata")
        catalog = next((c["catalog"] for c in ev["cues"] if c.get("catalog")), None)
        md = musicbrainz(ids, net, len(pcm), args.release, args.country, report, catalog=catalog)
        if md is None:
            md = metadata_from_ctdb(ct_meta, len(pcm))
            if md:
                report["notes"].append("Metadata taken from the CUETools database's copy of MusicBrainz.")
        if md is None:
            md = metadata_local(ev, report["tracks"])
            if md:
                report["review"].append(f"No database has metadata for this disc; titles were taken from the {md['source']}. "
                                        "Check them before adding the album to your library.")
        if md is None or len(md["tracks"]) != len(pcm):
            report["problems"].append("No usable metadata found for this disc.")
            raise Rejected("no metadata")
        if args.release and md.get("release_id") != args.release:
            report["problems"].append("--release was given but that release could not be loaded.")
            raise Rejected("no metadata")
        if md.get("album_artist_credit") and md["album_artist_credit"] != md["album_artist"]:
            report["notes"].append(f"This release credits the artist as \"{md['album_artist_credit']}\"; album artist set to "
                                   f"the artist's official name \"{md['album_artist']}\" so it files with their other albums "
                                   "(track artists keep the printed credit).")
        cover = fetch_cover(md, net, report)
        report["metadata"] = {k: v for k, v in md.items() if k != "cover_urls"}
        original_review(md, report)
        log(f"  {md['album_artist']} - {md['album']} ({md.get('date', '')}, {md.get('country', '')}) via {md['source']}")

        log("[7-8] Converting to Apple Lossless and checking each file")
        final = convert(tracks, pcm, md, cover, ar, out_root, report)
        report["result"] = "CONVERTED AND VERIFIED" + (" (see review items)" if report["review"] else "")
        return 0
    except Rejected as e:
        report["result"] = f"REJECTED: {e}"
        return 1
    finally:
        if report["result"] is None:
            report["result"] = "ERROR (see traceback)"
        path, txt = write_reports(report, out_root, album_dir, final, name)
        report["saved_as"] = path
        log("")
        log(colorize(txt) if wants_color(args) else txt)
        log(f"Report saved to {path}")


# --------------------------------------------------------------------------
# Many albums in one run
# --------------------------------------------------------------------------

def find_albums(top, out_root):
    """Every folder at or below top that has audio files in it, in natural order (2 before 10).
    Skips hidden folders, folders that can't be read, and this script's own output."""
    audio = tuple(AUDIO_KINDS) + LOSSY_EXTS

    def order(name):
        return [(0, int(x), "") if x.isdigit() else (1, 0, x) for x in re.split(r"([0-9]+)", name.lower()) if x]
    found, skip = [], os.path.realpath(out_root)
    for folder, subs, files in os.walk(top):
        subs[:] = sorted((d for d in subs if not d.startswith(".")
                          and os.path.realpath(os.path.join(folder, d)) != skip), key=order)
        if any(f.lower().endswith(audio) and not f.startswith(".") for f in files):
            found.append(folder)
    return found


def outcome(report):
    """Which part of the summary an album belongs in."""
    result = report["result"] or ""
    if result.startswith("ERROR"):
        return "error"
    if not result.startswith("REJECTED"):
        return "review" if report["review"] else "passed"
    if "output folder already exists" in result:
        return "exists"
    if (report.get("accuraterip") or {}).get("status") == "UNREACHABLE":
        return "unchecked"
    return "rejected"


OUTCOMES = [  # key, heading, color
    ("rejected", "Rejected", RED),
    ("error", "Stopped by an unexpected error", RED),
    ("unchecked", "Could not be checked (AccurateRip was unreachable, so run these again)", YELLOW),
    ("exists", "Passed, but not converted because the output folder already exists", YELLOW),
    ("review", "Passed, with something to review", YELLOW),
    ("passed", "Passed", GREEN),
]


def album_details(report, kind):
    """The few lines that say why an album is in its part of the summary."""
    if kind == "passed":
        return []
    if kind == "review":
        return report["review"]
    if kind == "exists":
        return [report["result"].split(": ", 2)[-1]]
    reasons = (report.get("diagnosis") or {}).get("reasons")
    return ["Likely reason: " + "; ".join(reasons)] if reasons else report["problems"] or [report["result"]]


def render_summary(top, total, done, paint):
    """done: (album name, report) for each album checked. paint(color, text) adds terminal colors."""
    groups = {}
    for name, r in done:
        groups.setdefault(outcome(r), []).append((name, r))
    L = [f"{TOOL} {VERSION}   summary   {dt.datetime.now().isoformat(timespec='seconds')}", f"Folder: {top}",
         f"Albums checked: {len(done)}" + (f" of {total} (stopped early)" if len(done) < total else "")]
    for key, heading, color in OUTCOMES:
        rows = groups.get(key, [])
        if not rows:
            continue
        L += ["", paint(color, f"{heading}: {len(rows)}")]
        for name, r in rows:
            L.append(f"  {name}")
            L += [f"      {x}" for x in album_details(r, key)]
            if r.get("saved_as"):
                L.append(f"      Report: {os.path.basename(r['saved_as'])}")
    return "\n".join(L) + "\n"


def check_many(top, albums, args, out_root, net):
    """Check each album, printing one result as each finishes, then a summary. Returns 0 if all passed."""
    global QUIET
    color = wants_color(args)

    def paint(code, text):
        return f"{code}{text}{RESET}" if color else text
    colors = {key: c for key, _, c in OUTCOMES}
    done = []
    print(f"Found {len(albums)} albums in {top}", flush=True)
    QUIET = True
    try:
        for i, album in enumerate(albums, 1):
            name = os.path.relpath(album, top)
            if albums[0] == top:  # top is an album itself, so its subfolders need its name too
                name = os.path.normpath(os.path.join(os.path.basename(os.path.abspath(top)), name))
            print(f"[{i}/{len(albums)}] {name}", flush=True)
            report = new_report(album)
            try:
                # The path, not just the folder: many albums can sit in folders called "CD1" or "clean"
                check_album(album, args, out_root, net, report, name.replace(os.sep, " - "))
            except Exception as e:  # one broken album must not stop the rest
                report["result"] = report["result"] or "ERROR"
                report["problems"].append(f"{type(e).__name__}: {e}")
                traceback.print_exc()
            done.append((name, {k: report.get(k) for k in (
                "result", "problems", "review", "accuraterip", "diagnosis", "saved_as")}))
            print("    " + paint(colors[outcome(report)], report["result"]), flush=True)
    except KeyboardInterrupt:
        print("\nStopped.", flush=True)
    finally:
        QUIET = False
    rdir = os.path.join(out_root, "_reports")
    os.makedirs(rdir, exist_ok=True)
    path = os.path.join(rdir, f"summary-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(render_summary(top, len(albums), done, lambda code, text: text))
    print("\n" + render_summary(top, len(albums), done, paint))
    print(f"Summary saved to {path}")
    return 0 if len(done) == len(albums) and all(outcome(r) in ("passed", "review") for _, r in done) else 1


def main():
    ap = argparse.ArgumentParser(description="Verify a lossless CD rip against AccurateRip, then convert to tagged ALAC.")
    ap.add_argument("album_dir", nargs="?", metavar="folder",
                    help="one CD's rip (FLAC, WAV, AIFF, or ALAC tracks, or a disc image with a cue sheet), or a "
                         "folder of albums at any depth (asks for it if left out)")
    ap.add_argument("-r", "--recursive", action="store_true",
                    help="also check albums in subfolders when the folder itself has audio files (a folder "
                         "without any is always searched)")
    ap.add_argument("-o", "--out", default=f"{TOOL}-output",
                    help=f"output root folder (default: ./{TOOL}-output)")
    ap.add_argument("--verify-only", action="store_true", help="check and report, but do not convert")
    ap.add_argument("--release", help="MusicBrainz release ID to use when several match")
    ap.add_argument("--country", default="US", help="preferred release country when several match (default US)")
    ap.add_argument("--max-offset", type=int, default=DEFAULT_MAX_OFFSET, help="read offset search range in samples")
    ap.add_argument("--cache", help="folder to cache database responses in (reused on later runs)")
    ap.add_argument("--offline", action="store_true", help="use only cached database responses")
    ap.add_argument("--no-color", action="store_true", help="plain terminal output (also honors NO_COLOR)")
    ap.add_argument("--trust-log", action="store_true",
                    help="when no database knows the disc, accept a clean secure-mode rip log whose checksums match")
    args = ap.parse_args()

    album_dir = args.album_dir
    if album_dir is None:
        if not sys.stdin.isatty():
            ap.error("no album folder given")
        try:
            album_dir = ask_for_folder()
        except (EOFError, KeyboardInterrupt):
            log("")
            return 130
    if not os.path.isdir(album_dir):
        ap.error(f"not a folder: {album_dir}")
    out_root = os.path.abspath(args.out)
    albums = find_albums(album_dir, out_root) or [album_dir]
    if albums[0] == album_dir and len(albums) > 1 and not args.recursive:
        print(f"Checking only the album in this folder. Its subfolders have {len(albums) - 1} more with audio "
              "files: add -r to check those too.", flush=True)
        albums = [album_dir]
    if args.release and len(albums) > 1:
        ap.error(f"--release is for one album, but {len(albums)} were found in {album_dir}")
    os.makedirs(out_root, exist_ok=True)
    net = Net(args.cache, args.offline)
    if len(albums) == 1:
        return check_album(albums[0], args, out_root, net, new_report(albums[0]))
    return check_many(album_dir, albums, args, out_root, net)


if __name__ == "__main__":
    sys.exit(main())
