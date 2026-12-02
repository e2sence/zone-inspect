#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Zone Inspect gate for a line system that can only run a command.

The line system scans a board's serial number at the end of an operation and
runs this script with it. The script asks Zone Inspect for the verdict of the
latest visual inspection of that board, prints it (the line system keeps the
output as the operation log) and reports the outcome twice: as the process
exit code and as the LAST line of the output:

    EXIT WITH ERRORLEVEL==0   the board was inspected, every zone is OK
    EXIT WITH ERRORLEVEL==1   defect, undecided warning, unfinished inspection,
                              or inspected with a trial recipe
    EXIT WITH ERRORLEVEL==2   no inspection found for this serial number
    EXIT WITH ERRORLEVEL==3   could not get an answer (network, key, settings)

After the verdict the output lists every zone of that inspection (score
against its limit, the known-defect check, decisions made by a person,
retakes), every other inspection ever saved for this serial number with its
link, and how long the server took to answer. These parts can be switched
off in zi_check.ini (details, history).

Usage:   python.exe zi_check.py <serial> [path\\to\\zi_check.ini]
Needs:   Python 3.7 or newer, nothing else to install.
Settings are read from zi_check.ini next to this file (see zi_check.ini.example).
"""
from __future__ import print_function

import configparser
import json
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_NOT_INSPECTED = 2
EXIT_ERROR = 3

SCRIPT_VERSION = "2"
HISTORY_DEFAULT = 10        # other inspections of the serial listed in the output

REASON_TEXT = {
    "ok": "all zones OK",
    "defect": "defect found",
    "warn": "warning not decided by the operator",
    "incomplete": "inspection not finished (unchecked zones)",
    "trial": "inspected with a trial recipe (not enough samples): not accepted as a pass",
}


def say(text=""):
    print(text)
    sys.stdout.flush()


class CheckError(Exception):
    """Anything that prevents a trustworthy answer."""


def load_settings(path):
    if not os.path.isfile(path):
        raise CheckError("settings file not found: %s" % path)
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding="utf-8-sig")
        cfg = parser["zone-inspect"]
    except (configparser.Error, KeyError, UnicodeDecodeError) as exc:
        raise CheckError("cannot read [zone-inspect] from %s (%s)" % (path, exc))

    url = cfg.get("url", "").strip().rstrip("/")
    key = cfg.get("key", "").strip()
    if not url.lower().startswith(("https://", "http://")):
        raise CheckError("setting 'url' must start with https://")
    if not key:
        raise CheckError("setting 'key' is empty")
    try:
        timeout = float(cfg.get("timeout", "8"))
    except ValueError:
        raise CheckError("setting 'timeout' must be a number of seconds")
    ca_file = cfg.get("ca_file", "").strip()
    if ca_file and not os.path.isabs(ca_file):
        ca_file = os.path.join(os.path.dirname(path), ca_file)
    if ca_file and not os.path.isfile(ca_file):
        raise CheckError("ca_file not found: %s" % ca_file)
    try:
        history = int(cfg.get("history", str(HISTORY_DEFAULT)))
    except ValueError:
        raise CheckError("setting 'history' must be a whole number")
    details = cfg.get("details", "yes").strip().lower()
    if details not in ("yes", "no", "true", "false", "1", "0", "on", "off"):
        raise CheckError("setting 'details' must be yes or no")
    return {
        "url": url,
        "key": key,
        "timeout": timeout,
        "ca_file": ca_file,
        "history": max(0, history),
        "details": details in ("yes", "true", "1", "on"),
        "template": cfg.get("template", "").strip(),
        "max_age_hours": cfg.get("max_age_hours", "").strip(),
    }


def ask_server(settings, serial):
    query = {"serial": serial}
    if settings["template"]:
        query["template"] = settings["template"]
    if settings["max_age_hours"]:
        query["max_age_hours"] = settings["max_age_hours"]
    url = settings["url"] + "/api/v1/verdict?" + urllib.parse.urlencode(query)
    request = urllib.request.Request(url, headers={
        "X-Auth-Key": settings["key"],
        "Accept": "application/json",
        "User-Agent": "zi_check/" + SCRIPT_VERSION,
    })
    context = None
    if url.lower().startswith("https://"):
        context = ssl.create_default_context(cafile=settings["ca_file"] or None)

    started = time.time()
    try:
        with urllib.request.urlopen(request, timeout=settings["timeout"],
                                    context=context) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        hint = {
            401: "the key is not accepted",
            403: "the key is not allowed to read verdicts",
            404: "the server does not know /api/v1/verdict (old version?)",
            503: "the server database is unavailable",
        }.get(exc.code, "unexpected answer")
        raise CheckError("server answered HTTP %d: %s" % (exc.code, hint))
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, ssl.SSLError):
            raise CheckError(
                "secure connection failed (%s). If this computer has outdated "
                "root certificates, set ca_file in zi_check.ini" % reason)
        if isinstance(reason, socket.timeout):
            raise CheckError("no answer within %g s" % settings["timeout"])
        raise CheckError("cannot reach %s (%s)" % (settings["url"], reason))
    except ssl.SSLError as exc:
        raise CheckError("secure connection failed (%s)" % exc)
    except socket.timeout:
        raise CheckError("no answer within %g s" % settings["timeout"])
    except (OSError, ValueError) as exc:
        raise CheckError("request failed (%s)" % exc)

    try:
        data = json.loads(body.decode("utf-8"))
    except ValueError:
        raise CheckError("server answer is not JSON (proxy or login page?)")
    if not isinstance(data, dict) or data.get("verdict") not in (
            "pass", "fail", "not_inspected"):
        raise CheckError("server answer has no verdict")
    data["_answer_ms"] = int(round((time.time() - started) * 1000))
    return data


def _num(value, digits=2):
    try:
        return ("%." + str(digits) + "f") % float(value)
    except (TypeError, ValueError):
        return "?"


def report_zones(data, say=say):
    """Every zone of the inspection the verdict is about. Never raises: this
    part is for the engineer reading the log, the verdict above stands alone."""
    details = data.get("details")
    if not isinstance(details, dict) or not details.get("zones"):
        return
    say("--- zones: score / OK limit (100% = at the limit) ---")
    for z in details["zones"]:
        status = str(z.get("status", "?")).upper()
        line = "z%02d %s: %s" % (int(z.get("index") or 0), z.get("label", "?"), status)
        if "limit" in z:
            line += " %s/%s (%s%%)" % (_num(z.get("score")), _num(z.get("limit")),
                                       z.get("load_pct", "?"))
        known = z.get("known_defect")
        if isinstance(known, dict):
            if known.get("hit"):
                what = "missing part" if known.get("type") == "missing" else "known defect"
                line += ", known-defect check HIT (%s)" % what
            else:
                line += ", known-defect check clear"
        if z.get("decision"):
            line += ", calculated %s, decided %s by a person" % (
                str(z.get("calculated", "?")).upper(), str(z["decision"]).upper())
        if z.get("retakes"):
            line += ", retaken %sx" % z["retakes"]
        say(line)
        for sub in z.get("subzones") or []:
            say("    subzone %s = %s%s" % (
                sub.get("label", "?"), str(sub.get("status", "?")).upper(),
                ", decided %s by a person" % str(sub["decision"]).upper()
                if sub.get("decision") else ""))
    closest = details.get("closest_to_limit")
    if isinstance(closest, dict):
        say("closest to its limit=%s %s%%" % (closest.get("label", "?"),
                                              closest.get("load_pct", "?")))
    if details.get("decided_by_person"):
        say("decided by a person=%s" % ", ".join(details["decided_by_person"]))
    if details.get("retaken"):
        say("retaken=%s" % ", ".join(
            "%s x%s" % (k, v) for k, v in sorted(details["retaken"].items())))
    if details.get("shooting_seconds") is not None:
        say("shooting time=%s s" % details["shooting_seconds"])
    if data.get("age_hours") is not None:
        say("age=%s h" % _num(data["age_hours"], 1))
    if details.get("changes_after_saving"):
        last = details.get("last_change") or {}
        say("changes after saving=%s, last by %s at %s UTC" % (
            details["changes_after_saving"], last.get("by") or "?",
            str(last.get("at", ""))[:19]))


def report_history(data, limit, say=say):
    """Every inspection ever saved for this serial number, newest first."""
    history = data.get("history")
    if not limit or not isinstance(history, list) or not history:
        return
    total = data.get("history_total") or len(history)
    say("--- history: %s inspection(s) of this serial, newest first ---" % total)
    passes = fails = 0
    for n, h in enumerate(history, 1):
        ok = h.get("verdict") == "pass" and h.get("reason") == "ok"
        passes += ok
        fails += not ok
        if n > limit:
            continue
        why = ""
        if not ok:
            zones = ", ".join(h.get("problem_zones") or [])
            why = " (%s%s)" % (h.get("reason") or "?", ": " + zones if zones else "")
        version = h.get("recipe_version")
        say("%d. %s %s%s %s%s%s %s/%s %s %s%s" % (
            n, str(h.get("timestamp", ""))[:19], "PASS" if ok else "FAIL", why,
            h.get("template", ""), " v%s" % version if version else "",
            " (trial)" if h.get("recipe_trial") else "",
            h.get("zones_checked", "?"), h.get("zones_total", "?"),
            h.get("operator", ""), h.get("url", ""),
            "  <= this verdict" if h.get("counted") else ""))
    shown = min(limit, len(history))
    if total > shown:
        say("(%s older not listed)" % (total - shown))
    say("history totals=%s pass, %s fail%s" % (
        passes, fails, "" if total <= len(history) else " (of the newest %s)" % len(history)))


def report_extras(data, settings, say=say):
    try:
        if settings.get("details", True):
            report_zones(data, say)
        report_history(data, settings.get("history", HISTORY_DEFAULT), say)
        if settings.get("station", True):
            say("--- station ---")
            say("answer time=%s ms" % data.get("_answer_ms", "?"))
            say("script=zi_check %s, Python %s" % (SCRIPT_VERSION, sys.version.split()[0]))
    except Exception as exc:        # the verdict is already printed and stands
        say("(details not shown: %s: %s)" % (type(exc).__name__, exc))


def report(data, settings=None, say=say):
    """Print the answer; return the exit code."""
    settings = settings or {}
    verdict = data["verdict"]
    if verdict == "not_inspected":
        say("VERDICT=NOT_INSPECTED")
        say("No saved Zone Inspect inspection for this serial number.")
        return EXIT_NOT_INSPECTED

    reason = data.get("reason", "")
    # A pass must be backed by the reason too; anything else is a fail.
    passed = verdict == "pass" and reason == "ok"
    say("VERDICT=%s" % ("PASS" if passed else "FAIL"))
    say("reason=%s" % REASON_TEXT.get(reason, reason or "unknown"))
    version = data.get("recipe_version")
    # "(trial)": the recipe went to the line with fewer samples than required.
    say("recipe=%s%s%s" % (data.get("template", ""),
                           " v%s" % version if version else "",
                           " (trial)" if data.get("recipe_trial") else ""))
    say("operator=%s" % data.get("operator", ""))
    say("inspected=%s (UTC+8)" % str(data.get("timestamp", ""))[:19])
    say("zones=%s/%s checked" % (data.get("zones_checked", "?"),
                                 data.get("zones_total", "?")))
    for zone in data.get("problem_zones") or []:
        say("zone %s = %s" % (zone.get("label", "?"),
                              str(zone.get("status", "?")).upper()))
    if data.get("inspections", 1) > 1:
        say("inspections of this serial=%s (the latest one counts)"
            % data["inspections"])
    say("result=%s" % data.get("url", ""))
    report_extras(data, settings, say)
    return EXIT_PASS if passed else EXIT_FAIL


def render(serial, data, settings=None):
    """The whole output for one server answer, as text, without printing: the
    Zone Inspect server shows it on a result's page. `settings` as from
    load_settings; {"station": False} leaves out the lines only a station knows."""
    lines = ["ZONE-INSPECT CHECK SN=%s" % serial]
    code = report(data, settings, lines.append)
    lines.append("EXIT WITH ERRORLEVEL==%d" % code)
    return "\n".join(lines), code


def run(argv):
    if len(argv) < 2 or len(argv) > 3:
        raise CheckError("usage: zi_check.py <serial> [path\\to\\zi_check.ini]")
    serial = argv[1].strip()
    say("ZONE-INSPECT CHECK SN=%s" % serial)
    if not serial or serial == "{0}":
        raise CheckError("no serial number was passed")
    here = os.path.dirname(os.path.abspath(__file__))
    settings = load_settings(argv[2] if len(argv) == 3
                             else os.path.join(here, "zi_check.ini"))
    return report(ask_server(settings, serial), settings)


def main():
    # Old consoles (cp866 / cp1251) must not crash on a non-ASCII zone name.
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    try:
        code = run(sys.argv)
    except CheckError as exc:
        say("VERDICT=ERROR")
        say("error=%s" % exc)
        code = EXIT_ERROR
    except BaseException as exc:      # never let a crash look like a pass
        say("VERDICT=ERROR")
        say("error=unexpected %s: %s" % (type(exc).__name__, exc))
        code = EXIT_ERROR
    say("EXIT WITH ERRORLEVEL==%d" % code)
    return code


if __name__ == "__main__":
    sys.exit(main())
