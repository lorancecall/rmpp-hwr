"""Collected handwriting is not lost, and own texts are not shared: `hwr pull` and `hwr contribute` against a fake
tablet (files in a temporary folder; no ssh, no network).

  python tests/test_collect_safety.py           also runs under pytest
"""
import argparse
import io
import json
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "collect"), str(ROOT / "tools")]
import collect  # noqa: E402
import hwr  # noqa: E402
import rmscene  # noqa: E402
import rmscene.scene_items as si  # noqa: E402
from rmscene.crdt_sequence import CrdtSequenceItem  # noqa: E402
from rmscene.tagged_block_common import CrdtId  # noqa: E402

DATA = collect.JSONL.rsplit("/", 1)[0]
OWN = "a private sentence of mine"


def rm_page(y=250):
    """A .rm page with one pen stroke at height y."""
    line = si.Line(si.PenColor.BLACK, si.Pen.FINELINER_2,
                   [si.Point(x=-300 + i * 5, y=y + i % 7 * 6, speed=0, direction=0, width=8, pressure=100)
                    for i in range(60)], 2.0, 0.0)
    b = io.BytesIO()
    rmscene.write_blocks(b, [rmscene.SceneLineItemBlock(
        CrdtId(0, 11), CrdtSequenceItem(CrdtId(1, 20), CrdtId(0, 0), CrdtId(0, 0), 0, line))])
    return b.getvalue()


class FakeTablet:
    """collect.Tablet on a dict path -> bytes; paths in `down` fail like a dropped connection."""
    def __init__(self, files):
        self.files, self.down = files, set()

    def cat(self, path):
        return None if path in self.down else self.files.get(path)

    def cat_opt(self, path):
        return None if path in self.down else self.files.get(path, b"")

    def run(self, cmd):
        if cmd.startswith("cat "):
            return self.cat_opt(collect.JSONL)
        if cmd.startswith("grep -l rmpp-practice"):
            return "\n".join(p for p in self.files if p.endswith(".metadata")).encode()
        if cmd.startswith("ls "):
            return "\n".join(p for p in self.files if p.startswith(collect.REG)).encode()
        raise AssertionError(cmd)


def pull(tab, out):
    a = argparse.Namespace(out=str(out), sidecar=None, y_offset=0.0, delete=False)
    log = io.StringIO()
    with mock.patch.object(collect, "Tablet", lambda _: tab), redirect_stdout(log):
        collect.cmd_pull(a)
    return log.getvalue()


def record(n, ink, corrected):
    return {"time": f"2026-01-01T10:00:{n:02d}", "doc": "doc", "src": f"src{n}", "dst": f"dst{n}", "lines": ["hello"],
            "ink": ink, "corrected": corrected}


def set_records(tab, recs):
    tab.files[collect.JSONL] = "".join(json.dumps(r) + "\n" for r in recs).encode()


def samples(out):
    return sorted(p.name.split("_")[1] for p in (out / "samples").iterdir())


def notebook(doc, side):
    return {f"{collect.XO}/{doc}.metadata": json.dumps({"visibleName": "rmpp-practice-1", "parent": ""}).encode(),
            f"{collect.XO}/{doc}.content": json.dumps({"pages": ["p0"]}).encode(),
            f"{collect.XO}/{doc}/p0.rm": rm_page(),
            f"{collect.REG}/{doc}.json": json.dumps({"doc_id": doc, **side}).encode()}


def line_side(text, **mark):
    return {"pages": 1, **mark, "prompts": [{"id": 0, "page": 0, "text": text,
                                            "band": {"x0": -740, "y0": 200, "x1": 740, "y1": 390}}]}


def test_missing_records_delete_nothing():
    with tempfile.TemporaryDirectory() as t:
        out, tab = Path(t), FakeTablet({f"{DATA}/ink/{n}.rm": rm_page() for n in (1, 2, 3, 4)})
        recs = [record(n, f"ink/{n}.rm", n == 1) for n in (1, 2, 3, 4)]
        set_records(tab, recs)
        pull(tab, out)
        assert samples(out) == ["src1", "src2", "src3", "src4"]
        del tab.files[collect.JSONL]
        pull(tab, out)
        assert samples(out) == ["src1", "src2", "src3", "src4"], "missing record file"
        tab.files[collect.JSONL] = b""
        pull(tab, out)
        assert samples(out) == ["src1", "src2", "src3", "src4"], "empty record file"
        # some records left: only the deleted one that is neither corrected nor paired by hand goes
        next(out.glob("samples/*_src2")).joinpath("pairs.tsv").write_text("x\ty\n")
        set_records(tab, recs[3:])
        pull(tab, out)
        assert samples(out) == ["src1", "src2", "src4"]


def test_hand_made_pairs_survive_a_deleted_typed_page():
    with tempfile.TemporaryDirectory() as t:
        out, tab = Path(t), FakeTablet({f"{DATA}/ink/1.rm": rm_page()})
        set_records(tab, [record(1, "ink/1.rm", True)])
        pull(tab, out)
        pairs = next(out.glob("samples/*_src1")) / "pairs.tsv"
        pairs.write_text("x\thand made\n")
        pull(tab, out)
        assert pairs.read_text() == "x\thand made\n"


def test_unreadable_record_does_not_stop_the_pull():
    with tempfile.TemporaryDirectory() as t:
        out = Path(t)
        tab = FakeTablet({f"{DATA}/ink/1.png": b"\x89PNG", f"{DATA}/ink/2.rm": b"broken", f"{DATA}/ink/3.rm": rm_page(),
                          **notebook("nb", line_side("hello", own_text=False))})
        set_records(tab, [record(1, "ink/1.png", True), record(2, "ink/2.rm", True), record(3, "ink/3.rm", True)])
        pull(tab, out)
        assert samples(out) == ["nb", "src3"]
        (out / "samples" / "x_leftover").mkdir()        # without meta.json, from an interrupted pull
        set_records(tab, [record(3, "ink/3.rm", True)])
        pull(tab, out)
        tab.files[f"{collect.XO}/nb/p0.rm"] = b"broken"
        pull(tab, out)
        assert "hello" in (out / "dataset.tsv").read_text(encoding="utf-8")


def test_dropped_connection_keeps_practice_results():
    with tempfile.TemporaryDirectory() as t:
        out, tab = Path(t), FakeTablet(notebook("nb", line_side("hello", own_text=False)))
        pull(tab, out)
        f = out / "samples" / "practice_nb" / "pairs.tsv"
        before = f.read_text(encoding="utf-8")
        assert "hello" in before
        tab.down.add(f"{collect.XO}/nb.content")
        pull(tab, out)
        assert f.read_text(encoding="utf-8") == before


def test_single_sidecar_is_not_used_for_another_notebook():
    with tempfile.TemporaryDirectory() as t:
        out, files = Path(t), notebook("one", line_side("hello"))
        files.update({k: v for k, v in notebook("two", {}).items() if not k.startswith(collect.REG)})
        pull(FakeTablet(files), out)
        assert samples(out) == ["one"]


def test_practice_sidecar_marks_own_text():
    with tempfile.TemporaryDirectory() as t:
        own = Path(t) / "mine.txt"
        own.write_text(OWN + "\n", encoding="utf-8")
        for text, want in ((None, False), (["talk"], False), ([str(own)], True), (["talk", str(own)], True)):
            a = argparse.Namespace(out=f"{t}/p.pdf", count=6, seed=1, text=text, avoid=None)
            with redirect_stdout(io.StringIO()), mock.patch("reportlab.pdfbase.ttfonts.TTFont"), \
                    mock.patch("reportlab.pdfbase.pdfmetrics.registerFont"), \
                    mock.patch("reportlab.pdfbase.pdfmetrics.stringWidth", return_value=1), \
                    mock.patch("reportlab.pdfgen.canvas.Canvas"), mock.patch.object(collect, "font_file"):
                collect.cmd_practice(a)
            assert json.loads(Path(t, "p.json").read_text(encoding="utf-8"))["own_text"] is want, text


def contribute(data, answer, **opts):
    """hwr contribute on `data` with a local clone; -> (output, commands that would reach GitHub)."""
    sent, real = [], subprocess.run

    def run(cmd, **kw):
        if cmd[0] == "gh" or "push" in cmd:
            sent.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="someone\n")
        return real(cmd, **kw)
    a = argparse.Namespace(**{"consent": 1, "lang": None, "all": False, "dry_run": False, **opts})
    log = io.StringIO()
    with mock.patch.multiple(hwr, DATA=data, COLLECTED=data / "collected"), redirect_stdout(log), \
            mock.patch.object(hwr.subprocess, "run", run), mock.patch("builtins.input", lambda *_: answer):
        try:
            hwr.cmd_contribute(a)
        except SystemExit as e:
            print(e)
    return log.getvalue(), sent


def dataset(t):
    """A data folder with an empty dataset clone."""
    data, origin = Path(t) / "data", Path(t) / "origin"
    git = lambda *x: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", *x], check=True,
                                    capture_output=True)
    git("init", "-q", "-b", "main", str(origin))
    git("-C", str(origin), "commit", "-q", "--allow-empty", "-m", "start")
    git("clone", "-q", str(origin), str(data / "rmpp-hwr-db"))
    return data


def shared_text(data):
    return subprocess.run(["git", "-C", str(data / "rmpp-hwr-db"), "log", "-p", "--all"], capture_output=True,
                          text=True, encoding="utf-8").stdout


def test_contribute_leaves_own_text_out():
    with tempfile.TemporaryDirectory() as t:
        data = dataset(t)
        pull(FakeTablet({**notebook("own", line_side(OWN, own_text=True)),
                         **notebook("old", line_side(OWN + " too")),
                         **notebook("ok", line_side("built-in sentence", own_text=False))}), data / "collected")
        log, sent = contribute(data, "yes")
        assert sent and "built-in sentence" in shared_text(data)
        assert OWN not in shared_text(data) and OWN not in log
        assert "practice_own" in log and "practice_old" in log


def test_contribute_shows_and_asks_first():
    with tempfile.TemporaryDirectory() as t:
        data = dataset(t)
        pull(FakeTablet(notebook("ok", line_side("built-in sentence", own_text=False))), data / "collected")
        for answer in ("", "n"):
            log, sent = contribute(data, answer)
            assert "built-in sentence" in log and "nothing sent" in log
            assert not sent and "built-in sentence" not in shared_text(data)


def test_excluding_a_shared_line_updates_the_dataset():
    with tempfile.TemporaryDirectory() as t:
        data = dataset(t)
        pull(FakeTablet(notebook("ok", line_side("built-in sentence", own_text=False))), data / "collected")
        contribute(data, "yes")
        assert "already shared" in contribute(data, "yes")[0]
        (data / "collected" / "exclude.txt").write_text("samples/practice_ok/000.png\n")
        log, sent = contribute(data, "yes")
        assert sent and "already shared" not in log


def test_find_folder_matches_exactly():
    def meta(name, parent="", **kw):
        return json.dumps({"type": "CollectionType", "visibleName": name, "parent": parent, "deleted": False, **kw}, indent=4)
    with tempfile.TemporaryDirectory() as t:
        for fid, m in {"a-trash": meta("hwr-db", "trash"), "b-deleted": meta("hwr-db", deleted=True),
                       "c-root": meta("hwr-db"), "d-sub": meta("ko", "c-root"), "e-other": meta("ko", "a-trash")}.items():
            Path(t, f"{fid}.metadata").write_text(m)

        def ssh(host, script, capture=False):
            return subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True).stdout
        with mock.patch.multiple(hwr, ssh=ssh, XOCHITL=t):
            assert hwr.find_folder("hwr-db") == "c-root"
            assert hwr.find_folder("ko", "c-root") == "d-sub"
            assert hwr.find_folder("hwr-d") is None


if __name__ == "__main__":
    bad = 0
    for name, f in [(n, f) for n, f in globals().items() if n.startswith("test_")]:
        try:
            f()
            print("ok  ", name)
        except Exception as e:  # noqa: BLE001
            bad += 1
            print("FAIL", name, type(e).__name__, e)
    sys.exit(1 if bad else 0)
