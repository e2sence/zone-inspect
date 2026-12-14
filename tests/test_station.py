"""Station API: a robot runs inspections — recipe, then per board: serial
photo, zone photos, finish."""

import io

import pytest

from tests.synth import shoot
from tests.test_recipes import (_add, _calibrate, _new_recipe, _upload_reference,
                                board, mongo, nn)          # noqa: F401  (fixtures)

KEY = {"X-Auth-Key": "apk_test-station-key"}             # group line1
KEY2 = {"X-Auth-Key": "apk_test-station-line2"}
READ = {"X-Auth-Key": "apk_test-read-key"}
A = {"x": 0.08, "y": 0.20, "w": 0.30, "h": 0.40, "label": "A", "subzones": []}
B = {"x": 0.55, "y": 0.20, "w": 0.30, "h": 0.40, "label": "B", "subzones": []}
BOTH = {"x": 0.08, "y": 0.20, "w": 0.77, "h": 0.40}
NAME = "Robot board"


def _photo(data: bytes):
    return {"data": {"photo": (io.BytesIO(data), "p.jpg")}, "content_type": "multipart/form-data"}


@pytest.fixture()
def recipe(mongo, nn, authed_client, board):
    """Published (trial) two-zone recipe named NAME; one per test database."""
    import app as app_module
    doc = app_module._templates_col.find_one({"name": NAME, "zones.0": {"$exists": True}})
    if doc:
        authed_client.delete_cookie("pcb_auth_key")      # the station has a key, no login
        return doc["id"]
    tid = _new_recipe(authed_client, NAME)
    _upload_reference(authed_client, tid, board)
    assert authed_client.put(f"/api/recipes/{tid}/draft", json={"zones": [A, B]}).status_code == 200
    for i in range(5):
        _add(authed_client, tid, shoot(board, BOTH, quality=82 + i, brightness=i * 3),
             "good", "robot cam", "1")
    _calibrate(authed_client, tid)
    assert authed_client.post(f"/api/recipes/{tid}/publish",
                              json={"trial": True, "trial_reason": "test recipe"}).status_code == 200
    authed_client.delete_cookie("pcb_auth_key")
    return tid


@pytest.fixture()
def codes(monkeypatch):
    """What the server 'reads' in the next serial photo."""
    import app as app_module
    found = [{"type": "DataMatrix", "data": "77-ROBOT-1"}]
    monkeypatch.setattr(app_module, "detect_codes", lambda img, **k: list(found))
    return found


def _open(client, station="robot-1", key=KEY, name=NAME):
    return client.post("/api/v1/station/session", json={"recipe": name, "station": station}, headers=key)


class TestStationCycle:
    def test_whole_board_then_the_next_one(self, client, recipe, board, codes):
        import app as app_module
        r = _open(client)
        assert r.status_code == 200, r.get_json()
        o = r.get_json()
        sid = o["session"]
        assert o["recipe"]["name"] == NAME and o["recipe"]["version"] == 1 and o["recipe"]["trial"] is True
        assert [z["n"] for z in o["zones"]] == [1, 2] and o["zones"][0]["label"] == "A"
        assert o["zones"][1]["box"] == [0.55, 0.2, 0.3, 0.4] and o["serial_mask"] == "77"
        ref = client.get(f"/api/v1/station/{sid}/reference.jpg", headers=KEY)
        assert ref.status_code == 200 and ref.data[:2] == b"\xff\xd8"

        st = client.get(f"/api/v1/station/{sid}", headers=KEY).get_json()
        assert st["state"] == "idle" and st["serial"] is None and st["remaining"] == [1, 2]
        assert st["last_result"] is None

        b = client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH))).get_json()
        assert b["serial"] == "77-ROBOT-1" and "mask_ok" not in b
        assert b["previous"] == {"count": 0, "last": None} and b["remaining"] == [1, 2]

        z = client.post(f"/api/v1/station/{sid}/zone/2", headers=KEY, **_photo(shoot(board, BOTH, quality=84, brightness=6)))
        assert z.status_code == 200, z.get_json()
        z = z.get_json()
        assert z["zone"] == 2 and z["label"] == "B" and z["status"] == "ok"
        assert z["score"] < z["limit"] and z["checked"] == [2] and z["remaining"] == [1]

        st = client.get(f"/api/v1/station/{sid}", headers=KEY).get_json()
        assert st["state"] == "board" and st["serial"] == "77-ROBOT-1" and st["overall_so_far"] == "ok"
        assert [x["status"] for x in st["zones"]] == [None, "ok"]

        z = client.post(f"/api/v1/station/{sid}/zone/1", headers=KEY,
                        **_photo(shoot(board, BOTH, defect=True, quality=87))).get_json()
        assert z["zone"] == 1 and z["status"] in ("warn", "defect") and z["remaining"] == []
        assert z["verdict"].startswith(("Warning", "Defect"))

        f = client.post(f"/api/v1/station/{sid}/finish", headers=KEY)
        assert f.status_code == 200, f.get_json()
        f = f.get_json()
        assert f["serial"] == "77-ROBOT-1" and f["verdict"] == "fail" and f["zones_checked"] == 2
        assert f["problem_zones"][0]["label"] == "A" and f["url"].endswith("/r/" + f["result_id"])
        rec = app_module._results_col.find_one({"result_id": f["result_id"]})
        assert rec["operator"] == "robot-1" and rec["station"] == "robot-1" and rec["group"] == "line1"
        assert rec["zones"][0]["operator"] == "robot-1"

        again = client.post(f"/api/v1/station/{sid}/finish", headers=KEY).get_json()
        assert again["result_id"] == f["result_id"] and again["repeated"] is True
        assert app_module._results_col.count_documents({"serial": "77-ROBOT-1"}) == 1

        st = client.get(f"/api/v1/station/{sid}", headers=KEY).get_json()
        assert st["state"] == "idle" and st["last_result"]["result_id"] == f["result_id"]
        # the line system reads this board with its own key, as any other
        v = client.get("/api/v1/verdict?serial=77-ROBOT-1", headers=READ).get_json()
        assert v["verdict"] == "fail" and v["result_id"] == f["result_id"]

        # next board on the same session; the serial was seen before
        codes[0]["data"] = "77-ROBOT-1"
        b = client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH))).get_json()
        assert b["previous"] == {"count": 1, "last": "fail"}
        assert client.post(f"/api/v1/station/{sid}/abort", headers=KEY).get_json()["aborted"] == "77-ROBOT-1"
        assert app_module._results_col.count_documents({"serial": "77-ROBOT-1"}) == 1

    def test_unfinished_board_is_saved_as_not_passed(self, client, recipe, board, codes):
        codes[0]["data"] = "77-ROBOT-HALF"
        sid = _open(client, "robot-half").get_json()["session"]
        client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH)))
        assert client.post(f"/api/v1/station/{sid}/zone/1", headers=KEY,
                           **_photo(shoot(board, BOTH, quality=84, brightness=6))).get_json()["status"] == "ok"
        f = client.post(f"/api/v1/station/{sid}/finish", headers=KEY).get_json()
        assert f["verdict"] == "fail" and f["reason"] == "incomplete"
        assert f["zones_checked"] == 1 and f["zones_total"] == 2

    def test_a_photo_is_checked_as_the_named_zone_or_not_at_all(self, client, recipe, board, codes):
        import app as app_module
        codes[0]["data"] = "77-ROBOT-STRICT"
        sid = _open(client, "robot-strict").get_json()["session"]
        client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH)))
        # zone A only in the frame, sent as zone 2
        z = client.post(f"/api/v1/station/{sid}/zone/2", headers=KEY, **_photo(shoot(board, A))).get_json()
        assert z["status"] == "not_matched" and z["checked"] == [] and z["verdict"]
        assert app_module.sessions[sid]["checked"] == {}
        # the same zone sent twice replaces itself
        for q in (86, 90):
            z = client.post(f"/api/v1/station/{sid}/zone/1", headers=KEY,
                            **_photo(shoot(board, A, quality=q))).get_json()
            assert z["status"] in ("ok", "warn", "defect") and z["checked"] == [1]


class TestStationRules:
    def test_wrong_order(self, client, recipe, board, codes):
        sid = _open(client, "robot-order").get_json()["session"]
        z = client.post(f"/api/v1/station/{sid}/zone/1", headers=KEY, **_photo(shoot(board, BOTH)))
        assert z.status_code == 409 and z.get_json()["error"] == "no_board"
        f = client.post(f"/api/v1/station/{sid}/finish", headers=KEY)
        assert f.status_code == 409 and f.get_json()["error"] == "no_board"
        assert client.post(f"/api/v1/station/{sid}/abort", headers=KEY).status_code == 200
        client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH)))
        f = client.post(f"/api/v1/station/{sid}/finish", headers=KEY)
        assert f.status_code == 409 and f.get_json()["error"] == "no_zones"
        b = client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH)))
        assert b.status_code == 409 and b.get_json()["error"] == "board_open"
        z = client.post(f"/api/v1/station/{sid}/zone/3", headers=KEY, **_photo(shoot(board, BOTH)))
        assert z.status_code == 404 and z.get_json()["error"] == "zone_not_found"
        z = client.post(f"/api/v1/station/{sid}/zone/1", headers=KEY, **_photo(b"not a picture"))
        assert z.status_code == 422 and z.get_json()["error"] == "bad_photo"

    def test_serial_photo_without_a_code(self, client, recipe, board, codes):
        sid = _open(client, "robot-nocode").get_json()["session"]
        codes.clear()
        b = client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH)))
        assert b.status_code == 422 and b.get_json()["error"] == "code_not_found"
        assert client.get(f"/api/v1/station/{sid}", headers=KEY).get_json()["state"] == "idle"

    def test_the_code_that_fits_the_mask_is_the_serial(self, client, recipe, board, codes):
        sid = _open(client, "robot-mask").get_json()["session"]
        codes[:] = [{"type": "QRCode", "data": "LOT-5"}, {"type": "DataMatrix", "data": "77-B"}]
        b = client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH))).get_json()
        assert b["serial"] == "77-B" and len(b["all_codes"]) == 2
        client.post(f"/api/v1/station/{sid}/abort", headers=KEY)
        # another product: the board is not started
        codes[:] = [{"type": "QRCode", "data": "LOT-5"}]
        b = client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH)))
        assert b.status_code == 422 and b.get_json()["error"] == "wrong_board"
        assert "LOT-5" in b.get_json()["message"] and b.get_json()["all_codes"][0]["data"] == "LOT-5"
        assert client.get(f"/api/v1/station/{sid}", headers=KEY).get_json()["state"] == "idle"

    def test_session_gone_and_reopened(self, client, recipe, board, codes):
        import app as app_module
        sid = _open(client, "robot-re").get_json()["session"]
        client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH)))
        sid2 = _open(client, "robot-re").get_json()["session"]       # the program restarted
        assert sid2 != sid and sid not in app_module.sessions
        r = client.get(f"/api/v1/station/{sid}", headers=KEY)
        assert r.status_code == 404 and r.get_json()["error"] == "session_not_found"
        assert client.get(f"/api/v1/station/{sid2}", headers=KEY).get_json()["state"] == "idle"
        assert app_module.sessions[sid2]["_ttl"] == app_module.STATION_TTL

    def test_recipe_changed_under_the_station(self, client, recipe, board, codes):
        import app as app_module
        sid = _open(client, "robot-ver").get_json()["session"]
        app_module.sessions[sid]["template_version"] = 0             # as if opened on an older version
        b = client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH)))
        assert b.status_code == 409 and b.get_json()["error"] == "recipe_changed"

    def test_unknown_recipe_and_missing_fields(self, client, recipe):
        assert _open(client, name="No such").get_json()["error"] == "recipe_not_found"
        assert _open(client, station="").status_code == 400
        assert client.post("/api/v1/station/session", json={"station": "x"}, headers=KEY).status_code == 400
        byid = client.post("/api/v1/station/session", json={"recipe_id": recipe, "station": "robot-id"},
                           headers=KEY)
        assert byid.status_code == 200 and byid.get_json()["recipe"]["id"] == recipe


class TestStationKeys:
    def test_who_may_do_what(self, client, recipe, board, codes):
        sid = _open(client, "robot-keys").get_json()["session"]
        # no key, a read-only key
        assert client.post("/api/v1/station/session", json={"recipe": NAME, "station": "x"}).status_code == 401
        assert _open(client, key=READ).status_code == 403
        assert client.post(f"/api/v1/station/{sid}/abort", headers=READ).status_code == 403
        assert client.get(f"/api/v1/station/{sid}", headers=READ).status_code == 200   # a panel may watch
        # another line's station does not see this session
        assert client.get(f"/api/v1/station/{sid}", headers=KEY2).status_code == 404
        assert client.post(f"/api/v1/station/{sid}/abort", headers=KEY2).status_code == 404
        # a station key is for the station API and reading, nothing else
        assert client.get("/api/v1/verdict?serial=NOPE", headers=KEY).status_code == 200
        assert client.get("/api/templates", headers=KEY).status_code == 403
        assert client.post("/api/recipes", json={"name": "x"}, headers=KEY).status_code == 403
        assert client.post("/api/session/whatever/save_result", json={}, headers=KEY).status_code == 403
        # a person with a full login may drive it too (trying it from a terminal)
        client.set_cookie("pcb_auth_key", "test-admin-key-0000")
        assert client.get(f"/api/v1/station/{sid}").status_code == 200


class TestStationClient:
    """integrations/station/zi_station.py against a real HTTP server."""

    def test_the_example_program_runs_a_board(self, flask_app, client, recipe, board, codes, tmp_path):
        import importlib.util, pathlib, threading
        from werkzeug.serving import make_server
        import app as app_module
        path = pathlib.Path(app_module.__file__).parent / "integrations/station/zi_station.py"
        spec = importlib.util.spec_from_file_location("zi_station", path)
        zs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(zs)
        srv = make_server("127.0.0.1", 0, flask_app, threaded=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            codes[0]["data"] = "77-ROBOT-PI"
            st = zs.Station("http://127.0.0.1:%d" % srv.server_port, KEY["X-Auth-Key"], NAME, "robot-pi")
            assert [z["label"] for z in st.zones] == ["A", "B"]
            shots = []

            def capture(what):
                shots.append(what if what == "serial" else what["n"])
                return shoot(board, BOTH, quality=84, brightness=6)

            lines = []
            r = zs.run_board(st, capture, say=lines.append)
            assert shots == ["serial", 1, 2]
            assert r["serial"] == "77-ROBOT-PI" and r["zones_checked"] == 2 and r["reason"] == "trial"
            assert "FAIL (trial), 2/2 zones" in lines[-1]
            assert st.state()["state"] == "idle"
            # the server forgot the session (restart): the next board opens a new one
            old = st.session
            app_module.sessions.pop(old)
            codes[0]["data"] = "77-ROBOT-PI2"
            assert zs.run_board(st, capture, say=lines.append)["serial"] == "77-ROBOT-PI2"
            assert st.session != old
            # a board left open by a crash is dropped, the new one goes on
            st.board(capture("serial"))
            assert zs.run_board(st, capture, say=lines.append)["zones_checked"] == 2
            with pytest.raises(zs.StationError) as e:
                st.zone(1, shoot(board, BOTH))
            assert e.value.code == "no_board" and e.value.http == 409
            # API 2: pictures, a try without a board, the zone's reference
            assert st.api == 2
            t = st.try_zone(2, shoot(board, BOTH, quality=84, brightness=6))
            assert t["status"] == "ok" and t["fit"]["aligned"] is True and "checked" not in t
            assert st.image(t["image"])[:2] == b"\xff\xd8" and st.image(t["zone_image"])[:2] == b"\xff\xd8"
            assert st.zone_reference(2)[:2] == b"\xff\xd8"
            assert st.state()["state"] == "idle"
            with pytest.raises(ValueError):
                st.image("http://elsewhere.example/api/v1/station/x/image/1.jpg")
            codes.clear()                        # a serial photo with no code: the picture is in the refusal
            with pytest.raises(zs.StationError) as e:
                st.board(capture("serial"))
            assert e.value.code == "code_not_found" and st.image(e.value.data["image"])[:2] == b"\xff\xd8"
        finally:
            srv.shutdown()


def _jpeg(data: bytes):
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    assert img is not None, "not a picture"
    return img


class TestStationPictures:
    """API 2: the station sees what was shot — the frame a decision was made
    on, the zone as it was compared, the zone's reference — and can try a
    frame on a zone without a board."""

    def test_the_version_is_in_every_answer(self, client, recipe):
        r = _open(client, "robot-ver")
        assert r.headers["X-Station-Api"] == "2" and r.get_json()["api"] == 2
        sid = r.get_json()["session"]
        st = client.get(f"/api/v1/station/{sid}", headers=KEY)
        assert st.headers["X-Station-Api"] == "2" and st.get_json()["api"] == 2
        bad = client.post("/api/v1/station/nope/finish", headers=KEY)
        assert bad.status_code == 404 and bad.headers["X-Station-Api"] == "2"
        assert "X-Station-Api" not in client.get("/api/v1/verdict?serial=1", headers=READ).headers

    def test_board_and_zone_answers_carry_pictures(self, client, recipe, board, codes):
        codes[0]["data"] = "77-ROBOT-PIC"
        sid = _open(client, "robot-pic").get_json()["session"]
        b = client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH))).get_json()
        prefix = f"/api/v1/station/{sid}/image/"
        assert prefix in b["image"] and b["image"].endswith(".jpg")
        path = b["image"][b["image"].index("/api/"):]
        got = client.get(path, headers=KEY)
        assert got.status_code == 200 and got.mimetype == "image/jpeg"
        assert max(_jpeg(got.data).shape[:2]) <= 1280 and len(got.data) <= 300_000
        # by key only: the line's read key may look, another group and nobody may not
        assert client.get(path, headers=READ).status_code == 200
        assert client.get(path, headers=KEY2).get_json()["error"] == "session_not_found"
        assert client.get(path).status_code == 401
        # asked again, the same picture
        assert client.get(path, headers=KEY).data == got.data

        z = client.post(f"/api/v1/station/{sid}/zone/1", headers=KEY,
                        **_photo(shoot(board, BOTH, defect=True, quality=87))).get_json()
        assert z["status"] in ("warn", "defect") and z["checked"] == [1]
        frame = client.get(z["image"][z["image"].index("/api/"):], headers=KEY)
        crop = client.get(z["zone_image"][z["zone_image"].index("/api/"):], headers=KEY)
        assert frame.status_code == 200 and crop.status_code == 200
        # the frame is the whole shot with marks drawn on it, the zone picture is the zone alone
        clean = _jpeg(shoot(board, BOTH, defect=True, quality=87))
        marked = _jpeg(frame.data)
        assert marked.shape[1] / marked.shape[0] == pytest.approx(clean.shape[1] / clean.shape[0], rel=0.02)
        import cv2
        import numpy as np
        same = cv2.resize(clean, (marked.shape[1], marked.shape[0]))
        assert np.abs(marked.astype(int) - same.astype(int)).max() > 100      # an outline is there
        assert _jpeg(crop.data).shape[:2] != marked.shape[:2]
        # a frame that is not this zone: the picture comes, a zone picture does not
        z = client.post(f"/api/v1/station/{sid}/zone/2", headers=KEY, **_photo(shoot(board, A))).get_json()
        assert z["status"] == "not_matched" and "zone_image" not in z and "fit" not in z
        assert client.get(z["image"][z["image"].index("/api/"):], headers=KEY).status_code == 200

    def test_a_serial_photo_that_is_refused_still_shows_what_was_shot(self, client, recipe, board, codes):
        sid = _open(client, "robot-pic-no").get_json()["session"]
        codes[0]["data"] = "99-OTHER"
        r = client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH)))
        assert r.status_code == 422 and r.get_json()["error"] == "wrong_board"
        assert client.get(r.get_json()["image"][r.get_json()["image"].index("/api/"):], headers=KEY).status_code == 200
        codes.clear()
        r = client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH)))
        assert r.status_code == 422 and r.get_json()["error"] == "code_not_found" and r.get_json()["message"]
        assert client.get(r.get_json()["image"][r.get_json()["image"].index("/api/"):], headers=KEY).status_code == 200

    def test_try_checks_a_frame_and_writes_nothing(self, client, recipe, board, codes):
        import app as app_module
        from tests.conftest import FAKE_R2
        sid = _open(client, "robot-try").get_json()["session"]
        s = app_module.sessions[sid]
        in_r2, n_sessions = set(FAKE_R2), len(app_module.sessions)
        # no board in work
        r = client.post(f"/api/v1/station/{sid}/zone/1/try", headers=KEY,
                        **_photo(shoot(board, BOTH, quality=84, brightness=6)))
        assert r.status_code == 200, r.get_json()
        t = r.get_json()
        assert t["zone"] == 1 and t["label"] == "A" and t["status"] == "ok" and t["score"] < t["limit"]
        assert "checked" not in t and "remaining" not in t
        fit = t["fit"]
        assert fit["aligned"] is True and fit["coverage"] > 0.9
        assert fit["center"][0] < 0.5 and fit["offset"][0] == pytest.approx(fit["center"][0] - 0.5, abs=1e-3)
        assert abs(fit["rotation_deg"]) < 5 and len(fit["quad"]) == 4
        assert 0.2 < fit["size"][0] < 0.6 and 0.5 < fit["size"][1] <= 1.05
        for k in ("image", "zone_image"):
            assert client.get(t[k][t[k].index("/api/"):], headers=KEY).data[:2] == b"\xff\xd8"
        # the other zone of the same frame sits on the other side
        t2 = client.post(f"/api/v1/station/{sid}/zone/2/try", headers=KEY,
                         **_photo(shoot(board, BOTH, quality=84, brightness=6))).get_json()
        assert t2["status"] == "ok" and t2["fit"]["center"][0] > 0.5
        # zone A alone in the frame, tried as zone B: not matched, and where B is is still said
        t3 = client.post(f"/api/v1/station/{sid}/zone/2/try", headers=KEY, **_photo(shoot(board, A))).get_json()
        assert t3["status"] == "not_matched" and t3["verdict"] and "zone_image" not in t3
        assert t3["fit"]["aligned"] is True and t3["fit"]["coverage"] < 0.5 and t3["fit"]["center"][0] > 0.9
        # a frame without the board at all
        import cv2
        import numpy as np
        noise = cv2.imencode(".jpg", np.full((600, 800, 3), 128, np.uint8))[1].tobytes()
        t4 = client.post(f"/api/v1/station/{sid}/zone/1/try", headers=KEY, **_photo(noise)).get_json()
        assert t4["status"] == "not_matched" and t4["fit"]["aligned"] is False and t4["fit"]["quad"] is None
        # nothing was written anywhere
        assert s["checked"] == {} and not s.get("_board") and not s.get("serial")
        assert set(FAKE_R2) == in_r2 and len(app_module.sessions) == n_sessions
        assert client.get(f"/api/v1/station/{sid}", headers=KEY).get_json()["state"] == "idle"

        # with a board in work: its zones stay as they were checked
        codes[0]["data"] = "77-ROBOT-TRY"
        client.post(f"/api/v1/station/{sid}/board", headers=KEY, **_photo(shoot(board, BOTH)))
        z = client.post(f"/api/v1/station/{sid}/zone/1", headers=KEY,
                        **_photo(shoot(board, BOTH, defect=True, quality=87))).get_json()
        assert z["status"] in ("warn", "defect")
        before = dict(s["checked"][0])
        t = client.post(f"/api/v1/station/{sid}/zone/1/try", headers=KEY,
                        **_photo(shoot(board, BOTH, quality=84, brightness=6))).get_json()
        assert t["status"] == "ok"
        assert s["checked"][0] == before and list(s["checked"]) == [0]
        f = client.post(f"/api/v1/station/{sid}/finish", headers=KEY).get_json()
        assert f["zones_checked"] == 1 and f["problem_zones"][0]["label"] == "A"
        # after the board is saved a try does not reach the saved record either
        rec = app_module._results_col.find_one({"result_id": f["result_id"]}, {"_id": 0})
        t = client.post(f"/api/v1/station/{sid}/zone/1/try", headers=KEY,
                        **_photo(shoot(board, BOTH, quality=84, brightness=6))).get_json()
        assert t["status"] == "ok"
        assert app_module._results_col.find_one({"result_id": f["result_id"]}, {"_id": 0}) == rec
        assert s["checked"] == {}

    def test_try_rules(self, client, recipe, board):
        sid = _open(client, "robot-try-rules").get_json()["session"]
        pic = shoot(board, BOTH)
        assert client.post(f"/api/v1/station/{sid}/zone/3/try", headers=KEY, **_photo(pic)).get_json()["error"] == "zone_not_found"
        assert client.post(f"/api/v1/station/{sid}/zone/1/try", headers=KEY).get_json()["error"] == "bad_photo"
        assert client.post(f"/api/v1/station/{sid}/zone/1/try", headers=READ, **_photo(pic)).status_code == 403
        assert client.post(f"/api/v1/station/{sid}/zone/1/try", headers=KEY2, **_photo(pic)).get_json()["error"] == "session_not_found"
        assert client.post(f"/api/v1/station/{sid}/zone/1/try", **_photo(pic)).status_code == 401

    def test_zone_reference(self, client, recipe, board):
        sid = _open(client, "robot-ref").get_json()["session"]
        r = client.get(f"/api/v1/station/{sid}/zone/2/reference.jpg", headers=KEY)
        assert r.status_code == 200 and r.mimetype == "image/jpeg"
        crop = _jpeg(r.data)
        h, w = board.shape[:2]
        assert crop.shape[1] / crop.shape[0] == pytest.approx((B["w"] * w) / (B["h"] * h), rel=0.03)
        assert max(crop.shape[:2]) <= 1280
        assert client.get(f"/api/v1/station/{sid}/zone/2/reference.jpg", headers=READ).status_code == 200
        assert client.get(f"/api/v1/station/{sid}/zone/3/reference.jpg", headers=KEY).get_json()["error"] == "zone_not_found"
        assert client.get(f"/api/v1/station/{sid}/zone/2/reference.jpg", headers=KEY2).status_code == 404

    def test_pictures_are_kept_for_a_while_only(self, client, recipe, monkeypatch):
        import app as app_module
        sid = _open(client, "robot-keep").get_json()["session"]
        s = app_module.sessions[sid]
        r = client.get(f"/api/v1/station/{sid}/image/1.jpg", headers=KEY)
        assert r.status_code == 404 and r.get_json()["error"] == "image_gone"
        with app_module.app.test_request_context():
            urls = [app_module._station_keep_image(s, sid, b"\xff\xd8pic%d" % i) for i in range(23)]
        assert len(s["_st_images"]) == 20 and urls[0].endswith("/image/1.jpg")
        assert client.get(f"/api/v1/station/{sid}/image/3.jpg", headers=KEY).get_json()["error"] == "image_gone"
        assert client.get(f"/api/v1/station/{sid}/image/4.jpg", headers=KEY).data == b"\xff\xd8pic3"
        assert client.get(f"/api/v1/station/{sid}/image/23.jpg", headers=KEY).data == b"\xff\xd8pic22"
        # ten minutes later
        now = app_module.time.time()
        monkeypatch.setattr(app_module.time, "time", lambda: now + 601)
        assert client.get(f"/api/v1/station/{sid}/image/23.jpg", headers=KEY).get_json()["error"] == "image_gone"

    def test_a_picture_for_the_station_is_small(self):
        import app as app_module
        import numpy as np
        big = np.random.default_rng(1).integers(0, 255, (2000, 3000, 3), dtype=np.uint8)   # the worst case
        data = app_module._station_jpeg(big)
        assert max(_jpeg(data).shape[:2]) == 1280 and len(data) <= 300_000
        small = np.full((300, 400, 3), 90, np.uint8)
        assert _jpeg(app_module._station_jpeg(small)).shape[:2] == (300, 400)

    def test_fit_says_how_the_zone_sits_in_the_frame(self):
        import app as app_module
        data = {"mode": "calibrated", "all_scores": [0.4, 1.0], "view_dev": 3.21}
        # the zone upright in the middle of a 1000x500 frame
        fit = app_module._station_fit(data, [[.3, .2], [.7, .2], [.7, .8], [.3, .8]], 2, (500, 1000))
        assert fit["center"] == [0.5, 0.5] and fit["offset"] == [0.0, 0.0] and fit["size"] == [0.4, 0.6]
        assert fit["rotation_deg"] == 0.0 and fit["coverage"] == 1.0 and fit["view_deviation_deg"] == 3.2
        # turned a quarter clockwise (its top edge runs down the frame), to the right and above the centre
        fit = app_module._station_fit(data, [[.9, .1], [.9, .5], [.7, .5], [.7, .1]], 1, (500, 1000))
        assert fit["rotation_deg"] == 90.0 and fit["coverage"] == 0.4
        assert fit["offset"][0] > 0 and fit["offset"][1] < 0
        # nothing known
        assert app_module._station_fit({"mode": "calibrated"}, None, 1, (500, 1000))["aligned"] is False
        assert app_module._station_fit({}, None, 1, (500, 1000)) is None


class TestStationWithPhoneCamera:
    """board / zone with camera=<token> and no picture: the server takes the
    frame from the station's phone itself."""

    @staticmethod
    def _phone(flask_app, token, jpeg, n):
        """A phone that answers n shot requests with jpeg."""
        import threading

        def run():
            with flask_app.test_client() as c:
                done = 0
                while done < n:
                    shot = c.get(f"/api/mobile/{token}/cam?wait=5").get_json().get("shot")
                    if shot:
                        c.post(f"/api/mobile/{token}/cam/{shot}",
                               data={"photo": (io.BytesIO(jpeg), "f.jpg")},
                               content_type="multipart/form-data")
                        done += 1

        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    def test_a_board_with_no_picture_sent(self, flask_app, client, recipe, board, codes):
        import time
        import app as app_module
        codes[0]["data"] = "77-ROBOT-CAM"
        sid = _open(client, "robot-cam").get_json()["session"]
        cam = client.post("/api/v1/station/camera", json={"station": "robot-cam"}, headers=KEY).get_json()["token"]
        # the phone is not on its page
        r = client.post(f"/api/v1/station/{sid}/board", data={"camera": cam}, headers=KEY)
        assert r.status_code == 409 and r.get_json()["error"] == "camera_offline"
        r = client.post(f"/api/v1/station/{sid}/board", headers=KEY)
        assert r.status_code == 422 and r.get_json()["error"] == "bad_photo"
        # a camera paired with another station is not this session's camera
        other = client.post("/api/v1/station/camera", json={"station": "robot-else"}, headers=KEY).get_json()["token"]
        r = client.post(f"/api/v1/station/{sid}/board", data={"camera": other}, headers=KEY)
        assert r.status_code == 404 and r.get_json()["error"] == "camera_not_found"

        phone = self._phone(flask_app, cam, shoot(board, BOTH, quality=84, brightness=6), 4)
        for _ in range(100):
            if client.get(f"/api/v1/station/camera/{cam}", headers=KEY).get_json()["online"]:
                break
            time.sleep(0.02)
        # a try with the phone, before any board: the frame is taken and nothing starts
        t = client.post(f"/api/v1/station/{sid}/zone/2/try", data={"camera": cam}, headers=KEY)
        assert t.status_code == 200 and t.get_json()["status"] == "ok" and t.get_json()["fit"]["aligned"]
        assert not app_module.sessions[sid].get("_board")
        b = client.post(f"/api/v1/station/{sid}/board", data={"camera": cam}, headers=KEY)
        assert b.status_code == 200 and b.get_json()["serial"] == "77-ROBOT-CAM", b.get_json()
        z1 = client.post(f"/api/v1/station/{sid}/zone/1", json={"camera": cam}, headers=KEY).get_json()
        z2 = client.post(f"/api/v1/station/{sid}/zone/2?camera={cam}", headers=KEY).get_json()
        assert z1["status"] == "ok" and z2["status"] == "ok" and z2["remaining"] == []
        phone.join(10)
        f = client.post(f"/api/v1/station/{sid}/finish", headers=KEY).get_json()
        assert f["zones_checked"] == 2 and f["serial"] == "77-ROBOT-CAM"
        assert app_module._station_cams[cam]["frame"] is None and app_module._station_cams[cam]["shots"] == 4

    def test_the_client_with_a_phone(self, flask_app, client, recipe, board, codes):
        import importlib.util, pathlib, threading
        from werkzeug.serving import make_server
        import app as app_module
        path = pathlib.Path(app_module.__file__).parent / "integrations/station/zi_station.py"
        spec = importlib.util.spec_from_file_location("zi_station", path)
        zs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(zs)
        srv = make_server("127.0.0.1", 0, flask_app, threaded=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            codes[0]["data"] = "77-ROBOT-PH"
            st = zs.Station("http://127.0.0.1:%d" % srv.server_port, KEY["X-Auth-Key"], NAME, "robot-ph")
            c = st.camera()
            assert c["online"] is False and "/mobile/station?token=" in c["url"]
            assert "\u2588" in zs.qr_text(c["qr"])
            with pytest.raises(zs.StationError) as e:
                st.shot()
            assert e.value.code == "camera_offline"
            jpeg = shoot(board, BOTH, quality=84, brightness=6)
            phone = self._phone(flask_app, st.cam, jpeg, 4)
            lines = []
            zs.pair_phone(st, say=lines.append)
            assert lines[-1] == "phone connected, station robot-ph"
            assert st.shot() == jpeg                                  # the frame itself, for the robot's program
            r = zs.run_board(st, lambda what: None, say=lines.append)  # no pictures: the server takes them
            phone.join(10)
            assert r["serial"] == "77-ROBOT-PH" and r["zones_checked"] == 2
            assert st.camera_status()["shots"] == 4
        finally:
            srv.shutdown()
