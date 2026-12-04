"""Mobile workflow tests: QR generation, token-based photo upload."""

import io

import pytest

pytestmark = pytest.mark.mobile


class TestMobileQR:
    def test_generate_qr(self, authed_client, session_with_zones):
        sid, _ = session_with_zones
        resp = authed_client.post(f"/api/session/{sid}/mobile_qr")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "qr_b64" in data
        assert "url" in data
        assert "token" in data
        assert "/mobile?token=" in data["url"]

    def test_qr_session_not_found(self, authed_client):
        resp = authed_client.post("/api/session/nonexistent/mobile_qr")
        assert resp.status_code == 404


class TestMobileInfo:
    @pytest.fixture()
    def token_and_sid(self, authed_client, session_with_zones):
        sid, _ = session_with_zones
        resp = authed_client.post(f"/api/session/{sid}/mobile_qr")
        token = resp.get_json()["token"]
        return token, sid

    def test_mobile_info(self, client, token_and_sid, session_with_zones):
        token, sid = token_and_sid
        _, zones = session_with_zones
        resp = client.get(f"/api/mobile/{token}/info")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["session_id"] == sid
        assert data["zones_total"] == len(zones)
        assert data["inspection_state"] == "scanning"

    def test_invalid_token(self, client):
        resp = client.get("/api/mobile/bad_token_xyz/info")
        assert resp.status_code == 404


class TestMobileZonePhoto:
    @pytest.fixture()
    def token(self, authed_client, session_with_zones):
        sid, _ = session_with_zones
        resp = authed_client.post(f"/api/session/{sid}/mobile_qr")
        return resp.get_json()["token"]

    def test_photo_is_checked_on_upload(self, client, authed_client, token, test_image_bytes,
                                        session_with_zones):
        sid, _ = session_with_zones
        resp = client.post(
            f"/api/mobile/{token}/zone_photo",
            data={"photo": (io.BytesIO(test_image_bytes), "photo.jpg")},
            content_type="multipart/form-data",
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "ok" and "matched" in data      # verdict comes back to the phone
        # the desktop picks up the finished result, no processing on its side
        assert authed_client.get(f"/api/session/{sid}/mobile_photos").get_json()["count"] == 1
        result = authed_client.post(f"/api/session/{sid}/mobile_photos/next").get_json()
        assert "matched" in result and "all_scores" in result
        assert authed_client.post(f"/api/session/{sid}/mobile_photos/next").status_code == 404

    def test_upload_no_photo(self, client, token):
        resp = client.post(f"/api/mobile/{token}/zone_photo")
        assert resp.status_code == 400


class TestMobileSerial:
    def test_serial_read_on_the_phone(self, client, authed_client, session_with_zones):
        sid, _ = session_with_zones
        token = authed_client.post(f"/api/session/{sid}/mobile_qr").get_json()["token"]
        r = client.post(f"/api/mobile/{token}/serial", data={"code": "7334001122", "code_type": "Code128"})
        assert r.get_json() == {"serial": "7334001122", "type": "Code128"}
        assert authed_client.get(f"/api/session/{sid}/mobile_photos").get_json()["serial"] == "7334001122"


    def test_a_board_of_another_product_is_not_started(self, client, authed_client, session_with_zones,
                                                       test_image_bytes, monkeypatch):
        """The recipe's serial mask: a code that does not start with it is refused
        on the phone (read there or on the server) and on the computer."""
        import app as app_module
        sid, _ = session_with_zones
        s = app_module.sessions[sid]
        s["barcode_mask"] = "7408"
        token = authed_client.post(f"/api/session/{sid}/mobile_qr").get_json()["token"]
        r = client.post(f"/api/mobile/{token}/serial", data={"code": "7164001352", "code_type": "DataMatrix"})
        assert r.status_code == 422 and r.get_json()["wrong_board"] is True
        assert "7164001352" in r.get_json()["error"] and "7408" in r.get_json()["error"]
        assert "serial" not in s

        found = [{"type": "QRCode", "data": "LOT-5"}, {"type": "DataMatrix", "data": "7164001352"}]
        monkeypatch.setattr(app_module, "detect_codes", lambda img, **k: list(found))
        photo = lambda: {"data": {"photo": (io.BytesIO(test_image_bytes), "s.jpg")},
                         "content_type": "multipart/form-data"}
        for url, c in ((f"/api/mobile/{token}/serial", client), (f"/api/session/{sid}/serial", authed_client)):
            r = c.post(url, **photo())
            assert r.status_code == 422 and r.get_json()["wrong_board"] is True, url
            assert len(r.get_json()["all_codes"]) == 2 and "serial" not in s
        # the code that fits the mask is the serial, whatever else is in the frame
        found.append({"type": "DataMatrix", "data": "7408000027"})
        for url, c in ((f"/api/mobile/{token}/serial", client), (f"/api/session/{sid}/serial", authed_client)):
            s.pop("serial", None)
            assert c.post(url, **photo()).get_json()["serial"] == "7408000027"
        assert client.post(f"/api/mobile/{token}/serial", data={"code": "7408000028"}).get_json()["serial"] == "7408000028"
        # no mask in the recipe: any code, as before
        s["barcode_mask"] = ""
        assert client.post(f"/api/mobile/{token}/serial", data={"code": "ANY-1"}).get_json()["serial"] == "ANY-1"


class TestMobilePhotosPolling:
    def test_desktop_polls_photos(self, authed_client, session_with_zones):
        sid, _ = session_with_zones
        resp = authed_client.get(f"/api/session/{sid}/mobile_photos")
        assert resp.status_code == 200
        data = resp.get_json()
        assert "count" in data
        assert "serial" in data


class TestMobileRetryFailed:
    @pytest.fixture()
    def token_and_sid(self, authed_client, session_with_zones):
        sid, _ = session_with_zones
        resp = authed_client.post(f"/api/session/{sid}/mobile_qr")
        return resp.get_json()["token"], sid

    def test_mobile_retry(self, client, token_and_sid):
        token, sid = token_and_sid
        import app as app_module
        app_module.sessions[sid]["checked"][0] = {
            "score": 0.8,
            "defect_info": {"status": "defect"},
        }
        resp = client.post(f"/api/mobile/{token}/retry_failed")
        assert resp.status_code == 200
        assert resp.get_json()["cleared"] == 1


class TestMobileSkipBoard:
    @pytest.fixture()
    def token_and_sid(self, authed_client, session_with_zones):
        sid, _ = session_with_zones
        resp = authed_client.post(f"/api/session/{sid}/mobile_qr")
        return resp.get_json()["token"], sid

    def test_skip_clears_session(self, client, token_and_sid):
        token, sid = token_and_sid
        import app as app_module
        # Set some checked data
        app_module.sessions[sid]["checked"][0] = {
            "score": 0.9, "defect_info": {"status": "ok"},
        }
        resp = client.post(f"/api/mobile/{token}/skip")
        assert resp.status_code == 200
        assert app_module.sessions[sid]["checked"] == {}
        assert app_module.sessions[sid].get("_board_seq", 0) >= 1


class TestBoardSavedOnce:
    """When every zone is OK the phone saves the board and moves on; the
    desktop page then asks to save and, 3 s later, to start a new board.
    Neither may add an empty record or wipe the next board's serial."""

    @staticmethod
    def _records(sid):
        import app as app_module
        from tests.conftest import FAKE_R2
        if app_module.MONGO_AVAILABLE:
            return list(app_module._results_col.find({"session_id": sid}, {"_id": 0}))
        import json
        return [json.loads(v) for k, v in FAKE_R2.items()
                if k.endswith("/meta.json") and json.loads(v).get("session_id") == sid]

    def test_phone_then_desktop(self, authed_client, session_with_zones):
        import app as app_module
        sid, zones = session_with_zones
        token = authed_client.post(f"/api/session/{sid}/mobile_qr").get_json()["token"]
        s = app_module.sessions[sid]
        s["serial"], s["serial_type"] = "SN-ONCE-1", "DataMatrix"
        s["checked"] = {i: {"score": 0.9, "defect_info": {"status": "ok", "defect_pct": 0, "verdict": "OK"}}
                        for i in range(len(zones))}

        assert authed_client.post(f"/api/mobile/{token}/skip").get_json()["saved"] is True
        saved = self._records(sid)
        assert len(saved) == 1 and saved[0]["serial"] == "SN-ONCE-1"
        assert saved[0]["zones_checked"] == len(zones)

        # the desktop page's own save: nothing new, and it learns the record's id
        again = authed_client.post(f"/api/session/{sid}/save_result").get_json()
        assert again["already_saved"] is True and again["result_id"] == saved[0]["result_id"]
        assert len(self._records(sid)) == 1

        # the operator scans the next board; the desktop's delayed "new board" arrives
        s["serial"], s["serial_type"] = "SN-ONCE-2", "DataMatrix"
        s["checked"] = {0: {"score": 0.9, "defect_info": {"status": "ok", "defect_pct": 0, "verdict": "OK"}}}
        r = authed_client.post(f"/api/session/{sid}/reset").get_json()
        assert r.get("already_advanced") is True
        assert s["serial"] == "SN-ONCE-2" and 0 in s["checked"]
        # a later reset is a real one
        authed_client.post(f"/api/session/{sid}/reset")
        assert "serial" not in s and s["checked"] == {}

    def test_nothing_checked_saves_nothing(self, authed_client, session_with_zones):
        sid, _ = session_with_zones
        r = authed_client.post(f"/api/session/{sid}/save_result").get_json()
        assert r["already_saved"] is True and r["result_id"] is None
        assert self._records(sid) == []

    def test_phone_saved_board_keeps_the_group_of_the_session(self, flask_app, test_image_bytes):
        """The phone has no login. A board it saves must still belong to the
        group of whoever opened the session — else the line cannot see it."""
        import io
        import app as app_module
        with flask_app.test_client() as lead:
            lead.set_cookie("pcb_auth_key", "test-lead-key-1111")           # group line1
            sid = lead.post("/api/session", data={"image": (io.BytesIO(test_image_bytes), "b.jpg")},
                            content_type="multipart/form-data").get_json()["session_id"]
            lead.post(f"/api/session/{sid}/zones",
                      json={"zones": [{"x": 0, "y": 0, "w": .5, "h": .5, "label": "IC1"}]})
            token = lead.post(f"/api/session/{sid}/mobile_qr").get_json()["token"]
        s = app_module.sessions[sid]
        s["serial"] = "SN-GROUP-1"
        s["checked"] = {0: {"score": 0.9, "defect_info": {"status": "ok", "defect_pct": 0, "verdict": "OK"}}}
        with flask_app.test_client() as phone:                              # no cookie
            assert phone.post(f"/api/mobile/{token}/skip").get_json()["saved"] is True
        saved = self._records(sid)
        assert len(saved) == 1 and saved[0]["group"] == "line1"
        assert saved[0]["operator"] == "Test Lead"

    def test_zone_level_defect_with_ok_subzones_is_saved_as_defect(self, authed_client, session_with_zones):
        """What the operator sees (zone = worst of itself and its subzones) is what is saved."""
        import app as app_module
        sid, zones = session_with_zones
        s = app_module.sessions[sid]
        s["serial"] = "SN-OWN-1"
        s["checked"] = {
            0: {"score": 0.9, "own_status": "defect",
                "defect_info": {"status": "defect", "defect_pct": 4, "verdict": "Defect"},
                "subzone_results": [{"label": "S1", "status": "ok", "defect_pct": 0, "ssim": 1.0}]},
            1: {"score": 0.9, "defect_info": {"status": "ok", "defect_pct": 0, "verdict": "OK"}}}
        r = authed_client.post(f"/api/session/{sid}/save_result", json={}).get_json()
        assert r["overall"] == "defect"
        rec = self._records(sid)[0]
        assert rec["overall_status"] == "defect" and rec["zones"][0]["own_status"] == "defect"
        # accepting the subzone is not enough; accepting the zone is
        upd = authed_client.post(f"/api/session/{sid}/update_result",
                                 json={"result_id": r["result_id"], "user_sub_decisions": {"0": {"0": "ok"}}})
        if upd.status_code == 200:
            assert upd.get_json()["overall"] == "defect"
            ok = authed_client.post(f"/api/session/{sid}/update_result",
                                    json={"result_id": r["result_id"], "user_decisions": {"0": "ok"}})
            assert ok.get_json()["overall"] == "ok"


class TestRetakeAfterSave:
    """A zone photographed again after its board was saved replaces that zone
    in the saved result (board 7408000096, 2026-12-01: retaken with an OK
    result, the protocol stayed WARN)."""

    OK = {"score": 0.9, "own_status": "ok", "defect_info": {"status": "ok", "defect_pct": 0, "verdict": "OK"}}
    WARN = {"score": 0.9, "own_status": "warn", "defect_info": {"status": "warn", "defect_pct": 2, "verdict": "Warning"}}

    def _saved_with_warn(self, client, sid, serial="SN-RETAKE-1"):
        import app as app_module
        if not app_module.MONGO_AVAILABLE:
            pytest.skip("needs MongoDB")
        s = app_module.sessions[sid]
        s["serial"] = serial
        s["checked"] = {0: dict(self.WARN), 1: dict(self.OK)}
        r = client.post(f"/api/session/{sid}/save_result", json={}).get_json()
        assert r["overall"] == "warn" and s["checked"] == {}
        return app_module, s, r["result_id"]

    def test_two_saves_at_once_write_one_record(self, authed_client, session_with_zones, monkeypatch):
        """Board 7408000027 (2026-12-02) was written twice, 11 ms apart: two
        save requests arrived together and both saw the checked zones."""
        import threading, time
        import app as app_module
        if not app_module.MONGO_AVAILABLE:
            pytest.skip("needs MongoDB")
        sid, zones = session_with_zones
        s = app_module.sessions[sid]
        s["serial"] = "SN-TWICE-1"
        s["checked"] = {0: dict(self.OK), 1: dict(self.OK)}
        token = authed_client.post(f"/api/session/{sid}/mobile_qr").get_json()["token"]
        real = app_module._r2_upload_all
        monkeypatch.setattr(app_module, "_r2_upload_all",
                            lambda u: (time.sleep(0.3), real(u))[1])
        out = []

        def page():
            with app_module.app.test_client() as c:
                c.set_cookie("pcb_auth_key", "test-admin-key-0000")
                out.append(c.post(f"/api/session/{sid}/save_result", json={}).get_json())

        def phone():
            with app_module.app.test_client() as c:
                out.append(c.post(f"/api/mobile/{token}/skip").get_json())

        ts = [threading.Thread(target=f) for f in (page, page, phone)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert len(out) == 3
        assert app_module._results_col.count_documents({"serial": "SN-TWICE-1"}) == 1

    @staticmethod
    def _rec(app_module, rid):
        return app_module._results_col.find_one({"result_id": rid}, {"_id": 0})

    def test_retake_replaces_the_zone_and_the_overall(self, authed_client, session_with_zones):
        import base64
        sid, zones = session_with_zones
        app_module, s, rid = self._saved_with_warn(authed_client, sid)
        token = authed_client.post(f"/api/session/{sid}/mobile_qr").get_json()["token"]
        s["checked"] = {0: dict(self.OK, photo_b64=base64.b64encode(b"new-photo").decode(),
                                 checked_at="2026-12-01T12:00:00.000000")}
        out = app_module._resave_retaken_zone(s, 0)
        assert out == {"result_id": rid, "overall": "ok", "zone": 0}
        rec = self._rec(app_module, rid)
        assert rec["overall_status"] == "ok" and rec["zones"][0]["status"] == "ok"
        assert rec["zones"][0]["image"] == "zone_0.jpg" and rec["zones"][1]["status"] == "ok"
        assert rec["zones_checked"] == len(zones) or rec["zones_checked"] == 2
        log = rec["decision_log"][-1]
        assert (log["retaken_zone"], log["previous_zone_status"], log["zone_status"]) == (zones[0]["label"], "warn", "ok")
        assert (log["previous_overall"], log["overall"]) == ("warn", "ok")
        # the retake lives in the saved result: moving on must not save the board a second time
        assert s["checked"] == {}
        assert authed_client.post(f"/api/mobile/{token}/skip").get_json()["saved"] is False
        assert app_module._results_col.count_documents({"session_id": sid}) == 1
        assert "_saved_board" not in s

    def test_retake_that_is_still_bad_keeps_the_board_bad(self, authed_client, session_with_zones):
        sid, _ = session_with_zones
        app_module, s, rid = self._saved_with_warn(authed_client, sid)
        s["checked"] = {0: {"score": 0.9, "own_status": "defect",
                            "defect_info": {"status": "defect", "defect_pct": 5, "verdict": "Defect"}}}
        assert app_module._resave_retaken_zone(s, 0)["overall"] == "defect"
        assert self._rec(app_module, rid)["overall_status"] == "defect"

    def test_an_ok_zone_is_not_replaced(self, authed_client, session_with_zones):
        sid, _ = session_with_zones
        app_module, s, rid = self._saved_with_warn(authed_client, sid)
        s["checked"] = {1: dict(self.WARN)}
        assert app_module._resave_retaken_zone(s, 1) is None
        rec = self._rec(app_module, rid)
        assert rec["zones"][1]["status"] == "ok" and "decision_log" not in rec
        assert s["checked"] == {}       # not left behind to be saved as a second record

    def test_the_next_board_never_touches_the_saved_one(self, authed_client, session_with_zones):
        sid, _ = session_with_zones
        app_module, s, rid = self._saved_with_warn(authed_client, sid)
        # another serial in the session: not that board any more
        s["serial"] = "SN-RETAKE-2"
        s["checked"] = {0: dict(self.OK)}
        assert app_module._resave_retaken_zone(s, 0) is None and "_saved_board" not in s
        assert self._rec(app_module, rid)["overall_status"] == "warn" and 0 in s["checked"]
        # "new board" on the desktop ends it too
        app_module, s, rid2 = self._saved_with_warn(authed_client, sid, "SN-RETAKE-3")
        authed_client.post(f"/api/session/{sid}/reset")
        assert "_saved_board" not in s
        s["serial"] = "SN-RETAKE-3"
        s["checked"] = {0: dict(self.OK)}
        assert app_module._resave_retaken_zone(s, 0) is None
        assert self._rec(app_module, rid2)["overall_status"] == "warn"

    def test_a_late_retake_is_a_new_board(self, authed_client, session_with_zones, monkeypatch):
        sid, _ = session_with_zones
        app_module, s, rid = self._saved_with_warn(authed_client, sid)
        s["_saved_at"] -= app_module.RETAKE_WINDOW + 1
        s["checked"] = {0: dict(self.OK)}
        assert app_module._resave_retaken_zone(s, 0) is None
        assert self._rec(app_module, rid)["overall_status"] == "warn"

    def test_the_phone_sees_the_saved_board_until_it_is_done(self, authed_client, session_with_zones):
        """After saving, the phone must not be shown ten unchecked zones: it sees the
        saved board, Retry Failed hands it the zones to retake, and a retake that
        turns the board OK finishes it."""
        sid, zones = session_with_zones
        import app as app_module
        if not app_module.MONGO_AVAILABLE:
            pytest.skip("needs MongoDB")
        s = app_module.sessions[sid]
        s["serial"] = "SN-RETAKE-9"
        s["checked"] = {i: dict(self.WARN if i == 0 else self.OK) for i in range(len(zones))}
        rid = authed_client.post(f"/api/session/{sid}/save_result", json={}).get_json()["result_id"]
        token = authed_client.post(f"/api/session/{sid}/mobile_qr").get_json()["token"]
        info = lambda: authed_client.get(f"/api/mobile/{token}/info").get_json()

        d = info()
        assert d["saved_result"] == rid and d["zones_checked"] == len(zones)
        assert d["zones"][0] == dict(d["zones"][0], checked=True, status="warn")
        assert all(z["status"] == "ok" for z in d["zones"][1:]) and d["inspection_state"] == "waiting_decision"

        assert authed_client.post(f"/api/mobile/{token}/retry_failed").get_json()["cleared"] == 1
        d = info()
        assert d["zones"][0]["checked"] is False and d["inspection_state"] == "scanning"
        assert d["zones_checked"] == len(zones) - 1

        s["checked"] = {0: dict(self.OK)}
        assert app_module._resave_retaken_zone(s, 0)["overall"] == "ok"
        d = info()
        assert d["zones"][0] == dict(d["zones"][0], checked=True, status="ok")
        assert d["inspection_state"] == "complete" and d["zones_checked"] == len(zones)

        # the phone moves on: nothing is saved twice, and it is a new board now
        assert authed_client.post(f"/api/mobile/{token}/skip").get_json()["saved"] is False
        d = info()
        assert d["saved_result"] is None and d["zones_checked"] == 0 and d["inspection_state"] == "scanning"
        assert app_module._results_col.count_documents({"session_id": sid}) == 1

    def test_a_retake_that_stays_bad_asks_again(self, authed_client, session_with_zones):
        sid, zones = session_with_zones
        import app as app_module
        if not app_module.MONGO_AVAILABLE:
            pytest.skip("needs MongoDB")
        s = app_module.sessions[sid]
        s["serial"] = "SN-RETAKE-10"
        s["checked"] = {i: dict(self.WARN if i == 0 else self.OK) for i in range(len(zones))}
        authed_client.post(f"/api/session/{sid}/save_result", json={})
        token = authed_client.post(f"/api/session/{sid}/mobile_qr").get_json()["token"]
        authed_client.post(f"/api/session/{sid}/retry_failed")            # pressed on the desktop
        assert authed_client.get(f"/api/mobile/{token}/info").get_json()["zones"][0]["checked"] is False
        s["checked"] = {0: dict(self.WARN)}
        assert app_module._resave_retaken_zone(s, 0)["overall"] == "warn"
        d = authed_client.get(f"/api/mobile/{token}/info").get_json()
        assert d["zones"][0]["status"] == "warn" and d["inspection_state"] == "waiting_decision"
