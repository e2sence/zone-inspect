"""A phone as the station's camera: pairing, a shot on request, who may ask."""

import io
import threading
import time

import pytest

KEY = {"X-Auth-Key": "apk_test-station-key"}             # group line1
KEY2 = {"X-Auth-Key": "apk_test-station-line2"}
READ = {"X-Auth-Key": "apk_test-read-key"}
JPEG = b"\xff\xd8\xff\xe0" + b"frame-one" * 50 + b"\xff\xd9"


def _pair(client, station="cam-robot", key=KEY, **more):
    return client.post("/api/v1/station/camera", json={"station": station, **more}, headers=key)


def _frame(client, token, seq, data=JPEG, **form):
    return client.post(f"/api/mobile/{token}/cam/{seq}",
                       data={"photo": (io.BytesIO(data), "f.jpg"), **form},
                       content_type="multipart/form-data")


def _shot_in_thread(flask_app, token, key=KEY, timeout=5, path=None):
    """Ask for a shot from another thread; returns (thread, box) — box["r"] is the response."""
    box = {}

    def run():
        with flask_app.test_client() as c:
            box["r"] = c.post(path or f"/api/v1/station/camera/{token}/shot?timeout={timeout}", headers=key)

    t = threading.Thread(target=run)
    t.start()
    return t, box


def _phone_sees_shot(client, token, tries=60):
    for _ in range(tries):
        shot = client.get(f"/api/mobile/{token}/cam").get_json()["shot"]
        if shot:
            return shot
        time.sleep(0.05)
    raise AssertionError("the phone was never asked for a frame")


class TestPairing:
    def test_link_qr_and_the_same_token_again(self, client):
        r = _pair(client)
        assert r.status_code == 200, r.get_json()
        c = r.get_json()
        assert c["station"] == "cam-robot" and c["online"] is False and c["shots"] == 0
        assert c["url"].endswith("/mobile/station?token=" + c["token"])
        assert len(c["qr"]) == len(c["qr"][0]) > 20 and set("".join(c["qr"])) == {"0", "1"}
        assert _pair(client).get_json()["token"] == c["token"]
        assert _pair(client, "cam-other").get_json()["token"] != c["token"]
        assert _pair(client, key=KEY2).get_json()["token"] != c["token"]      # another line, same name
        txt = client.get(f"/api/v1/station/camera/{c['token']}/qr", headers=KEY)
        assert txt.status_code == 200 and c["url"] in txt.get_data(as_text=True)
        assert "█" in txt.get_data(as_text=True)

    def test_new_link_kills_the_old_one(self, client):
        old = _pair(client, "cam-renew").get_json()["token"]
        assert client.get(f"/api/mobile/{old}/cam").status_code == 200
        new = _pair(client, "cam-renew", new=True).get_json()["token"]
        assert new != old
        assert client.get(f"/api/mobile/{old}/cam").status_code == 404
        assert _frame(client, old, 1).status_code == 404
        assert client.get(f"/api/v1/station/camera/{old}", headers=KEY).get_json()["error"] == "camera_not_found"
        assert client.get(f"/api/mobile/{new}/cam").get_json() == {"station": "cam-renew", "shot": 0, "max": None}

    def test_who_may_pair_and_shoot(self, client):
        token = _pair(client, "cam-keys").get_json()["token"]
        assert client.post("/api/v1/station/camera", json={"station": "x"}).status_code == 401
        assert _pair(client, key=READ).status_code == 403
        assert _pair(client, station="").status_code == 400
        assert client.post(f"/api/v1/station/camera/{token}/shot", headers=READ).status_code == 403
        r = client.post(f"/api/v1/station/camera/{token}/shot", headers=KEY2)
        assert r.status_code == 404 and r.get_json()["error"] == "camera_not_found"
        assert client.get(f"/api/v1/station/camera/{token}", headers=KEY2).status_code == 404
        assert client.get(f"/api/v1/station/camera/{token}", headers=READ).get_json()["online"] is False

    def test_the_camera_link_is_only_a_camera(self, client, authed_client, session_with_zones):
        import app as app_module
        token = _pair(client, "cam-only").get_json()["token"]
        assert client.get(f"/api/mobile/{token}/info").status_code == 404
        assert client.post(f"/api/mobile/{token}/zone_photo",
                           data={"photo": (io.BytesIO(JPEG), "p.jpg")},
                           content_type="multipart/form-data").status_code == 404
        assert client.post(f"/api/mobile/{token}/skip").status_code == 404
        # a desktop cannot take the link over for its own session
        sid, _ = session_with_zones
        got = authed_client.post(f"/api/session/{sid}/mobile_qr", json={"prev_token": token}).get_json()["token"]
        assert got != token and app_module._mobile_tokens[token]["mode"] == "station_cam"
        authed_client.delete_cookie("pcb_auth_key")
        # the address next to the sessions' one does not break
        r = client.get("/api/v1/station/camera", headers=KEY)
        assert r.status_code == 404 and r.get_json()["error"] == "session_not_found"
        page = client.get("/mobile/station?token=" + token)
        assert page.status_code == 200 and b"Start camera" in page.data

    def test_link_survives_a_restart(self, client):
        import app as app_module
        token = _pair(client, "cam-restart").get_json()["token"]
        kept = app_module._read_mobile_tokens_file()
        assert kept[token]["mode"] == "station_cam" and kept[token]["station"] == "cam-restart"
        assert kept[token]["group"] == "line1"


class TestShot:
    def test_phone_offline_is_said_at_once(self, client):
        token = _pair(client, "cam-off").get_json()["token"]
        t0 = time.time()
        r = client.post(f"/api/v1/station/camera/{token}/shot", headers=KEY)
        assert r.status_code == 409 and r.get_json()["error"] == "camera_offline"
        assert time.time() - t0 < 1

    def test_a_shot_is_the_phones_frame(self, flask_app, client):
        import app as app_module
        from tests.conftest import FAKE_R2
        token = _pair(client, "cam-shot").get_json()["token"]
        assert client.get(f"/api/mobile/{token}/cam").get_json()["shot"] == 0   # the phone is here
        in_r2, on_disk = set(FAKE_R2), set(p.name for p in app_module.UPLOAD_DIR.iterdir())
        t, box = _shot_in_thread(flask_app, token)
        seq = _phone_sees_shot(client, token)
        assert seq == 1
        assert _frame(client, token, seq, w="1920", h="1080").get_json() == {"status": "ok", "shot": 1}
        t.join(10)
        r = box["r"]
        assert r.status_code == 200 and r.mimetype == "image/jpeg" and r.headers["X-Shot-Seq"] == "1"
        assert r.data == JPEG
        # sent twice, or late: refused, and nothing is kept
        assert _frame(client, token, seq).status_code == 409
        assert app_module._station_cams[token]["frame"] is None
        assert client.get(f"/api/mobile/{token}/cam").get_json()["shot"] == 0
        st = client.get(f"/api/v1/station/camera/{token}", headers=KEY).get_json()
        assert st["online"] is True and st["shots"] == 1 and st["frame_size"] == [1920, 1080]
        # the frame went nowhere but to the station
        assert set(FAKE_R2) == in_r2 and set(p.name for p in app_module.UPLOAD_DIR.iterdir()) == on_disk

    def test_a_smaller_frame_for_a_preview(self, flask_app, client):
        import cv2
        import numpy as np
        token = _pair(client, "cam-small").get_json()["token"]
        assert client.get(f"/api/mobile/{token}/cam").get_json() == {"station": "cam-small", "shot": 0, "max": None}
        for bad in ("100", "5000", "big"):
            r = client.post(f"/api/v1/station/camera/{token}/shot?max={bad}", headers=KEY)
            assert r.status_code == 400 and r.get_json()["error"] == "bad_request"
        full = cv2.imencode(".jpg", np.random.default_rng(2).integers(0, 255, (1080, 1920, 3), dtype=np.uint8))[1].tobytes()
        # the phone is told the size; one that does not know of it (an old page) sends the full frame
        t, box = _shot_in_thread(flask_app, token, path=f"/api/v1/station/camera/{token}/shot?max=640")
        for _ in range(60):
            d = client.get(f"/api/mobile/{token}/cam").get_json()
            if d["shot"]:
                break
            time.sleep(0.05)
        assert d["max"] == 640
        assert _frame(client, token, d["shot"], data=full).status_code == 200
        t.join(10)
        got = cv2.imdecode(np.frombuffer(box["r"].data, np.uint8), cv2.IMREAD_COLOR)
        assert box["r"].status_code == 200 and got.shape[:2] == (360, 640)
        # a phone that did make it small: its frame goes through as it is
        small = cv2.imencode(".jpg", np.full((360, 640, 3), 70, np.uint8))[1].tobytes()
        t, box = _shot_in_thread(flask_app, token, path=f"/api/v1/station/camera/{token}/shot?max=640")
        assert _frame(client, token, _phone_sees_shot(client, token), data=small).status_code == 200
        t.join(10)
        assert box["r"].data == small
        # the next full shot is not made small
        t, box = _shot_in_thread(flask_app, token)
        seq = _phone_sees_shot(client, token)
        assert client.get(f"/api/mobile/{token}/cam").get_json()["max"] is None
        assert _frame(client, token, seq, data=full).status_code == 200
        t.join(10)
        assert box["r"].data == full

    def test_the_waiting_request_of_the_phone_is_woken(self, flask_app, client):
        token = _pair(client, "cam-wait").get_json()["token"]
        got = {}

        def phone():
            with flask_app.test_client() as c:
                t0 = time.time()
                got["d"] = c.get(f"/api/mobile/{token}/cam?wait=8").get_json()
                got["t"] = time.time() - t0
                _frame(c, token, got["d"]["shot"])

        p = threading.Thread(target=phone)
        p.start()
        for _ in range(100):                                   # the phone's request is waiting
            if client.get(f"/api/v1/station/camera/{token}", headers=KEY).get_json()["online"]:
                break
            time.sleep(0.02)
        r = client.post(f"/api/v1/station/camera/{token}/shot?timeout=5", headers=KEY)
        p.join(10)
        assert r.status_code == 200 and r.data == JPEG
        assert got["d"]["shot"] == 1 and got["t"] < 4          # answered when asked, not after 8 s

    def test_wrong_frames_do_not_replace_the_right_one(self, flask_app, client):
        token = _pair(client, "cam-seq").get_json()["token"]
        client.get(f"/api/mobile/{token}/cam")
        assert _frame(client, token, 1).status_code == 409                    # nobody asked
        t, box = _shot_in_thread(flask_app, token)
        seq = _phone_sees_shot(client, token)
        assert _frame(client, token, seq + 5).status_code == 409              # not this number
        assert _frame(client, token, seq, data=b"GIF89a....").status_code == 400
        other = b"\xff\xd8" + b"the-right-one" * 30
        assert _frame(client, token, seq, data=other).status_code == 200
        t.join(10)
        assert box["r"].data == other

    def test_timeout_and_a_late_frame(self, client):
        import app as app_module
        token = _pair(client, "cam-late").get_json()["token"]
        client.get(f"/api/mobile/{token}/cam")
        r = client.post(f"/api/v1/station/camera/{token}/shot?timeout=0.2", headers=KEY)
        assert r.status_code == 504 and r.get_json()["error"] == "camera_timeout"
        assert _frame(client, token, 1).status_code == 409                    # too late
        assert app_module._station_cams[token]["frame"] is None

    def test_one_shot_at_a_time(self, flask_app, client):
        token = _pair(client, "cam-busy").get_json()["token"]
        client.get(f"/api/mobile/{token}/cam")
        t, box = _shot_in_thread(flask_app, token, timeout=3)
        seq = _phone_sees_shot(client, token)
        r = client.post(f"/api/v1/station/camera/{token}/shot", headers=KEY)
        assert r.status_code == 409 and r.get_json()["error"] == "camera_busy"
        _frame(client, token, seq)
        t.join(10)
        assert box["r"].status_code == 200

    def test_cleanup_drops_a_frame_nobody_took_and_dead_links(self, client):
        import app as app_module
        token = _pair(client, "cam-clean").get_json()["token"]
        st = app_module._cam_state(token)
        st["frame"], st["frame_at"] = JPEG, time.time() - 31
        app_module._cleanup_station_cams()
        assert st["frame"] is None and token in app_module._station_cams
        with app_module._MOBILE_TOKENS_LOCK:
            del app_module._mobile_tokens[token]
        app_module._cleanup_station_cams()
        assert token not in app_module._station_cams
