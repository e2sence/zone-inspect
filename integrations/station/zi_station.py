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

A phone can be the station's camera (no camera on the Pi needed). Pair it once:
st.camera() gives a link and a QR code, the phone opens it and stays on the
"Station camera" page. Then, in the robot's program:

    def capture(what):
        move_arm_to(what)          # "serial" or a zone dict
        return st.shot()           # JPEG taken by the phone

or shorter — st.board() and st.zone(n) with no picture make the server take
the frame from the paired phone itself (it does not travel through the Pi).

Command line:

    python3 zi_station.py photos/        dry run on photos from a folder:
                                         photos/serial.jpg, zone_1.jpg, zone_2.jpg ...
    python3 zi_station.py --phone        pair the phone (link + QR), then one board:
                                         point the phone, press Enter, for each picture
    python3 zi_station.py --phone-test   one frame from the phone into shot.jpg
    python3 zi_station.py --phone-shots DIR
                                         the same walk as --phone, but the frames are
                                         saved to DIR and nothing is inspected: good
                                         samples for the recipe, taken by this camera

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

CLIENT_VERSION = "3"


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
        self.cam = None                  # token of the paired phone, after camera()
        self.api = 1                     # version of the station API on the server, after open()
        self.open()

    # --- transport ---------------------------------------------------------
    def _send(self, method, path, body=None, ctype=None, raw=False):
        req = urllib.request.Request(self.url + path, data=body, method=method)
        req.add_header("X-Auth-Key", self.key)
        req.add_header("User-Agent", "zi_station/" + CLIENT_VERSION)
        if ctype:
            req.add_header("Content-Type", ctype)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = r.read()
                return data if raw else json.loads(data.decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                d = json.loads(e.read().decode("utf-8"))
            except ValueError:
                d = {}
            err = StationError(e.code, d.get("error", "http_%s" % e.code), d.get("message", ""))
            err.data = d                 # the whole answer: a refused board photo has "image"
            raise err

    def _call(self, method, path, body=None, ctype=None, raw=False):
        """A network failure is retried: every request is safe to repeat (a zone
        photo replaces itself, a second finish answers with the same record)."""
        last = None
        for attempt in range(self.retries):
            try:
                return self._send(method, path, body, ctype, raw)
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
        self.api = self.info.get("api", 1)     # 2: pictures, try_zone, zone_reference, shot(max_side)
        return self.info

    def _picture(self, jpeg):
        """Request body with the picture, or — no picture — with the paired
        phone's token: the server takes the frame itself."""
        if jpeg is not None:
            return self._photo(jpeg)
        if not self.cam:
            raise ValueError("no picture given and no phone paired (call camera() first)")
        return ("camera=" + self.cam).encode(), "application/x-www-form-urlencoded"

    def board(self, jpeg=None):
        """Start a board with a photo of its code (none: the paired phone takes
        it). Reopens the session once when the server lost it or another recipe
        version went to the line."""
        try:
            return self._call("POST", "/api/v1/station/%s/board" % self.session, *self._picture(jpeg))
        except StationError as e:
            if e.code not in ("session_not_found", "recipe_changed"):
                raise
            self.open()
            return self._call("POST", "/api/v1/station/%s/board" % self.session, *self._picture(jpeg))

    def zone(self, n, jpeg=None):
        return self._call("POST", "/api/v1/station/%s/zone/%d" % (self.session, n), *self._picture(jpeg))

    # --- pictures and teaching the camera positions (API 2) -----------------
    def try_zone(self, n, jpeg=None):
        """Does the frame show zone n as the recipe expects? The same check as
        zone(), plus "fit" — where the zone is in the frame — and nothing is
        written: no board is needed. For teaching the camera positions."""
        return self._call("POST", "/api/v1/station/%s/zone/%d/try" % (self.session, n),
                          *self._picture(jpeg))

    def zone_reference(self, n):
        """Zone n cut out of the reference, a JPEG."""
        return self._call("GET", "/api/v1/station/%s/zone/%d/reference.jpg" % (self.session, n),
                          raw=True)

    def image(self, url):
        """The JPEG behind "image" / "zone_image" of an answer. The server keeps
        the newest 20 pictures of the session for 10 minutes."""
        if not url.startswith(self.url + "/"):
            raise ValueError("not a picture of this server: " + url)
        return self._call("GET", url[len(self.url):], raw=True)

    # --- the phone as the station's camera ---------------------------------
    def camera(self, new=False):
        """Pair a phone: answers with its link ("url"), the QR code ("qr", rows
        of 0/1) and whether the phone is connected ("online"). new=True
        replaces the link — the old one stops working."""
        body = json.dumps({"station": self.station, "new": bool(new)}).encode()
        c = self._call("POST", "/api/v1/station/camera", body, "application/json")
        self.cam = c["token"]
        return c

    def camera_status(self):
        return self._call("GET", "/api/v1/station/camera/%s" % self.cam)

    def shot(self, timeout=10, max_side=None):
        """A JPEG taken by the paired phone right now. max_side (320..1920, API
        2): a smaller frame that comes faster — for a preview, not for samples."""
        path = "/api/v1/station/camera/%s/shot?timeout=%s" % (self.cam, timeout)
        if max_side:
            path += "&max=%d" % max_side
        return self._call("POST", path, raw=True)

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


def qr_text(rows):
    """QR for a terminal: two rows of the matrix per line of half blocks."""
    if len(rows) % 2:
        rows = rows + ["0" * len(rows[0])]
    glyph = {("0", "0"): "\u2588", ("0", "1"): "\u2580", ("1", "0"): "\u2584", ("1", "1"): " "}
    return "\n".join("".join(glyph[(a, b)] for a, b in zip(rows[i], rows[i + 1]))
                     for i in range(0, len(rows), 2))


def pair_phone(st, say=print, wait=300):
    """Show the link and the QR, wait until the phone is on the camera page."""
    c = st.camera()
    if not c["online"]:
        say(qr_text(c["qr"]))
        say(c["url"])
        say("Open this link on the phone (scan the code), press Start camera. Waiting...")
        t0 = time.time()
        while not st.camera_status()["online"]:
            if time.time() - t0 > wait:
                raise SystemExit("The phone did not connect in %d s" % wait)
            time.sleep(1)
    say("phone connected, station %s" % c["station"])
    return c


def name_of(what):
    return "the board's code" if what == "serial" else "zone %d %s" % (what["n"], what["label"])


def main(argv):
    if len(argv) >= 2 and argv[1].startswith("--phone"):
        return main_phone(argv)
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


def main_phone(argv):
    mode = argv[1]
    if mode not in ("--phone", "--phone-test", "--phone-shots") or (
            len(argv) != (3 if mode == "--phone-shots" else 2)):
        print(__doc__)
        return 2
    cfg = load_settings()
    st = Station(cfg["url"], cfg["key"], cfg["recipe"], cfg["station"])
    pair_phone(st)
    if mode == "--phone-test":
        t0 = time.time()
        jpeg = st.shot()
        with open("shot.jpg", "wb") as f:
            f.write(jpeg)
        print("shot.jpg: %d bytes, %s, %.2f s" % (len(jpeg), st.camera_status().get("frame_size"),
                                                 time.time() - t0))
        return 0
    if mode == "--phone-shots":
        folder = argv[2]
        os.makedirs(folder, exist_ok=True)
        for what in ["serial"] + st.zones:
            input("Point the phone at %s and press Enter " % name_of(what))
            name = "serial.jpg" if what == "serial" else "zone_%d.jpg" % what["n"]
            with open(os.path.join(folder, name), "wb") as f:
                f.write(st.shot())
            print("  saved " + name)
        return 0

    def capture(what):
        input("Point the phone at %s and press Enter " % name_of(what))
        return None                      # no picture: the server takes the phone's frame

    r = run_board(st, capture)
    return 0 if r and r["verdict"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
