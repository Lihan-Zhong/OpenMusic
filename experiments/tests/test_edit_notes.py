"""Check the notes fixed by hand in the practice player: the workbench's POST /api/notes (experiments/app.py) and
transcribe.py --edited, on a synthetic song whose notes are known.

    .venv/bin/python experiments/tests/test_edit_notes.py        # ~3 s

The song (outputs/_edit_notes_test/<song>/, git-ignored) has two silent stems, an analysis.json at 120 BPM whose
first beat comes after one lead-in beat, and bass and drums transcriptions (notes.json + MIDI). The workbench's
request handler runs in this process on a free port, its "mp3" library pointed at that folder, so the real
libraries are never touched. Checked: "list" (nothing edited yet; each stem's MIDI file); "save" writes
<stem>.edited.json (sorted, with the automatic file's drum kit and backend) and <stem>.edited.mid with the song's
tempo map (drums on channel 10), and leaves the automatic notes, MIDI and the stems byte for byte as they were;
"list" and the workbench state then name the edited MIDI; bad requests are refused and change nothing (notes out
of range, NaN, the wrong shape, too many, a stem without a transcription, a song outside the library, an unknown
action, no X-OpenMusic header, a foreign Host, a body over the limit, while other endpoints keep their 64 kB
limit); "reset" moves the edited notes to a dated backup and removes their MIDI, and a second reset does nothing;
transcribe.py --edited on its own writes the MIDI again. Exits with status 1 on any failure.
"""
import http.client
import json
import shutil
import subprocess
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import mido
import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app  # noqa: E402
import transcribe  # noqa: E402
from common import OUTPUTS, ROOT  # noqa: E402

TEST_ROOT = OUTPUTS / "_edit_notes_test"
SONG = "Test Band - 改谱"
KIT = {"42": "Hi-hat", "36": "Kick", "38": "Snare"}
FAILURES = []


def expect(ok, message):
    if not ok:
        FAILURES.append(message)
        print("  FAIL", message)
    return ok


def write_song():
    shutil.rmtree(TEST_ROOT, ignore_errors=True)
    song_dir = TEST_ROOT / SONG
    tdir = song_dir / "transcription"
    tdir.mkdir(parents=True)
    for stem in ("bass", "drums"):
        sf.write(str(song_dir / f"{stem}.wav"), np.zeros(22050, np.float32), 22050, subtype="PCM_16")
    beats = [0.5 + 0.5 * k for k in range(16)]          # the first beat at 0.5 s: MIDI beat 1
    analysis = {"version": 2, "duration_s": 9.0,
                "tempo": {"bpm": 120.0, "beats": beats, "downbeats": beats[::4], "beats_per_bar": 4}}
    (song_dir / "analysis.json").write_text(json.dumps(analysis), encoding="utf-8")
    bass = [[0.5 + 0.5 * k, 0.9 + 0.5 * k, 40 + k, 90] for k in range(8)]
    drums = [[0.5 + 0.25 * k, 0.6 + 0.25 * k, 42, 70] for k in range(16)]
    knots, signatures, _ = transcribe.tempo_map(analysis)
    for stem, notes, extra in (("bass", bass, {}), ("drums", drums, {"kit": KIT, "backend": "builtin"})):
        pitches = [n[2] for n in notes]
        (tdir / f"{stem}.notes.json").write_text(json.dumps(
            {"version": 1, "stem": stem, "notes": notes, "pitch_range": [min(pitches), max(pitches)],
             "method": "synthetic", **extra}), encoding="utf-8")
        transcribe.write_midi(tdir / f"{stem}.mid", [tuple(n) for n in notes], stem, knots, signatures)
    return song_dir, bass


def request(port, body=None, raw=None, headers=None, path="/api/notes", length=None):
    """(status, JSON reply or bytes). length: declare this Content-Length and send no body."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    h = {"Host": f"127.0.0.1:{port}", "X-OpenMusic": "1", "Content-Type": "application/json"} if headers is None else headers
    if length is not None:
        conn.putrequest("POST", path, skip_host=True)
        for k, v in dict(h, **{"Content-Length": str(length)}).items():
            conn.putheader(k, v)
        conn.endheaders()
    else:
        conn.request("POST", path, raw if raw is not None else json.dumps(body).encode(), h)
    r = conn.getresponse()
    data = r.read()
    conn.close()
    try:
        return r.status, json.loads(data)
    except ValueError:
        return r.status, data


def midi_onsets(path):
    """[(tick, key, channel)] of the note-ons in a MIDI file's note track."""
    out, tick = [], 0
    for msg in mido.MidiFile(str(path)).tracks[1]:
        tick += msg.time
        if msg.type == "note_on" and msg.velocity:
            out.append((tick, msg.note, msg.channel))
    return out


def main():
    song_dir, bass = write_song()
    tdir = song_dir / "transcription"
    print(f"synthetic song: {song_dir}")
    app.LIBRARIES["mp3"] = {"root": TEST_ROOT, "split": None}   # this process only: the real libraries stay out
    server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    base = {"root": TEST_ROOT.relative_to(ROOT).as_posix(), "song": SONG}   # as the player names its library
    def files():
        return {p.relative_to(song_dir).as_posix(): p.read_bytes() for p in sorted(song_dir.rglob("*")) if p.is_file()}

    def automatic():
        return {k: v for k, v in files().items() if ".edited" not in k}
    before = automatic()
    try:
        status, reply = request(port, base | {"action": "list"})
        expect(status == 200 and reply == {"edited": [], "midi": {"bass": "transcription/bass.mid",
                                                                  "drums": "transcription/drums.mid"}},
               f"list before any edit: {status} {reply}")

        # bass: the first note deleted, the next one moved to E1, one added; sent out of order
        edited = [list(n) for n in bass[1:]]
        edited[0][2] = 28
        added = [6.0, 6.25, 52, 64]
        status, reply = request(port, base | {"action": "save", "stem": "bass", "notes": [added] + edited})
        expect(status == 200 and reply == {"ok": True, "midi": "transcription/bass.edited.mid"}, f"save bass: {status} {reply}")
        saved = json.loads((tdir / "bass.edited.json").read_text(encoding="utf-8"))
        expect(saved["notes"] == sorted(edited + [added]) and saved["pitch_range"] == [28, 52] and saved["stem"] == "bass"
               and "fixed by hand" in saved["method"] and "synthetic" in saved["method"],
               f"bass.edited.json: {saved}")
        # 120 BPM after one lead-in beat: a note at t seconds starts on MIDI beat 2t
        got = midi_onsets(tdir / "bass.edited.mid")
        want = [(round(2 * s * transcribe.PPQ), p, 0) for s, _, p, _ in sorted(edited + [added])]
        expect(got == want, f"bass.edited.mid onsets {got[:3]}..., expected {want[:3]}...")
        expect(automatic() == before, "saving must leave the automatic notes, MIDI and the stems as they were")
        expect(not list(tdir.glob("*.tmp")), f"temporary files left: {list(tdir.glob('*.tmp'))}")

        status, reply = request(port, base | {"action": "list"})
        expect(reply == {"edited": ["bass"], "midi": {"bass": "transcription/bass.edited.mid",
                                                      "drums": "transcription/drums.mid"}}, f"list after a save: {reply}")
        state = app.song_status("mp3", SONG, {})
        expect(state["midi"] == ["bass", "drums"] and state["midi_urls"]["bass"].endswith("/transcription/bass.edited.mid")
               and state["midi_urls"]["drums"].endswith("/transcription/drums.mid"),
               f"the workbench links the edited MIDI: {state['midi']} {state['midi_urls']}")

        hits = [[1.0, 1.1, 36, 100], [1.5, 1.6, 38, 90]]
        status, reply = request(port, base | {"action": "save", "stem": "drums", "notes": hits})
        saved = json.loads((tdir / "drums.edited.json").read_text(encoding="utf-8"))
        expect(status == 200 and saved["notes"] == hits and saved["kit"] == KIT and saved["backend"] == "builtin",
               f"save drums: {status} {reply}, {saved}")
        got = midi_onsets(tdir / "drums.edited.mid")
        expect(got == [(2 * transcribe.PPQ, 36, 9), (3 * transcribe.PPQ, 38, 9)], f"drums.edited.mid on channel 10: {got}")

        # refused, and nothing changes
        snapshot = files()
        save = lambda notes, **kw: base | {"action": "save", "stem": "bass", "notes": notes} | kw  # noqa: E731
        for why, body, want in (
                ("a key above 127", save([[1, 2, 128, 90]]), 400),
                ("an end before the start", save([[2, 1, 40, 90]]), 400),
                ("velocity 0", save([[1, 2, 40, 0]]), 400),
                ("half a key", save([[1, 2, 40.5, 90]]), 400),
                ("a negative time", save([[-1, 2, 40, 90]]), 400),
                ("five numbers", save([[1, 2, 40, 90, 1]]), 400),
                ("a string", save([["1", 2, 40, 90]]), 400),
                ("true as a number", save([[True, 2, 40, 90]]), 400),
                ("no list", save("all of them"), 400),
                ("too many notes", save([[0, 0.1, 40, 90]] * (app.MAX_NOTES + 1)), 400),
                ("a stem with no transcription", save([], stem="piano"), 400),
                ("not a stem", save([], stem="../bass"), 400),
                ("a list as the stem", save([], stem=["bass"]), 400),
                ("an unknown action", base | {"action": "delete", "stem": "bass"}, 400),
                ("a song outside the library", save([], song="../" + SONG), 400),
                ("an unknown library", save([], root="outputs/nowhere"), 400),
                ("a list as the library", {"library": ["mp3"], "song": SONG, "action": "list"}, 400)):
            status, reply = request(port, body)
            expect(status == want, f"{why}: {status} {str(reply)[:120]}, want {want}")
        nan = json.dumps(save([[0.5, 1, 40, 90]])).replace("0.5", "NaN").encode()
        status, reply = request(port, raw=nan)
        expect(status == 400, f"NaN: {status} {reply}")
        status, reply = request(port, base | {"action": "list"}, headers={"Host": f"127.0.0.1:{port}"})
        expect(status == 403, f"no X-OpenMusic header: {status}")
        status, reply = request(port, base | {"action": "list"},
                                headers={"Host": "evil.example", "X-OpenMusic": "1", "Content-Type": "application/json"})
        expect(status == 403, f"a foreign Host: {status}")
        status, reply = request(port, length=app.NOTES_BODY + 1)
        expect(status == 413, f"a body over {app.NOTES_BODY} bytes: {status}")
        status, reply = request(port, path="/api/cancel", length=(1 << 16) + 1)
        expect(status == 413, f"other endpoints keep their 64 kB limit: {status}")
        expect(files() == snapshot, "refused requests must change nothing")

        status, reply = request(port, base | {"action": "reset", "stem": "bass"})
        backups = sorted(tdir.glob("bass.edited-*.json"))
        expect(status == 200 and reply == {"ok": True, "midi": "transcription/bass.mid"}, f"reset: {status} {reply}")
        expect(not (tdir / "bass.edited.json").exists() and not (tdir / "bass.edited.mid").exists() and len(backups) == 1
               and json.loads(backups[0].read_text(encoding="utf-8"))["notes"] == sorted(edited + [added]),
               f"reset keeps a dated backup and removes the edited MIDI: {[p.name for p in tdir.iterdir()]}")
        status, reply = request(port, base | {"action": "list"})
        expect(reply["edited"] == ["drums"] and reply["midi"]["bass"] == "transcription/bass.mid", f"list after reset: {reply}")
        status, reply = request(port, base | {"action": "reset", "stem": "bass"})
        expect(status == 200 and len(list(tdir.glob("bass.edited-*.json"))) == 1, f"a second reset: {status} {reply}")
        expect(automatic() == before, "reset must leave the automatic notes, MIDI and the stems as they were")

        (tdir / "drums.edited.mid").unlink()
        run = subprocess.run([sys.executable, str(ROOT / "experiments" / "transcribe.py"), str(TEST_ROOT), "--song", SONG,
                              "--stems", "drums", "--edited"], capture_output=True, text=True, encoding="utf-8",
                             errors="replace")
        expect(run.returncode == 0 and (tdir / "drums.edited.mid").is_file(),
               f"transcribe.py --edited: exit {run.returncode}, {run.stdout.strip()[-200:]} {run.stderr.strip()[-200:]}")
    finally:
        server.shutdown()
        server.server_close()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed")
        sys.exit(1)
    print("all checks passed")


if __name__ == "__main__":
    main()
