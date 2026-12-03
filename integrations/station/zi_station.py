#!/usr/bin/env python3
"""Zone Inspect station client: a robot (Raspberry Pi) runs board inspections.

    recipe  ->  [ serial photo -> zone photos -> finish ]  ->  next board

Python 3.7+, standard library only. Use it as a module:

    from zi_station import Station
    st = Station("https://inspect.example.com", "apk_...", "INT38(2)", "robot-1")
    board = st.board(jpeg_of_the_code)            # the server reads the serial
    for zone in st.zones:                         # [{"n": 1, "label": "XP1", "box": [...]}, ...]
        answer = st.zone(zone["n"], jpeg_of_the_zone)
    result = st.finish()                          # {"verdict": "pass" | "fail", "url": ...}

or run it as a dry run on photos from a folder (no robot needed):

    python3 zi_station.py photos/      # photos/serial.jpg, photos/zone_1.jpg, zone_2.jpg ...

Settings come from zi_station.ini next to this file (see zi_station.ini.example).
The key is a station key: keep the ini file out of shared folders and git.
"""
import configparser
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

CLIENT_VERSION = "1"


class StationError(Exception):
    """The server said no. code is the machine-readable reason (no_board,
    board_open, code_not_found, recipe_changed, ...); http is the status."""

    def __init__(self, http, code, message):
        Exception.__init__(self, "%s (%s): %s" % (code, http, message))
        self.http, self.code, self.message = http, code, message


class Station:
    def __init__(self, url, key, recipe, station, timeout=60, retries=3):
        self.url, self.key = url.rstrip("/"), key
        self.recipe, self.station = recipe, station
        self.timeout, self.retries = timeout, retries
        self.session = None
        self.zones = []
        self.info = {}
        self.open()

    # --- transport ---------------------------------------------------------
    def _send(self, method, path, body=None, ctype=None):
        req = urllib.request.Request(self.url + path, data=body, method=method)
        req.add_header("X-Auth-Key", self.key)
        req.add_header("User-Agent", "zi_station/" + CLIENT_VERSION)
        if ctype:
            req.add_header("Content-Type", ctype)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                d = json.loads(e.read().decode("utf-8"))
            except ValueError:
                d = {}
            raise StationError(e.code, d.get("error", "http_%s" % e.code), d.get("message", ""))

    def _call(self, method, path, body=None, ctype=None):
        """A network failure is retried: every request is safe to repeat (a zone
        photo replaces itself, a second finish answers with the same record)."""
        last = None
        for attempt in range(self.retries):
            try:
                return self._send(method, path, body, ctype)
            except StationError as e:
                if e.http < 500:
                    raise
                last = e
            except (urllib.error.URLError, OSError) as e:
                last = e
            time.sleep(1 + 2 * attempt)
        raise last

    @staticmethod
    def _photo(jpeg):
        mark = uuid.uuid4().hex
        body = (("--%s\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"p.jpg\"\r\n"
                 "Content-Type: image/jpeg\r\n\r\n" % mark).encode() + jpeg
                + ("\r\n--%s--\r\n" % mark).encode())
        return body, "multipart/form-data; boundary=" + mark

    # --- the six requests --------------------------------------------------
    def open(self):
        """Load the recipe. Called at start, and again when the session is gone
        or the recipe changed."""
        body = json.dumps({"recipe": self.recipe, "station": self.station}).encode()
        self.info = self._call("POST", "/api/v1/station/session", body, "application/json")
        self.session, self.zones = self.info["session"], self.info["zones"]
        return self.info

    def board(self, jpeg):
        """Start a board with a photo of its code. Reopens the session once when
        the server lost it or another recipe version went to the line."""
        try:
            return self._call("POST", "/api/v1/station/%s/board" % self.session, *self._photo(jpeg))
        except StationError as e:
            if e.code not in ("session_not_found", "recipe_changed"):
                raise
            self.open()
            return self._call("POST", "/api/v1/station/%s/board" % self.session, *self._photo(jpeg))

    def zone(self, n, jpeg):
        return self._call("POST", "/api/v1/station/%s/zone/%d" % (self.session, n), *self._photo(jpeg))

    def finish(self):
        return self._call("POST", "/api/v1/station/%s/finish" % self.session)

    def abort(self):
        return self._call("POST", "/api/v1/station/%s/abort" % self.session)

    def state(self):
        return self._call("GET", "/api/v1/station/%s" % self.session)


def load_settings(path=None):
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "zi_station.ini")
    cp = configparser.ConfigParser(interpolation=None)
    if not cp.read(path, encoding="utf-8") or not cp.has_section("zone-inspect"):
        raise SystemExit("Settings file not found or has no [zone-inspect] section: " + path)
    s = cp["zone-inspect"]
    for name in ("url", "key", "recipe", "station"):
        if not s.get(name, "").strip():
            raise SystemExit("zi_station.ini: '%s' is not set" % name)
    return {k: s.get(k).strip() for k in ("url", "key", "recipe", "station")}


def run_board(st, capture, say=print):
    """One board. capture(what) returns JPEG bytes: what is "serial" or a zone
    dict from st.zones — move the arm there and take the picture. Returns the
    finish answer, or None when the board was dropped."""
    try:
        b = st.board(capture("serial"))
    except StationError as e:
        if e.code != "board_open":
            raise
        st.abort()                       # a board left over from a crash
        b = st.board(capture("serial"))
    say("board %s (%s), inspected before: %s" % (b["serial"], b["type"], b["previous"]["count"]))
    try:
        for z in st.zones:
            a = st.zone(z["n"], capture(z))
            say("  zone %d %-8s %-11s %s" % (a["zone"], a["label"], a["status"], a.get("verdict") or ""))
        r = st.finish()
    except StationError as e:
        if e.code in ("session_not_found", "no_board"):
            say("  the server lost this board (%s): it has to be inspected again" % e.code)
            return None
        raise
    say("  %s (%s), %d/%d zones  %s" % (r["verdict"].upper(), r["reason"], r["zones_checked"],
                                       r["zones_total"], r["url"]))
    return r


def main(argv):
    if len(argv) != 2:
        print(__doc__)
        return 2
    folder = argv[1]

    def capture(what):
        name = "serial.jpg" if what == "serial" else "zone_%d.jpg" % what["n"]
        with open(os.path.join(folder, name), "rb") as f:
            return f.read()

    cfg = load_settings()
    st = Station(cfg["url"], cfg["key"], cfg["recipe"], cfg["station"])
    print("recipe %s v%s%s, %d zones, session %s" % (
        st.info["recipe"]["name"], st.info["recipe"]["version"],
        " (trial)" if st.info["recipe"]["trial"] else "", len(st.zones), st.session))
    r = run_board(st, capture)
    return 0 if r and r["verdict"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
