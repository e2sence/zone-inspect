"""The line-system gate script (integrations/windows/zi_check.py), run as a
real process against a stub server. It must never report a pass by accident."""

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

pytestmark = pytest.mark.unit

SCRIPT = Path(__file__).resolve().parent.parent / "integrations" / "windows" / "zi_check.py"

PASS = {"verdict": "pass", "reason": "ok", "serial": "SN1", "template": "Board-X",
        "recipe_version": 3, "operator": "op1", "zones_total": 2,
        "zones_checked": 2, "problem_zones": [], "inspections": 1,
        "timestamp": "2026-11-26T10:00:00.000000",
        "url": "https://zi.example/r/abc"}


@pytest.fixture()
def stub():
    """Stub server; set stub.answer = (status, body bytes) per test."""
    state = type("S", (), {"answer": (200, b"{}"), "seen": []})()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.seen.append((urlparse(self.path), self.headers.get("X-Auth-Key")))
            status, body = state.answer
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = "http://127.0.0.1:%d" % server.server_port
    yield state
    server.shutdown()
    server.server_close()


def _ini(tmp_path, url, extra=""):
    path = tmp_path / "zi_check.ini"
    path.write_text("[zone-inspect]\nurl = %s\nkey = apk_k\ntimeout = 3\n%s"
                    % (url, extra), encoding="utf-8")
    return str(path)


def _run(*args):
    proc = subprocess.run([sys.executable, str(SCRIPT)] + list(args),
                          capture_output=True, timeout=30)
    lines = proc.stdout.decode("utf-8", "replace").splitlines()
    return proc.returncode, lines


def _answer(stub, **changes):
    stub.answer = (200, json.dumps(dict(PASS, **changes)).encode())


def test_pass(stub, tmp_path):
    _answer(stub)
    code, lines = _run("SN1", _ini(tmp_path, stub.url))
    assert code == 0
    assert lines[0] == "ZONE-INSPECT CHECK SN=SN1"
    assert "VERDICT=PASS" in lines
    assert "result=https://zi.example/r/abc" in lines
    assert lines[-1] == "EXIT WITH ERRORLEVEL==0"
    parsed, key = stub.seen[0]
    assert parsed.path == "/api/v1/verdict"
    assert parse_qs(parsed.query) == {"serial": ["SN1"]}
    assert key == "apk_k"


def test_trial_recipe_is_not_a_pass(stub, tmp_path):
    _answer(stub)
    assert "recipe=Board-X v3" in _run("SN1", _ini(tmp_path, stub.url))[1]
    # what the server answers for a board that is all OK under a trial recipe
    _answer(stub, verdict="fail", reason="trial", recipe_trial=True)
    code, lines = _run("SN1", _ini(tmp_path, stub.url))
    assert code == 1
    assert "VERDICT=FAIL" in lines and "recipe=Board-X v3 (trial)" in lines
    assert any(l.startswith("reason=inspected with a trial recipe") for l in lines)
    assert lines[-1] == "EXIT WITH ERRORLEVEL==1"
    # an older server that still says "pass" for a trial: the script follows the server
    _answer(stub, recipe_trial=True)
    assert _run("SN1", _ini(tmp_path, stub.url))[0] == 0


def test_defect(stub, tmp_path):
    _answer(stub, verdict="fail", reason="defect",
            problem_zones=[{"label": "IC U5", "status": "defect"}])
    code, lines = _run("SN1", _ini(tmp_path, stub.url))
    assert code == 1
    assert "VERDICT=FAIL" in lines and "zone IC U5 = DEFECT" in lines
    assert lines[-1] == "EXIT WITH ERRORLEVEL==1"


@pytest.mark.parametrize("reason", ["warn", "incomplete"])
def test_warn_and_incomplete_fail(stub, tmp_path, reason):
    _answer(stub, verdict="fail", reason=reason)
    code, lines = _run("SN1", _ini(tmp_path, stub.url))
    assert (code, lines[-1]) == (1, "EXIT WITH ERRORLEVEL==1")


def test_not_inspected(stub, tmp_path):
    stub.answer = (200, json.dumps({"verdict": "not_inspected"}).encode())
    code, lines = _run("SN1", _ini(tmp_path, stub.url))
    assert code == 2
    assert "VERDICT=NOT_INSPECTED" in lines
    assert lines[-1] == "EXIT WITH ERRORLEVEL==2"


def test_pass_without_ok_reason_is_not_a_pass(stub, tmp_path):
    _answer(stub, reason="defect")
    assert _run("SN1", _ini(tmp_path, stub.url))[0] == 1


@pytest.mark.parametrize("answer", [
    (401, b'{"error": "Unauthorized"}'),
    (500, b"oops"),
    (200, b"<html>login</html>"),
    (200, b'{"verdict": "maybe"}'),
    (200, b'["pass"]'),
])
def test_bad_answers_are_errors(stub, tmp_path, answer):
    stub.answer = answer
    code, lines = _run("SN1", _ini(tmp_path, stub.url))
    assert code == 3
    assert "VERDICT=ERROR" in lines
    assert lines[-1] == "EXIT WITH ERRORLEVEL==3"


def test_server_down(tmp_path):
    code, lines = _run("SN1", _ini(tmp_path, "http://127.0.0.1:9"))
    assert (code, lines[-1]) == (3, "EXIT WITH ERRORLEVEL==3")


@pytest.mark.parametrize("args", [[], [""], ["{0}"], ["A", "B", "C"]])
def test_missing_serial(args, tmp_path, stub):
    _answer(stub)
    if len(args) == 1:
        args = args + [_ini(tmp_path, stub.url)]
    code, lines = _run(*args)
    assert (code, lines[-1]) == (3, "EXIT WITH ERRORLEVEL==3")
    assert stub.seen == []


def test_missing_or_broken_settings(tmp_path):
    assert _run("SN1", str(tmp_path / "absent.ini"))[0] == 3
    broken = tmp_path / "zi_check.ini"
    broken.write_text("[zone-inspect]\nurl = https://x\nkey =\n", encoding="utf-8")
    code, lines = _run("SN1", str(broken))
    assert (code, lines[-1]) == (3, "EXIT WITH ERRORLEVEL==3")


def test_optional_filters_and_odd_serials(stub, tmp_path):
    _answer(stub)
    ini = _ini(tmp_path, stub.url, "template = Board X\nmax_age_hours = 24\n")
    assert _run("SN 1&x=#/", ini)[0] == 0
    query = parse_qs(stub.seen[0][0].query)
    assert query == {"serial": ["SN 1&x=#/"], "template": ["Board X"],
                     "max_age_hours": ["24"]}


def test_non_ascii_names_do_not_crash(stub, tmp_path):
    _answer(stub, verdict="fail", reason="defect", template="Плата",
            problem_zones=[{"label": "Разъём J2", "status": "defect"}])
    code, lines = _run("SN1", _ini(tmp_path, stub.url))
    assert (code, lines[-1]) == (1, "EXIT WITH ERRORLEVEL==1")


DETAILS = {"zones": [
    {"index": 1, "label": "XP20", "status": "ok", "calculated": "ok", "score": 1.324, "limit": 2.01,
     "defect_limit": 2.51, "load_pct": 66, "retakes": 2},
    {"index": 2, "label": "C1", "status": "ok", "calculated": "warn", "score": 2.2, "limit": 2.0,
     "load_pct": 110, "decision": "ok", "known_defect": {"hit": False, "score": -3.1}},
    {"index": 3, "label": "XS5", "status": "defect", "calculated": "defect", "score": 1.42, "limit": 2.46,
     "load_pct": 58, "known_defect": {"hit": True, "score": 4.5, "type": "missing"},
     "subzones": [{"label": "HLD", "status": "warn", "decision": "ok"}]},
    {"index": 4, "label": "Old", "status": "ok", "calculated": "ok"}],
    "closest_to_limit": {"label": "C1", "load_pct": 110}, "decided_by_person": ["C1"],
    "retaken": {"XP20": 2}, "shooting_seconds": 85, "changes_after_saving": 3,
    "last_change": {"at": "2026-12-02T01:22:25.668038+00:00", "by": "lead"}}

HISTORY = [
    {"result_id": "c", "timestamp": "2026-12-02T09:20:51.1", "verdict": "pass", "reason": "ok", "problem_zones": [],
     "zones_total": 10, "zones_checked": 10, "template": "INT38", "recipe_version": 18, "recipe_trial": False,
     "operator": "lead", "url": "https://zi.example/r/c", "counted": True},
    {"result_id": "b", "timestamp": "2026-12-02T09:18:36.2", "verdict": "fail", "reason": "defect",
     "problem_zones": ["VD1-3", "XS5"], "zones_total": 10, "zones_checked": 10, "template": "INT38",
     "recipe_version": 18, "recipe_trial": False, "operator": "lead", "url": "https://zi.example/r/b", "counted": False},
    {"result_id": "a", "timestamp": "2026-11-30T17:35:00.0", "verdict": "fail", "reason": "trial", "problem_zones": [],
     "zones_total": 5, "zones_checked": 5, "template": "INT38", "recipe_version": 5, "recipe_trial": True,
     "operator": "op2", "url": "https://zi.example/r/a", "counted": False}]


def test_details_and_history_are_printed_after_the_verdict(stub, tmp_path):
    _answer(stub, details=DETAILS, history=HISTORY, history_total=3, age_hours=0.42, inspections=3)
    code, lines = _run("SN1", _ini(tmp_path, stub.url))
    assert code == 0 and lines[-1] == "EXIT WITH ERRORLEVEL==0"
    # the part older logs and parsers know comes first, unchanged
    assert lines[:3] == ["ZONE-INSPECT CHECK SN=SN1", "VERDICT=PASS", "reason=all zones OK"]
    assert lines.index("result=https://zi.example/r/abc") < lines.index("--- zones: score / OK limit (100% = at the limit) ---")
    assert "z01 XP20: OK 1.32/2.01 (66%), retaken 2x" in lines
    assert "z02 C1: OK 2.20/2.00 (110%), known-defect check clear, calculated WARN, decided OK by a person" in lines
    assert "z03 XS5: DEFECT 1.42/2.46 (58%), known-defect check HIT (missing part)" in lines
    assert "    subzone HLD = WARN, decided OK by a person" in lines and "z04 Old: OK" in lines
    for line in ("closest to its limit=C1 110%", "decided by a person=C1", "retaken=XP20 x2", "shooting time=85 s",
                 "age=0.4 h", "changes after saving=3, last by lead at 2026-12-02T01:22:25 UTC"):
        assert line in lines
    assert "--- history: 3 inspection(s) of this serial, newest first ---" in lines
    assert "1. 2026-12-02T09:20:51 PASS INT38 v18 10/10 lead https://zi.example/r/c  <= this verdict" in lines
    assert "2. 2026-12-02T09:18:36 FAIL (defect: VD1-3, XS5) INT38 v18 10/10 lead https://zi.example/r/b" in lines
    assert "3. 2026-11-30T17:35:00 FAIL (trial) INT38 v5 (trial) 5/5 op2 https://zi.example/r/a" in lines
    assert "history totals=1 pass, 2 fail" in lines
    assert any(l.startswith("answer time=") and l.endswith(" ms") for l in lines)
    assert any(l.startswith("script=zi_check 2, Python 3.") for l in lines)


def test_history_and_details_can_be_limited_or_switched_off(stub, tmp_path):
    _answer(stub, details=DETAILS, history=HISTORY, history_total=7)
    code, lines = _run("SN1", _ini(tmp_path, stub.url, "history = 1\ndetails = no\n"))
    assert code == 0 and not any(l.startswith("z0") for l in lines)
    assert any(l.startswith("1. ") for l in lines) and not any(l.startswith("2. ") for l in lines)
    assert "(6 older not listed)" in lines and "history totals=1 pass, 2 fail (of the newest 3)" in lines
    code, lines = _run("SN1", _ini(tmp_path, stub.url, "history = 0\n"))
    assert code == 0 and not any("history" in l for l in lines) and "z01 XP20: OK 1.32/2.01 (66%), retaken 2x" in lines
    assert _run("SN1", _ini(tmp_path, stub.url, "history = many\n"))[1][-1] == "EXIT WITH ERRORLEVEL==3"
    assert _run("SN1", _ini(tmp_path, stub.url, "details = maybe\n"))[1][-1] == "EXIT WITH ERRORLEVEL==3"


@pytest.mark.parametrize("junk", [
    {"details": "nope", "history": "nope"},
    {"details": {"zones": [{"index": "x", "label": None, "known_defect": 5, "subzones": "s"}]}, "history": [1, 2]},
    {"details": {"zones": [{}], "retaken": [1], "closest_to_limit": 3}, "history": [{}], "history_total": "?"},
])
def test_broken_details_never_change_the_verdict(stub, tmp_path, junk):
    """The extra part is for the engineer; whatever arrives there, the verdict and
    the last line stand."""
    _answer(stub, **junk)
    code, lines = _run("SN1", _ini(tmp_path, stub.url))
    assert code == 0 and "VERDICT=PASS" in lines and lines[-1] == "EXIT WITH ERRORLEVEL==0"
    _answer(stub, verdict="fail", reason="defect", **junk)
    code, lines = _run("SN1", _ini(tmp_path, stub.url))
    assert code == 1 and "VERDICT=FAIL" in lines and lines[-1] == "EXIT WITH ERRORLEVEL==1"


def test_an_older_server_without_details_still_works(stub, tmp_path):
    _answer(stub)
    code, lines = _run("SN1", _ini(tmp_path, stub.url))
    assert code == 0 and not any(l.startswith("---") and "zones" in l for l in lines)
    assert "--- station ---" in lines and lines[-1] == "EXIT WITH ERRORLEVEL==0"
