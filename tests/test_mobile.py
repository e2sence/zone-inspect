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
