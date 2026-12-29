#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = [
#     "numpy",
#     "soundfile",
#     "mutagen",
#     "certifi",
#     "pytest",
# ]
# ///
"""
Tests for scripts/music_ripCheck.py.

Run them all, or pass pytest options such as -k gap to run some:
    uv run scripts/music_ripCheck_test.py

Everything is made up at test time: the albums are short bursts of noise and the
database responses are built by hand, so no real audio or downloads are needed.
Every run of the script is offline. The checksums the fake databases hold are worked
out here with plain, slow versions of the formulas, not with the script's own code.
"""

import hashlib
import importlib.util
import json
import shutil
import struct
import sys
import urllib.parse
import zlib
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from mutagen.mp4 import MP4

SCRIPT = Path(__file__).resolve().with_name("music_ripCheck.py")
spec = importlib.util.spec_from_file_location("music_ripCheck", SCRIPT)
rc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rc)

SECTOR = 588
SECTORS = [40, 45, 50, 42]  # track lengths of the fake album
HAS_ENCODER = bool(shutil.which("afconvert") or shutil.which("ffmpeg"))


# --------------------------------------------------------------------------
# Fake albums and databases
# --------------------------------------------------------------------------

def make_noise(sectors=SECTORS, seed=1):
    """One array of 16-bit stereo samples per track."""
    rng = np.random.default_rng(seed)
    return [rng.integers(-9000, 9000, (n * SECTOR, 2), dtype=np.int16) for n in sectors]


def shifted(tracks, k):
    """The same disc read k samples late, as a drive with another read offset would."""
    x = np.concatenate(tracks)
    pad = np.zeros((abs(k), 2), np.int16)
    y = np.concatenate([x[k:], pad]) if k > 0 else np.concatenate([pad, x[:k]])
    return np.split(y, np.cumsum([len(t) for t in tracks])[:-1])


def words(track):
    return [int(w) for w in np.ascontiguousarray(track).astype("<i2").view("<u4").reshape(-1)]


def packed(track):
    return np.array(words(track), dtype=np.uint32)


def plain_ar(track, first=False, last=False):
    """AccurateRip v1 and v2, straight from the definition."""
    w = words(track)
    v1 = v2 = 0
    for pos, sample in enumerate(w, 1):
        if (first and pos < 2940) or (last and pos > len(w) - 2940):
            continue
        product = sample * pos
        v1 += product & 0xFFFFFFFF
        v2 += (product & 0xFFFFFFFF) + (product >> 32)
    return v1 & 0xFFFFFFFF, v2 & 0xFFFFFFFF


def album_ar(tracks, version=1):
    n = len(tracks)
    return [plain_ar(t, i == 0, i == n - 1)[version - 1] for i, t in enumerate(tracks)]


def ar_block(crcs, conf):
    confs = conf if isinstance(conf, list) else [conf] * len(crcs)
    return bytes([len(crcs)]) + bytes(12) + b"".join(
        struct.pack("<BII", c, crc, 0) for c, crc in zip(confs, crcs))


def album_ctdb(tracks):
    """CUETools per-track CRC32s: skips 10 sectors at the start, and stops at the last
    multiple of 10 sectors that is at least 10 sectors before the end of the disc."""
    raw = np.concatenate(tracks).astype("<i2").tobytes()
    ends = np.cumsum([len(t) for t in tracks]).tolist()
    starts = [0] + ends[:-1]
    starts[0] = 5880
    ends[-1] = (ends[-1] - 5880) // 5880 * 5880
    return [zlib.crc32(raw[4 * a:4 * b]) for a, b in zip(starts, ends)]


def layout(tracks, gap=0):
    return rc.disc_ids([len(t) for t in tracks], pregap=gap)


class World:
    """A temporary folder with fake database responses and a way to run the script."""

    def __init__(self, tmp, monkeypatch, capsys):
        self.tmp, self.monkeypatch, self.capsys = tmp, monkeypatch, capsys
        self.cache, self.out = tmp / "cache", tmp / "out"
        self.cache.mkdir()

    def respond(self, url, body):
        """body: bytes, or None for "not found"."""
        name = hashlib.sha1(url.encode()).hexdigest()[:16] + ".bin"
        (self.cache / name).write_bytes(b"__404__" if body is None else body)

    def accuraterip(self, tracks, *blocks, gap=0):
        self.respond(layout(tracks, gap)["accuraterip_url"], b"".join(blocks) or None)

    def ctdb(self, tracks, *entries):
        """entries: (confidence, crcs, gap)"""
        xml = "".join('<entry id="%d" confidence="%d" trackcrcs="%s" toc="%s"/>' % (
            i, conf, " ".join("%08x" % c for c in crcs), layout(tracks, gap)["ctdb_toc"])
            for i, (conf, crcs, gap) in enumerate(entries))
        body = '<ctdb xmlns="http://db.cuetools.net/ns/mmd-1.0#">%s</ctdb>' % xml
        self.respond("http://db.cuetools.net/lookup2.php?version=3&ctdb=1&metadata=default&fuzzy=1&toc="
                     + layout(tracks)["ctdb_toc"], body.encode() if entries else None)

    def musicbrainz(self, tracks, gap=0):
        ids = layout(tracks, gap)
        release = {
            "id": "release-1", "title": "Noise", "date": "2001-02-03", "country": "US", "barcode": "0123",
            "artist-credit": [{"name": "The Testers", "artist": {"name": "Testers"}}],
            "release-group": {"first-release-date": "2001-02-03"},
            "media": [{"track-count": len(tracks), "discs": [{"id": ids["musicbrainz_discid"]}],
                       "tracks": [{"position": i, "title": "Song %d" % i} for i in range(1, len(tracks) + 1)]}]}
        self.respond("https://musicbrainz.org/ws/2/discid/%s?toc=%s"
                     "&inc=artist-credits+recordings+labels+release-groups&fmt=json"
                     % (ids["musicbrainz_discid"], urllib.parse.quote(ids["musicbrainz_toc"])),
                     json.dumps({"releases": [release]}).encode())

    def pressing(self, tracks, cd, gap=0):
        """MusicBrainz finds the album from these tracks, and knows a pressing laid out like cd."""
        mb, ids = "https://musicbrainz.org/ws/2/", layout(cd, gap)
        self.respond(mb + "discid/-?toc=%s&fmt=json" % urllib.parse.quote(layout(tracks)["musicbrainz_toc"]),
                     b'{"releases": [{"id": "r1"}]}')
        self.respond(mb + "release/r1?inc=release-groups&fmt=json", b'{"release-group": {"id": "g1"}}')
        disc = {"offsets": [x + 150 for x in ids["lba_offsets"]], "sectors": ids["leadout"] + 150}
        self.respond(mb + "release?release-group=g1&inc=discids&limit=100&fmt=json",
                     json.dumps({"releases": [{"country": "US", "date": "2001",
                                               "media": [{"discs": [disc]}]}]}).encode())

    def known(self, tracks, conf=50):
        """Both databases know this disc."""
        self.accuraterip(tracks, ar_block(album_ar(tracks), conf))
        self.ctdb(tracks, (conf, album_ctdb(tracks), 0))
        self.musicbrainz(tracks)

    def album(self, tracks, names="%02d Song.flac", folder="album", rate=44100):
        d = self.tmp / folder
        d.mkdir(parents=True, exist_ok=True)
        for i, t in enumerate(tracks, 1):
            sf.write(str(d / (names % i)), t, rate, subtype="PCM_16")
        return d

    def start(self, folder, *options):
        shutil.rmtree(self.out / "_reports", ignore_errors=True)
        self.monkeypatch.setattr(sys, "argv", ["music_ripCheck.py", str(folder), "-o", str(self.out), "--cache",
                                               str(self.cache), "--offline", "--max-offset", "200"] + list(options))
        code = rc.main()
        self.printed = self.capsys.readouterr().out
        return code

    def run_many(self, folder, *options):
        """Returns (exit code, the saved summary)."""
        code = self.start(folder, *options)
        summary, = (self.out / "_reports").glob("summary-*.txt")
        return code, summary.read_text()

    def run(self, album, *options):
        """Returns (exit code, the saved JSON report)."""
        code = self.start(album, *options)
        report, = (self.out / "_reports").glob("*.json")
        return code, json.loads(report.read_text())

    def verify(self, album, *options):
        return self.run(album, "--verify-only", *options)

    def converted(self):
        return sorted(p for p in self.out.rglob("*.m4a"))


@pytest.fixture
def world(tmp_path, monkeypatch, capsys):
    return World(tmp_path, monkeypatch, capsys)


@pytest.fixture(scope="module")
def noise():
    return make_noise()


# --------------------------------------------------------------------------
# Checksums, disc IDs, and database formats
# --------------------------------------------------------------------------

@pytest.mark.parametrize("first,last", [(False, False), (True, False), (False, True), (True, True)])
def test_accuraterip_checksums(noise, first, last):
    assert rc.ar_checksums(packed(noise[1]), first, last) == plain_ar(noise[1], first, last)


def test_musicbrainz_disc_id():
    # The worked example in MusicBrainz's own disc ID documentation
    starts, leadout = [150, 15363, 32314, 46592, 63414, 80489], 95462
    lengths = [(b - a) * SECTOR for a, b in zip(starts, starts[1:] + [leadout])]
    assert rc.disc_ids(lengths)["musicbrainz_discid"] == "49HHV7Eb8UKF3aQiNmu1GR8vKTY-"


def test_accuraterip_and_freedb_ids():
    ids = rc.disc_ids([100 * SECTOR, 200 * SECTOR])
    # Tracks start at 0 and 100, and the disc ends at 300. The second ID multiplies each start by
    # its track number, counting a start of 0 as 1.
    id1, id2 = 0 + 100 + 300, 1 * 1 + 100 * 2 + 300 * 3
    # freedb: digit sums of the start seconds (2 and 3), the length in seconds, and the track count
    freedb = (2 + 3) << 24 | (6 - 2) << 8 | 2
    assert ids["accuraterip_id"] == "002-%08x-%08x-%08x" % (id1, id2, freedb)
    assert ids["accuraterip_url"].endswith("/0/9/1/dBAR-002-%08x-%08x-%08x.bin" % (id1, id2, freedb))


def test_gap_before_track_1_moves_every_track(noise):
    plain, gap = layout(noise), layout(noise, 32)
    assert gap["lba_offsets"] == [x + 32 for x in plain["lba_offsets"]]
    assert gap["leadout"] == plain["leadout"] + 32
    assert gap["accuraterip_id"] != plain["accuraterip_id"]
    assert gap["musicbrainz_discid"] != plain["musicbrainz_discid"]


def test_accuraterip_file_format():
    data = ar_block([0x11, 0x22], [5, 6]) + ar_block([0x33, 0], [7, 8])
    # A zero checksum means the database has nothing for that track
    assert rc.parse_ar_bin(data, 2) == [[(0x11, 5, 0), (0x33, 7, 1)], [(0x22, 6, 0)]]


def test_ctdb_checksums(noise):
    assert rc.ctdb_track_crcs(rc.Disc([packed(t) for t in noise]), 0) == album_ctdb(noise)


def test_crc_offset_scan_matches_plain_crc(noise):
    disc = rc.Disc([packed(t) for t in noise])
    raw = np.concatenate(noise).tobytes()
    a, b = disc.starts[1], disc.starts[2]
    targets = {zlib.crc32(raw[4 * (a + k):4 * (b + k)]) for k in (-17, 0, 23)}
    assert rc.scan_offsets_crc(disc, 1, targets, 30) == [-17, 0, 23]


# --------------------------------------------------------------------------
# The verdict
# --------------------------------------------------------------------------

@pytest.mark.parametrize("version", [1, 2])
def test_exact_rip_passes(world, noise, version):
    world.accuraterip(noise, ar_block(album_ar(noise, version), 50))
    world.ctdb(noise, (50, album_ctdb(noise), 0))
    code, r = world.verify(world.album(noise))
    assert (code, r["accuraterip"]["status"], r["accuraterip"]["offset"]) == (0, "PASS", 0)
    assert r["ctdb"]["status"] == "PASS"
    assert r["review"] == []


@pytest.mark.parametrize("k", [37, -150])
def test_rip_from_a_drive_with_another_offset_passes(world, noise, k):
    world.known(noise)
    code, r = world.verify(world.album(shifted(noise, k)))
    assert (code, r["accuraterip"]["offset"]) == (0, -k)
    assert (r["ctdb"]["status"], r["ctdb"]["best"]["offset"]) == ("PASS", -k)


def one_sample(t):
    t = t.copy()
    t[len(t) // 2, 0] += 1
    return t


@pytest.mark.parametrize("change", [lambda t: (t * 0.98).astype(np.int16), one_sample], ids=["volume", "one sample"])
def test_altered_track_is_rejected(world, noise, change):
    world.known(noise)
    code, r = world.run(world.album([noise[0], change(noise[1]), noise[2], noise[3]]))
    assert (code, r["result"]) == (1, "REJECTED: not verified")
    assert r["accuraterip"]["status"] == "PARTIAL"
    assert [t["track"] for t in r["diagnosis"]["tracks"] if not t["verified"]] == [2]
    assert world.converted() == []


def test_fully_altered_album_is_rejected(world, noise):
    world.known(noise)
    code, r = world.run(world.album([(t * 0.98).astype(np.int16) for t in noise]))
    assert (code, r["accuraterip"]["status"]) == (1, "NO_MATCH")
    assert world.converted() == []


def test_unknown_disc_is_rejected(world, noise):
    world.accuraterip(noise)
    world.ctdb(noise)
    code, r = world.run(world.album(noise))
    assert (code, r["accuraterip"]["status"]) == (1, "NOT_IN_DATABASE")
    assert world.converted() == []


def test_no_database_reachable_is_rejected(world, noise):
    code, r = world.run(world.album(noise))
    assert (code, r["accuraterip"]["status"], r["ctdb"]["status"]) == (1, "UNREACHABLE", "UNREACHABLE")
    assert world.converted() == []


def test_ctdb_outage_does_not_block_a_pass(world, noise):
    world.accuraterip(noise, ar_block(album_ar(noise), 50))
    code, r = world.verify(world.album(noise))
    assert (code, r["ctdb"]["status"]) == (0, "UNREACHABLE")


def test_ctdb_alone_passes_with_a_review_item(world, noise):
    world.accuraterip(noise)
    world.ctdb(noise, (50, album_ctdb(noise), 0))
    code, r = world.verify(world.album(noise))
    assert code == 0
    assert any("CUETools database only" in x for x in r["review"])


def test_uneven_confidence_is_flagged(world, noise):
    world.accuraterip(noise, ar_block(album_ar(noise), [50, 50, 4, 50]))
    code, r = world.verify(world.album(noise))
    assert code == 0
    assert any("Uneven confidence: track 3 has 4" in x for x in r["review"])


def test_tracks_from_different_pressings_are_flagged(world, noise):
    a = album_ar(noise)
    world.accuraterip(noise, ar_block([a[0], a[1], 1, 1], 50), ar_block([1, 1, a[2], a[3]], 50))
    code, r = world.verify(world.album(noise))
    assert code == 0
    assert any("Mixed result sets" in x for x in r["review"])


def music_like(sectors=(400, 420, 410), seed=3):
    """Longer tracks where quiet values are common, as in music. A volume change shows only then."""
    rng = np.random.default_rng(seed)
    return [np.rint(rng.normal(0, 500, (n * SECTOR, 2))).astype(np.int16) for n in sectors]


def scaled(track, gain, how=np.trunc):
    return how(track * gain).astype(np.int16)


@pytest.mark.parametrize("how", [np.trunc, np.rint])
@pytest.mark.parametrize("gain", [0.98, 0.9013, 1.0347, 1.2011, 1.4937])
def test_volume_change_is_measured(gain, how):
    track = music_like([400])[0]
    assert rc.volume_change(packed(scaled(track, gain, how))) == pytest.approx(gain, abs=0.003)


def test_untouched_audio_shows_no_volume_change(noise):
    assert [rc.volume_change(packed(t)) for t in music_like() + noise] == [None] * 7


def explanation(report, text="Volume changed in software"):
    return [x for x in report["diagnosis"]["summary"] if text in x]


def test_normalized_album_is_rejected_and_explained(world):
    cd = music_like()
    world.known(cd)
    code, r = world.run(world.album([scaled(t, 0.98) for t in cd]))
    assert (code, r["result"]) == (1, "REJECTED: not verified")
    assert world.converted() == []
    assert "3 of 3 tracks" in explanation(r)[0] and "about 98.0% of the original" in explanation(r)[0]


def test_other_changes_are_not_called_normalized(world):
    cd = music_like()
    world.known(cd)
    code, r = world.run(world.album([one_sample(t) for t in cd]))
    assert (code, explanation(r)) == (1, [])


@pytest.mark.parametrize("others", [lambda t: t, one_sample], ids=["others verify", "others altered"])
def test_one_quieter_track_is_not_called_a_normalized_album(world, others):
    cd = music_like()
    world.known(cd)
    code, r = world.run(world.album([others(cd[0]), scaled(cd[1], 0.98), others(cd[2])]))
    assert (code, explanation(r)) == (1, [])


def burned(cd, gap):
    """The CD copied to a blank disc, with gap (samples) added after every track but the last."""
    return [np.concatenate([t, gap]) for t in cd[:-1]] + [cd[-1]]


SILENCE = np.zeros((2 * 44100, 2), np.int16)


@pytest.mark.parametrize("submitted", [True, False], ids=["two submissions", "not in database"])
def test_burned_copy_is_explained(world, submitted):
    cd = music_like()
    album = burned([scaled(t, 0.98) for t in cd], SILENCE)
    world.accuraterip(album, *([ar_block([1, 2, 3], 2)] if submitted else []))
    world.pressing(album, cd)
    code, r = world.run(world.album(album))
    assert (code, world.converted()) == (1, [])
    assert "Tracks 1-2 are each exactly 2 seconds longer" in explanation(r, "burned copy")[0]
    assert "use a rip of an original CD" in explanation(r)[0]
    assert explanation(r, "matches the CD exactly") == []


@pytest.mark.parametrize("gap", [make_noise([150], seed=5)[0], SILENCE[:-SECTOR]], ids=["not silent", "not 2 seconds"])
def test_other_length_differences_are_not_called_burned(world, noise, gap):
    album = burned(noise, gap)
    world.accuraterip(album, ar_block([1, 2, 3, 4], 2))
    world.pressing(album, noise)
    code, r = world.run(world.album(album))
    assert (code, explanation(r, "burned copy")) == (1, [])
    assert "highest confidence 2" in explanation(r, "Very few people")[0]


def test_well_known_disc_is_not_called_unusual(world, noise):
    world.known(noise)
    code, r = world.run(world.album([one_sample(t) for t in noise]))
    assert (code, explanation(r, "Very few people")) == (1, [])


def test_cd_mastered_with_a_volume_change_still_passes(world):
    """The pattern is only ever an explanation: a disc the databases know passes with or without it."""
    cd = [scaled(t, 0.98) for t in music_like()]
    world.known(cd)
    code, r = world.verify(world.album(cd))
    assert (code, r["accuraterip"]["status"], r["review"]) == (0, "PASS", [])


# --------------------------------------------------------------------------
# The gap before track 1
# --------------------------------------------------------------------------

def test_gap_layout_replaces_a_less_common_pressing(world, noise):
    """A solid pass at confidence 73, while the pressing nearly everyone has is under the gap layout."""
    world.accuraterip(noise, ar_block(album_ar(noise), 73))
    world.accuraterip(noise, ar_block(album_ar(noise), 200), gap=32)
    world.ctdb(noise, (5000, album_ctdb(noise), 32))
    code, r = world.verify(world.album(noise))
    ar = r["accuraterip"]
    assert (code, ar["pregap_sectors"], ar["tracks"][0]["best_confidence"]) == (0, 32, 200)
    assert r["disc_ids"]["accuraterip_id"] == layout(noise, 32)["accuraterip_id"]


@pytest.mark.parametrize("gap_conf", [None, 20], ids=["not in database", "lower confidence"])
def test_gap_layout_is_kept_only_if_better(world, noise, gap_conf):
    world.accuraterip(noise, ar_block(album_ar(noise), 73))
    world.accuraterip(noise, *([ar_block(album_ar(noise), gap_conf)] if gap_conf else []), gap=32)
    world.ctdb(noise, (5000, album_ctdb(noise), 32))
    code, r = world.verify(world.album(noise))
    assert (code, r["accuraterip"]["tracks"][0]["best_confidence"]) == (0, 73)
    assert "pregap_sectors" not in r["accuraterip"]


def test_gap_layout_rescues_a_disc_accuraterip_does_not_know(world, noise):
    world.accuraterip(noise)
    world.accuraterip(noise, ar_block(album_ar(noise), 200), gap=32)
    world.ctdb(noise, (5000, album_ctdb(noise), 32))
    code, r = world.verify(world.album(noise))
    assert (code, r["accuraterip"]["status"], r["accuraterip"]["pregap_sectors"]) == (0, "PASS", 32)


def test_gap_layout_from_musicbrainz_when_ctdb_is_down(world, noise):
    world.accuraterip(noise, ar_block(album_ar(noise), 2))
    world.accuraterip(noise, ar_block(album_ar(noise), 200), gap=32)
    world.pressing(noise, noise, gap=32)
    code, r = world.verify(world.album(noise))
    assert (code, r["accuraterip"]["pregap_sectors"]) == (0, 32)


# --------------------------------------------------------------------------
# Track order
# --------------------------------------------------------------------------

@pytest.mark.parametrize("pattern", [
    "%02d Song.flac", "%d Song.flac", "clean_%02d_title.flac", "clean_%d_title.flac", "Blink 182 - %02d - x.flac",
    "1-%02d Title.flac", "d2t%02d.wav", "Track%02d.flac", "My Song %02d.m4a", "Band (1994) %02d x.flac"])
def test_track_number_anywhere_in_the_name(pattern):
    right = [pattern % i for i in range(1, 13)]
    names = sorted(right, reverse=True)
    order, note = rc.try_order(names, [{}] * 12)
    assert order is not None, note
    assert [names[i] for i in order] == right


def test_numbers_in_titles_are_not_track_numbers():
    names = ["clean_02_Part 1.flac", "clean_01_Part 2.flac"]
    assert rc.try_order(names, [{}, {}])[0] == [1, 0]


def test_tags_give_the_order():
    names = ["b.flac", "a.flac"]
    assert rc.try_order(names, [{"tracknumber": "2/2"}, {"tracknumber": "1/2"}])[0] == [1, 0]


@pytest.mark.parametrize("names,tags,reason", [
    (["clean_02_Part 1.flac", "clean_03_Part 2.flac"], None, "missing: 1"),
    (["02 Part 1.flac", "03 Part 2.flac"], None, "missing: 1"),
    (["01 a.flac", "02 b.flac", "04 d.flac"], None, "missing: 3"),
    (["01 a.flac", "02 b.flac", "clean_01 a.flac", "clean_02 b.flac"], None, "duplicated: 1-2"),
    (["a1 b2.flac", "c2 d1.flac"], None, "more than one set of numbers"),
    (["a.flac", "b.flac"], None, "have no number"),
    (["01 a.flac", "02 b.flac"], [{"tracknumber": "2"}, {"tracknumber": "1"}], "disagree"),
])
def test_unclear_track_order_is_refused(names, tags, reason):
    order, why = rc.try_order(names, tags or [{}] * len(names))
    assert order is None
    assert reason in why


# --------------------------------------------------------------------------
# What is in the folder
# --------------------------------------------------------------------------

@pytest.mark.parametrize("ext", ["wav", "aiff"])
def test_other_lossless_formats(world, noise, ext):
    world.known(noise)
    assert world.verify(world.album(noise, "%02d Song." + ext))[0] == 0


def write_image(world, tracks, lead_in=0):
    """A single-file rip with a cue sheet. lead_in: sectors of audio before track 1."""
    d = world.tmp / "image"
    d.mkdir()
    audio = make_noise([lead_in], seed=9) + tracks if lead_in else tracks
    sf.write(str(d / "disc.flac"), np.concatenate(audio), 44100, subtype="PCM_16")
    cue, pos = 'FILE "disc.flac" WAVE\n', lead_in
    for i, t in enumerate(tracks, 1):
        cue += "  TRACK %02d AUDIO\n    INDEX 01 00:%02d:%02d\n" % (i, pos // 75, pos % 75)
        pos += len(t) // SECTOR
    (d / "disc.cue").write_text(cue)
    return d


def test_disc_image_is_split_by_its_cue_sheet(world, noise):
    world.known(noise)
    code, r = world.verify(write_image(world, noise))
    assert (code, [t["samples"] for t in r["tracks"]]) == (0, [len(t) for t in noise])


def test_hidden_track_in_an_image_is_flagged(world, noise):
    world.known(noise)
    code, r = world.verify(write_image(world, noise, lead_in=20))
    assert code == 0
    assert any("hidden track" in x for x in r["review"])


def test_identical_copies_are_noted_and_lossy_files_ignored(world, noise):
    world.known(noise)
    album = world.album(noise)
    world.album(noise, "%02d Song.wav")
    (album / "01 Song.mp3").write_bytes(b"not really an mp3")
    code, r = world.verify(album)
    assert (code, r["review"]) == (0, [])
    assert r["sources"]["copies"] == [{"format": "WAV", "differs": [], "result": "identical"}]
    assert r["sources"]["lossy_ignored"] == ["01 Song.mp3"]


def test_copy_with_one_changed_sample_is_flagged(world, noise):
    world.known(noise)
    album = world.album(noise)
    world.album([noise[0], noise[1], one_sample(noise[2]), noise[3]], "%02d Song.aiff")
    code, r = world.verify(album)
    assert (code, r["sources"]["copies"][0]["differs"]) == (0, [3])
    assert any("AIFF copies differ" in x for x in r["review"])


def test_damaged_flac_is_rejected(world, noise):
    world.known(noise)
    album = world.album(noise)
    path = album / "02 Song.flac"
    data = bytearray(path.read_bytes())
    data[26] ^= 1  # first byte of the audio MD5 stored in the FLAC header
    path.write_bytes(bytes(data))
    code, r = world.run(album)
    assert code == 1
    assert any("does not match the FLAC's own MD5" in x for x in r["problems"])


def test_missing_track_is_rejected_and_the_full_set_is_pointed_out(world, noise):
    album = world.album(noise)
    (album / "01 Song.flac").unlink()
    world.album(noise, folder="album/full")
    code, r = world.verify(album)
    assert (code, r["result"]) == (1, "REJECTED: incomplete or unnumbered tracks")
    assert any('Subfolder "full" contains 4 audio files' in x for x in r["problems"])


def test_audio_that_is_not_cd_format_is_rejected(world, noise):
    code, r = world.verify(world.album(noise, rate=48000))
    assert (code, r["result"]) == (1, "REJECTED: not CD audio")


def test_folder_with_only_lossy_files_is_rejected(world):
    d = world.tmp / "lossy"
    d.mkdir()
    (d / "01.mp3").write_bytes(b"x")
    assert world.verify(d)[1]["result"] == "REJECTED: no lossless audio"


def test_sfv_shows_which_files_changed(world, noise):
    world.known(noise)
    album = world.album(noise)
    good = "%08x" % zlib.crc32((album / "01 Song.flac").read_bytes())
    (album / "album.sfv").write_text("; comment\n01 Song.flac %s\n02 Song.flac 00000000\n09 Gone.flac 00000000\n" % good)
    rows = world.verify(album)[1]["sfv"][0]["rows"]
    # Lower case "changed": the file changed since packaging, but its audio is still intact
    assert [x["result"] for x in rows] == ["ok", "changed", "missing"]


# --------------------------------------------------------------------------
# Cue sheets and rip logs
# --------------------------------------------------------------------------

def test_cue_sheet_fields(tmp_path):
    (tmp_path / "a.cue").write_text(
        'REM DISCID AB12CD34\nCATALOG 0123456789012\nPERFORMER "The Band"\nTITLE "The Album"\n'
        'FILE "one.wav" WAVE\n  TRACK 01 AUDIO\n    TITLE "First"\n    FLAGS DCP PRE\n    ISRC USABC0100001\n'
        '    PREGAP 00:00:32\n    INDEX 01 00:00:00\n'
        'FILE "two.wav" WAVE\n  TRACK 02 AUDIO\n    INDEX 00 00:01:00\n    INDEX 01 01:02:03\n')
    cue = rc.parse_cue(str(tmp_path / "a.cue"))
    assert (cue["discid"], cue["catalog"], cue["title"], cue["performer"]) == (
        "ab12cd34", "0123456789012", "The Album", "The Band")
    one, two = cue["tracks"]
    assert (one["title"], one["flags"], one["isrc"], one["pregap"]) == ("First", "DCP PRE", "USABC0100001", 32)
    assert (two["file"], two["index"]) == ("two.wav", {0: 75, 1: (62 * 75) + 3})


def eac_log(crcs, mode="Secure", extra=""):
    text = ("Exact Audio Copy V1.3 from 2. September 2016\r\n\r\nUsed drive  : FAKE DRIVE   Adapter: 1  ID: 0\r\n\r\n"
            "Read mode               : %s\r\nRead offset correction                      : 6\r\n\r\n" % mode)
    for i, crc in enumerate(crcs, 1):
        text += "Track %2d\r\n\r\n%s     Test CRC %08X\r\n     Copy CRC %08X\r\n     Copy OK\r\n\r\n" % (
            i, extra, crc, crc)
    return text


def xld_log(crcs):
    text = ("X Lossless Decoder version 20200101 (153.0)\n\nUsed drive : FAKE DRIVE\n\n"
            "Ripper mode             : XLD Secure Ripper\nRead offset correction  : -12\n\n")
    for i, crc in enumerate(crcs, 1):
        text += "Track %02d\n    Filename : %02d.flac\n    CRC32 hash             : %08X\n\n" % (i, i, crc)
    return text + "No errors occurred\n"


def audio_crcs(tracks):
    return [zlib.crc32(t.tobytes()) for t in tracks]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_eac_log_fields(tmp_path, encoding):
    (tmp_path / "a.log").write_bytes(eac_log([0xABCD1234], extra="     Suspicious position 0:01:02\r\n").encode(encoding))
    lg = rc.parse_log(str(tmp_path / "a.log"))
    assert (lg["drive"], lg["mode"], lg["read_offset"]) == ("FAKE DRIVE", "Secure", 6)
    assert (lg["tracks"][1]["crc"], lg["tracks"][1]["test_crc"]) == ("abcd1234", "abcd1234")
    assert lg["tracks"][1]["suspicious"] == 1


def test_xld_log_fields(tmp_path):
    (tmp_path / "a.log").write_text(xld_log([1, 0xFF]))
    lg = rc.parse_log(str(tmp_path / "a.log"))
    assert (lg["mode"], lg["read_offset"], lg["tracks"][2]["crc"]) == ("XLD Secure Ripper", -12, "000000ff")


def test_other_text_files_are_not_rip_logs(tmp_path):
    (tmp_path / "a.log").write_text("server started\n")
    assert rc.parse_log(str(tmp_path / "a.log")) is None


def test_log_that_disagrees_with_the_audio_is_flagged(world, noise):
    world.known(noise)
    album = world.album(noise)
    crcs = audio_crcs(noise)
    (album / "rip.log").write_text(eac_log([crcs[0], crcs[1], 0xBAD, crcs[3]]))
    code, r = world.verify(album)
    assert code == 0
    assert [t["track"] for t in r["logs"][0]["tracks"] if not t["crc_match"]] == [3]
    assert any("Track 3 no longer matches the checksums in the rip log" in x for x in r["review"])


@pytest.mark.parametrize("log,options,code", [
    (lambda c: xld_log(c), ["--trust-log"], 0),
    (lambda c: eac_log(c), ["--trust-log"], 0),
    (lambda c: eac_log(c), [], 1),
    (lambda c: eac_log(c[:3] + [0xBAD]), ["--trust-log"], 1),
    (lambda c: eac_log(c, mode="Burst"), ["--trust-log"], 1),
    (lambda c: eac_log(c, extra="     Suspicious position 0:01:02\r\n"), ["--trust-log"], 1),
], ids=["XLD", "EAC", "without the option", "wrong checksum", "burst mode", "read errors"])
def test_trust_log_needs_a_clean_matching_secure_log(world, noise, log, options, code):
    world.accuraterip(noise)
    world.ctdb(noise)
    album = world.album(noise)
    (album / "rip.log").write_text(log(audio_crcs(noise)))
    assert world.verify(album, *options)[0] == code


def test_trust_log_does_not_override_a_mismatch(world, noise):
    world.known(noise)
    changed = [one_sample(t) for t in noise]
    album = world.album(changed)
    (album / "rip.log").write_text(xld_log(audio_crcs(changed)))
    assert world.verify(album, "--trust-log")[0] == 1


# --------------------------------------------------------------------------
# Converting
# --------------------------------------------------------------------------

@pytest.mark.skipif(not HAS_ENCODER, reason="needs afconvert (macOS) or ffmpeg")
def test_conversion_is_exact_and_tagged(world, noise):
    world.known(noise)
    album = world.album(noise, "clean_%02d_title.flac")
    before = {p.name: p.read_bytes() for p in album.iterdir()}
    code, r = world.run(album)
    assert (code, r["result"]) == (0, "CONVERTED AND VERIFIED (see review items)")
    files = world.converted()
    assert [p.name for p in files] == ["%02d - Song %d.m4a" % (i, i) for i in range(1, 5)]
    assert files[0].parent.name == "Testers - Noise (2001)"
    for i, p in enumerate(files):
        decoded = rc.decode_file({"kind": "ALAC", "path": str(p)}, str(world.tmp))
        assert decoded.tobytes() == noise[i].tobytes()
    tags = MP4(str(files[1])).tags
    assert (tags["\xa9nam"], tags["trkn"], tags["\xa9alb"]) == (["Song 2"], [(2, 4)], ["Noise"])
    # The artist's official name groups the albums; the track keeps the name as printed
    assert (tags["aART"], tags["\xa9ART"]) == (["Testers"], ["The Testers"])
    assert sorted(p.name for p in files[0].parent.glob("*report*")) == [
        "music_ripCheck-report.json", "music_ripCheck-report.txt"]
    assert {p.name: p.read_bytes() for p in album.iterdir()} == before  # the source is never changed

    code, r = world.run(album)  # a second run must not overwrite the first
    assert code == 1
    assert "output folder already exists" in r["result"]


def test_verify_only_converts_nothing(world, noise):
    world.known(noise)
    assert world.verify(world.album(noise))[0] == 0
    assert [p.name for p in world.out.iterdir()] == ["_reports"]


def test_saved_report_has_no_color_codes(world, noise):
    world.known(noise)
    world.verify(world.album(noise))
    text, = (world.out / "_reports").glob("*.txt")
    assert text.read_text().startswith("music_ripCheck " + rc.VERSION)
    assert "\033" not in text.read_text()
    assert "\033[" in rc.colorize("RESULT: REJECTED")


# --------------------------------------------------------------------------
# Many albums in one run
# --------------------------------------------------------------------------

def section(summary, heading):
    """The lines of one part of the summary."""
    for part in summary.split("\n\n"):
        if part.startswith(heading):
            return part.strip().split("\n")
    return []


def albums_in(summary, heading):
    return [x.strip() for x in section(summary, heading)[1:] if not x.startswith("   ")]


def test_albums_are_found_at_any_depth(tmp_path):
    for f in ["Artist 10/Album/01.flac", "Artist 2/Album/01.flac", "Artist 2/Album/clean/01.flac",
              "Artist 2/Box/CD1/01.m4a", "Loose/01.MP3", "Artist 2/Album/Scans/front.jpg", ".hidden/01.flac",
              "Empty/notes.txt", "out/Old Album/01.m4a", "Artist 2/._x/01.flac", "Mac/._01.flac"]:
        (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / f).write_bytes(b"x")
    found = rc.find_albums(str(tmp_path), str(tmp_path / "out"))
    assert [str(Path(f).relative_to(tmp_path)) for f in found] == [
        "Artist 2/Album", "Artist 2/Album/clean", "Artist 2/Box/CD1", "Artist 10/Album", "Loose"]


def test_folder_of_albums_gets_a_summary(world, noise):
    world.known(noise)
    world.album(noise, folder="music/Artist A/Good")
    world.album([noise[0], one_sample(noise[1]), noise[2], noise[3]], folder="music/Artist A/Altered")
    world.album(noise[:2], folder="music/Artist B/Deep/Unknown")
    lossy = world.tmp / "music/Artist B/Lossy"
    lossy.mkdir()
    (lossy / "01.mp3").write_bytes(b"x")
    world.accuraterip(noise[:2])
    world.ctdb(noise[:2])
    code, summary = world.run_many(world.tmp / "music", "--verify-only")
    assert code == 1
    assert "Albums checked: 4" in summary
    assert albums_in(summary, "Passed:") == ["Artist A/Good"]
    rejected = section(summary, "Rejected: 3")
    assert albums_in(summary, "Rejected: 3") == [
        "Artist A/Altered", "Artist B/Deep/Unknown", "Artist B/Lossy"]
    assert "      Likely reason: 3 of 4 tracks verified" in rejected
    assert len(list((world.out / "_reports").glob("*.json"))) == 4
    assert "\033" not in summary
    assert "[4/4] Artist B/Lossy" in world.printed and "decoded track" not in world.printed


def test_one_broken_album_does_not_stop_the_rest(world, noise, monkeypatch):
    world.known(noise)
    for name in "ABC":
        world.album(noise, folder="music/" + name)
    real = rc.intake

    def broken(folder, report):
        if folder.endswith("B"):
            raise ValueError("boom")
        return real(folder, report)
    monkeypatch.setattr(rc, "intake", broken)
    code, summary = world.run_many(world.tmp / "music", "--verify-only")
    assert code == 1
    assert "      ValueError: boom" in section(summary, "Stopped by an unexpected error: 1")
    assert albums_in(summary, "Passed:") == ["A", "C"]


def test_stopping_early_still_gives_a_summary(world, noise, monkeypatch):
    world.known(noise)
    for name in "ABC":
        world.album(noise, folder="music/" + name)
    real = rc.intake

    def stopped(folder, report):
        if folder.endswith("B"):
            raise KeyboardInterrupt
        return real(folder, report)
    monkeypatch.setattr(rc, "intake", stopped)
    code, summary = world.run_many(world.tmp / "music", "--verify-only")
    assert (code, rc.QUIET) == (1, False)
    assert "Albums checked: 1 of 3 (stopped early)" in summary


def test_unreachable_database_is_not_listed_as_a_bad_rip(world, noise):
    world.album(noise, folder="music/A")
    world.album(noise, folder="music/B")
    code, summary = world.run_many(world.tmp / "music", "--verify-only")
    assert code == 1
    assert section(summary, "Rejected") == []
    assert "2" in section(summary, "Could not be checked")[0]


def test_reports_are_named_after_the_album_and_its_folders(world, noise):
    world.known(noise)
    world.album(noise, folder="music/A/clean")
    world.album(noise, folder="music/B/clean")
    code, summary = world.run_many(world.tmp / "music", "--verify-only")
    assert code == 0
    for name in ("A - clean", "B - clean"):
        report, = (world.out / "_reports").glob(name + "-*.txt")
        assert "      Report: " + report.name in section(summary, "Passed:")


def test_reports_with_the_same_name_do_not_replace_each_other(world, noise):
    world.known(noise)
    world.album(noise, folder="music/A/clean")
    world.album(noise, folder="music/A - clean")
    assert world.run_many(world.tmp / "music", "--verify-only")[0] == 0
    assert len(list((world.out / "_reports").glob("A - clean-*.json"))) == 2


def test_long_report_names_keep_the_album():
    name = rc.report_name(" - ".join(["Björk ♫" * 20, "Box Set " * 20, "CD1"]))
    assert name.endswith("CD1")
    assert len(name.encode("utf-8")) <= 200
    assert rc.report_name("AC/DC: Live") == "AC_DC_ Live"


@pytest.mark.skipif(not HAS_ENCODER, reason="needs afconvert (macOS) or ffmpeg")
def test_second_copy_of_an_album_does_not_replace_the_first(world, noise):
    world.known(noise)
    world.album(noise, folder="music/Album")
    world.album(noise, folder="music/Album/clean")
    code, summary = world.run_many(world.tmp / "music", "-r")
    assert code == 1
    assert "  Album/clean" in section(summary, "Passed, but not converted")
    assert len(world.converted()) == 4


def test_folder_around_one_album_is_checked_as_that_album(world, noise):
    world.known(noise)
    world.album(noise, folder="Download/The Album")
    code, r = world.verify(world.tmp / "Download")
    assert (code, Path(r["source"]).name) == (0, "The Album")


def test_subfolders_of_an_album_need_the_recursive_option(world, noise):
    world.known(noise)
    album = world.album(noise)
    world.album(noise, folder="album/clean")
    code, r = world.verify(album)
    assert (code, Path(r["source"]).name) == (0, "album")
    assert "add -r" in world.printed
    code, summary = world.run_many(album, "--verify-only", "-r")
    assert (code, albums_in(summary, "Passed:")) == (0, ["album", "album/clean"])


def test_release_option_is_refused_for_many_albums(world, noise):
    world.album(noise, folder="music/A")
    world.album(noise, folder="music/B")
    with pytest.raises(SystemExit):
        world.start(world.tmp / "music", "--release", "x")


def test_a_ctdb_outage_slows_only_the_first_album(monkeypatch):
    tries, sleeps = [], []

    def down(request, timeout, context):
        tries.append(timeout)
        raise TimeoutError("timed out")
    monkeypatch.setattr(rc.urllib.request, "urlopen", down)
    monkeypatch.setattr(rc.time, "sleep", sleeps.append)
    net = rc.Net()
    for url, expected in [("http://db.cuetools.net/a", [30, 30, 30]), ("http://db.cuetools.net/b", [10]),
                          ("http://www.accuraterip.com/c", [30, 30, 30])]:
        tries.clear()
        with pytest.raises(TimeoutError):
            net.get(url)
        assert tries == expected


# --------------------------------------------------------------------------
# Asking for the folder
# --------------------------------------------------------------------------

@pytest.mark.parametrize("name", ["Plain", "Dizzy Up the Girl", "Don't Look (Back) & [x]"])
def test_pasted_paths(tmp_path, name):
    folder = tmp_path / name
    folder.mkdir()
    path = str(folder)
    dragged = "".join(c if c.isalnum() or c in "/._-" else "\\" + c for c in path)
    for text in (path, '"%s"' % path, "'%s'" % path, dragged, "  " + dragged + " \n"):
        found = rc.pasted_folder(text)
        assert found and Path(found) == folder, text
    assert rc.pasted_folder(path + " nope") is None


def test_prompt_ignores_blank_lines_and_wrong_paths(tmp_path, monkeypatch, capsys):
    answers = iter(["", "   ", str(tmp_path / "nope"), str(tmp_path)])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert rc.ask_for_folder() == str(tmp_path)
    assert list(answers) == []
    assert capsys.readouterr().out.count("Not a folder") == 1  # for the wrong path, not the blank lines


def test_no_folder_and_no_terminal_is_an_error(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["music_ripCheck.py"])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(SystemExit) as e:
        rc.main()
    assert e.value.code == 2


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q", "-p", "no:cacheprovider"] + sys.argv[1:]))
