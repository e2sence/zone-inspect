"""Verdict by serial number: /api/v1/verdict and the /r/<rid> result page."""

import pytest

READ_KEY = {"X-Auth-Key": "apk_test-read-key"}       # group line1


def _zone(label="Z1", status="ok", **extra):
    return dict({"label": label, "status": status}, **extra)


def _record(zones, overall="ok", checked=None, **extra):
    rec = {"zones": zones, "overall_status": overall,
           "zones_total": len(zones),
           "zones_checked": len(zones) if checked is None else checked}
    rec.update(extra)
    return rec


@pytest.mark.unit
class TestVerdictFromRecord:
    @pytest.fixture(autouse=True)
    def _fn(self, flask_app):
        import app as app_module
        self.verdict = app_module._verdict_from_record

    def test_all_ok_passes(self):
        v = self.verdict(_record([_zone(), _zone("Z2")]))
        assert (v["verdict"], v["reason"], v["problem_zones"]) == ("pass", "ok", [])

    def test_defect_fails(self):
        v = self.verdict(_record([_zone(), _zone("Z2", "defect")], "defect"))
        assert (v["verdict"], v["reason"]) == ("fail", "defect")
        assert v["problem_zones"] == [{"label": "Z2", "status": "defect"}]

    def test_warn_fails(self):
        v = self.verdict(_record([_zone("Z1", "warn")], "warn"))
        assert (v["verdict"], v["reason"]) == ("fail", "warn")

    def test_operator_accepts_a_calculated_defect(self):
        v = self.verdict(_record([_zone("Z1", "defect", user_decision="ok")]))
        assert v["verdict"] == "pass"

    def test_operator_rejects_a_calculated_ok(self):
        v = self.verdict(_record([_zone("Z1", "ok", user_decision="defect")],
                                 "defect"))
        assert (v["verdict"], v["reason"]) == ("fail", "defect")

    def test_subzone_defect_fails(self):
        z = _zone("Z1", "ok", subzones=[{"status": "ok"}, {"status": "defect"}])
        assert self.verdict(_record([z], "defect"))["reason"] == "defect"

    def test_subzone_decision_overrides(self):
        z = _zone("Z1", "defect",
                  subzones=[{"status": "defect", "user_decision": "ok"}])
        assert self.verdict(_record([z]))["verdict"] == "pass"

    def test_zone_level_deviation_outside_ok_subzones_is_not_a_pass(self):
        """The zone as a whole is over its limit, every subzone is fine. It used to be
        saved as OK (the subzones alone decided) and the board passed the line gate."""
        cal = {"score": 2.8, "t_ok": 2.4, "t_def": 3.0}                  # warn for the zone itself
        z = _zone("Z1", "warn", anomaly=cal, subzones=[{"status": "ok"}])
        v = self.verdict(_record([z], "warn"))
        assert (v["verdict"], v["reason"]) == ("fail", "warn")
        assert v["problem_zones"] == [{"label": "Z1", "status": "warn"}]
        # even when the stored overall status says ok (records saved before the fix)
        assert self.verdict(_record([z], "ok"))["verdict"] == "fail"
        hard = _zone("Z1", "defect", anomaly=dict(cal, score=3.4), subzones=[{"status": "ok"}])
        assert self.verdict(_record([hard], "ok"))["reason"] == "defect"
        # stored explicitly (new results), also without the score
        z2 = _zone("Z1", "defect", own_status="defect", subzones=[{"status": "ok"}])
        assert self.verdict(_record([z2], "ok"))["reason"] == "defect"

    def test_subzone_decision_does_not_clear_the_zone_itself(self):
        cal = {"score": 3.4, "t_ok": 2.4, "t_def": 3.0}
        z = _zone("Z1", "defect", anomaly=cal,
                  subzones=[{"status": "defect", "user_decision": "ok"}])
        assert self.verdict(_record([z], "ok"))["verdict"] == "fail"
        # a decision on the zone does
        z["user_decision"] = "ok"
        assert self.verdict(_record([z]))["verdict"] == "pass"

    def test_zone_raised_only_by_a_subzone_is_cleared_by_that_subzone(self):
        cal = {"score": 1.2, "t_ok": 2.4, "t_def": 3.0}                  # the zone itself is fine
        z = _zone("Z1", "defect", anomaly=cal,
                  subzones=[{"status": "defect", "user_decision": "ok"}, {"status": "ok"}])
        assert self.verdict(_record([z]))["verdict"] == "pass"

    def test_unchecked_zone_is_incomplete(self):
        v = self.verdict(_record([_zone(), _zone("Z2", "unchecked")], checked=1))
        assert (v["verdict"], v["reason"]) == ("fail", "incomplete")

    def test_fewer_checked_than_total_is_incomplete(self):
        rec = _record([_zone()], zones_total=3, zones_checked=1)
        assert self.verdict(rec)["reason"] == "incomplete"

    def test_no_zones_is_incomplete(self):
        assert self.verdict(_record([]))["verdict"] == "fail"

    def test_defect_outranks_incomplete(self):
        v = self.verdict(_record([_zone("Z1", "defect"),
                                  _zone("Z2", "unchecked")], "defect", checked=1))
        assert v["reason"] == "defect"

    def test_stored_overall_defect_is_never_a_pass(self):
        assert self.verdict(_record([_zone()], "defect"))["verdict"] == "fail"

    def test_unknown_status_is_never_a_pass(self):
        assert self.verdict(_record([_zone("Z1", "weird")]))["verdict"] == "fail"
        assert self.verdict(_record([_zone()], overall=None))["verdict"] == "fail"


@pytest.mark.api_v1
@pytest.mark.mongo
class TestVerdictApi:
    @pytest.fixture(autouse=True)
    def _data(self, mongo_available):
        if not mongo_available:
            pytest.skip("MongoDB not available")
        import app as app_module
        self.col = app_module._results_col
        self.col.delete_many({"serial": {"$regex": "^VT-"}})
        yield
        self.col.delete_many({"serial": {"$regex": "^VT-"}})

    def _add(self, rid, serial, ts, zones=None, overall="ok", group="line1",
             template="Board-X", **extra):
        zones = [_zone()] if zones is None else zones
        doc = _record(zones, overall, result_id=rid, serial=serial,
                      timestamp=ts, group=group, template_name=template,
                      recipe_version=3, operator="op1")
        doc.update(extra)
        self.col.insert_one(doc)

    def _get(self, client, query, headers=READ_KEY):
        resp = client.get("/api/v1/verdict?" + query, headers=headers)
        return resp.status_code, resp.get_json()

    def test_needs_a_key(self, client):
        assert self._get(client, "serial=VT-1", headers={})[0] == 401

    def test_serial_is_required(self, client):
        assert self._get(client, "serial=")[0] == 400

    def test_not_inspected(self, client):
        code, data = self._get(client, "serial=VT-NONE")
        assert code == 200
        assert (data["verdict"], data["inspections"]) == ("not_inspected", 0)

    def test_pass_with_link(self, client):
        self._add("vt_pass_1", "VT-100", "2026-11-26T10:00:00.000000")
        code, data = self._get(client, "serial=VT-100")
        assert code == 200
        assert (data["verdict"], data["reason"]) == ("pass", "ok")
        assert data["url"].endswith("/r/vt_pass_1")
        assert (data["template"], data["operator"]) == ("Board-X", "op1")

    def test_trial_recipe_is_marked(self, client):
        self._add("vt_trial", "VT-150", "2026-11-26T10:00:00.000000",
                  recipe_trial=True)
        data = self._get(client, "serial=VT-150")[1]
        # all zones OK, but a trial recipe's OK is not a pass for the line system
        assert (data["verdict"], data["reason"], data["recipe_trial"]) == ("fail", "trial", True)
        assert data["problem_zones"] == [] and data["url"].endswith("/r/vt_trial")
        self._add("vt_trial_bad", "VT-152", "2026-11-26T10:00:00.000000",
                  [_zone("Z1", "defect")], "defect", recipe_trial=True)
        assert self._get(client, "serial=VT-152")[1]["reason"] == "defect"     # a real reason wins
        self._add("vt_full", "VT-151", "2026-11-26T10:00:00.000000")
        full = self._get(client, "serial=VT-151")[1]
        assert (full["verdict"], full["recipe_trial"]) == ("pass", False)

    def test_latest_inspection_counts(self, client):
        self._add("vt_old", "VT-200", "2026-11-25T10:00:00.000000",
                  [_zone("Z1", "defect")], "defect")
        self._add("vt_new", "VT-200", "2026-11-26T10:00:00.000000")
        data = self._get(client, "serial=VT-200")[1]
        assert (data["verdict"], data["result_id"], data["inspections"]) == (
            "pass", "vt_new", 2)

    def test_latest_defect_fails_after_an_earlier_pass(self, client):
        self._add("vt_a", "VT-210", "2026-11-25T10:00:00.000000")
        self._add("vt_b", "VT-210", "2026-11-26T10:00:00.000000",
                  [_zone("IC U5", "defect")], "defect")
        data = self._get(client, "serial=VT-210")[1]
        assert (data["verdict"], data["reason"]) == ("fail", "defect")
        assert data["problem_zones"] == [{"label": "IC U5", "status": "defect"}]

    def test_history_lists_every_inspection_of_the_serial(self, client):
        """Whatever the recipe or age filter: the history is the board's whole record
        for this key; `counted` marks the inspection the verdict is about."""
        self._add("vt_h1", "VT-250", "2026-11-24T10:00:00.000000", [_zone("Z1", "defect")], "defect")
        self._add("vt_h2", "VT-250", "2026-11-25T10:00:00.000000", template="Board-Y")
        self._add("vt_h3", "VT-250", "2026-11-26T10:00:00.000000", recipe_trial=True)
        self._add("vt_h4", "VT-250", "2026-11-27T10:00:00.000000", group="line2")     # not this key's
        data = self._get(client, "serial=VT-250&template=Board-Y")[1]
        assert (data["result_id"], data["verdict"], data["inspections"]) == ("vt_h2", "pass", 1)
        hist = data["history"]
        assert [h["result_id"] for h in hist] == ["vt_h3", "vt_h2", "vt_h1"] and data["history_total"] == 3
        assert [h["counted"] for h in hist] == [False, True, False]
        assert [(h["verdict"], h["reason"]) for h in hist] == [("fail", "trial"), ("pass", "ok"), ("fail", "defect")]
        assert hist[2]["problem_zones"] == ["Z1"] and hist[0]["recipe_trial"] is True
        assert all(h["url"].endswith("/r/" + h["result_id"]) for h in hist)
        assert (hist[1]["template"], hist[1]["zones_checked"], hist[1]["operator"]) == ("Board-Y", 1, "op1")
        # an admin key sees the other group's inspection too
        admin = self._get(client, "serial=VT-250", {"X-Auth-Key": "test-admin-key-0000"})[1]
        assert admin["history_total"] == 4 and admin["history"][0]["result_id"] == "vt_h4"
        assert "history" not in self._get(client, "serial=VT-NOPE")[1]

    def test_details_of_the_counted_inspection(self, client):
        zones = [
            _zone("Z1", "ok", anomaly={"score": 1.2, "t_ok": 2.0, "t_def": 2.5},
                  checked_at="2026-11-26T10:00:05.000000"),
            _zone("Z2", "warn", user_decision="ok", anomaly={"score": 2.2, "t_ok": 2.0, "t_def": 2.5},
                  checked_at="2026-11-26T10:00:30.000000"),
            _zone("Z3", "defect", checked_at="2026-11-26T10:01:05.000000",
                  anomaly={"score": 1.0, "t_ok": 2.0, "t_def": 2.5,
                           "presence": {"score": 4.5, "status": "defect", "type": "missing"}},
                  subzones=[{"label": "S1", "status": "ok"}, {"label": "S2", "status": "warn"}]),
            _zone("Z4", "ok", anomaly={"score": 0.8, "t_ok": 2.0, "t_def": 2.5,
                                       "presence": {"score": -3.0, "status": "present"}}),   # older wording
        ]
        self._add("vt_d1", "VT-260", "2026-11-26T10:01:10.000000", zones, "defect", decision_log=[
            {"at": "2026-11-26T02:02:00+00:00", "by": "lead", "retaken_zone": "Z1"},
            {"at": "2026-11-26T02:03:00+00:00", "by": "lead", "retaken_zone": "Z1"},
            {"at": "2026-11-26T02:04:00+00:00", "by": "op2"}])
        data = self._get(client, "serial=VT-260")[1]
        assert (data["verdict"], data["reason"]) == ("fail", "defect") and data["age_hours"] > 0
        d = data["details"]
        z1, z2, z3, z4 = d["zones"]
        assert (z1["index"], z1["status"], z1["score"], z1["limit"], z1["load_pct"], z1["retakes"]) == (1, "ok", 1.2, 2.0, 60, 2)
        assert (z2["status"], z2["calculated"], z2["decision"], z2["load_pct"]) == ("ok", "warn", "ok", 110)
        assert z3["known_defect"] == {"hit": True, "score": 4.5, "type": "missing"}
        assert z3["subzones"] == [{"label": "S2", "status": "warn"}]
        assert z4["known_defect"] == {"hit": False, "score": -3.0} and "decision" not in z4
        assert d["closest_to_limit"] == {"label": "Z2", "load_pct": 110}
        assert d["decided_by_person"] == ["Z2"] and d["retaken"] == {"Z1": 2}
        assert d["shooting_seconds"] == 60 and d["changes_after_saving"] == 3
        assert d["last_change"] == {"at": "2026-11-26T02:04:00+00:00", "by": "op2"}

    def test_details_of_an_old_bare_record(self, client):
        self._add("vt_d2", "VT-270", "2026-11-26T10:00:00.000000")
        d = self._get(client, "serial=VT-270")[1]["details"]
        assert d["zones"] == [{"index": 1, "label": "Z1", "status": "ok", "calculated": "ok"}]
        assert d["decided_by_person"] == [] and "closest_to_limit" not in d and "shooting_seconds" not in d

    def test_match_is_exact_not_substring(self, client):
        self._add("vt_long", "VT-3000", "2026-11-26T10:00:00.000000")
        assert self._get(client, "serial=VT-300")[1]["verdict"] == "not_inspected"
        assert self._get(client, "serial=T-3000")[1]["verdict"] == "not_inspected"
        assert self._get(client, "serial=VT-30.0")[1]["verdict"] == "not_inspected"

    def test_match_ignores_case_and_spaces(self, client):
        self._add("vt_case", "VT-AbC", "2026-11-26T10:00:00.000000")
        assert self._get(client, "serial=%20vt-abc%20")[1]["verdict"] == "pass"

    def test_other_group_is_invisible_to_a_group_key(self, client):
        self._add("vt_g2", "VT-400", "2026-11-26T10:00:00.000000", group="line2")
        assert self._get(client, "serial=VT-400")[1]["verdict"] == "not_inspected"
        admin = {"X-Auth-Key": "test-admin-key-0000"}
        assert self._get(client, "serial=VT-400", headers=admin)[1][
            "verdict"] == "pass"

    def test_template_filter(self, client):
        self._add("vt_t", "VT-500", "2026-11-26T10:00:00.000000",
                  template="Board-Y")
        assert self._get(client, "serial=VT-500&template=Board-X")[1][
            "verdict"] == "not_inspected"
        assert self._get(client, "serial=VT-500&template=board-y")[1][
            "verdict"] == "pass"

    def test_max_age(self, client):
        self._add("vt_stale", "VT-600", "2020-01-01T10:00:00.000000")
        assert self._get(client, "serial=VT-600&max_age_hours=24")[1][
            "verdict"] == "not_inspected"
        assert self._get(client, "serial=VT-600")[1]["verdict"] == "pass"
        assert self._get(client, "serial=VT-600&max_age_hours=0")[0] == 400

    def test_unrecognized_serial_never_matches(self, client):
        self._add("vt_unrec", "unrecognized", "2026-11-26T10:00:00.000000")
        try:
            assert self._get(client, "serial=unrecognized")[1][
                "verdict"] == "not_inspected"
        finally:
            self.col.delete_many({"result_id": "vt_unrec"})

    def test_result_page(self, authed_client):
        self._add("vt_page", "VT-700", "2026-11-26T10:00:00.000000",
                  [_zone("IC U5", "defect")], "defect")
        resp = authed_client.get("/r/vt_page")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert "VT-700" in html and "IC U5" in html and "Fail" in html
        assert authed_client.get("/r/nope").status_code == 404

    def test_result_page_shows_what_the_line_system_gets(self, authed_client):
        """The footer shows the station script's own output for the serial: the latest
        inspection decides, whichever result's page is open."""
        import html as html_mod
        import re
        self._add("vt_g1", "VT-710", "2026-11-25T10:00:00.000000", [_zone("IC U5", "defect")], "defect")
        self._add("vt_g2", "VT-710", "2026-11-26T10:00:00.000000",
                  [_zone("IC U5", "ok", anomaly={"score": 1.0, "t_ok": 2.0, "t_def": 2.5})])
        for rid in ("vt_g1", "vt_g2"):
            page = authed_client.get("/r/" + rid).get_data(as_text=True)
            assert "Line system output for this serial" in page
            text = html_mod.unescape(re.search(r"<textarea[^>]*>(.*?)</textarea>", page, re.S).group(1))
            lines = text.splitlines()
            assert lines[0] == "ZONE-INSPECT CHECK SN=VT-710" and lines[1] == "VERDICT=PASS"
            assert lines[-1] == "EXIT WITH ERRORLEVEL==0"
            assert "z01 IC U5: OK 1.00/2.00 (50%)" in lines
            assert any(l.startswith("1. 2026-11-26T10:00:00 PASS") and l.endswith("/r/vt_g2  <= this verdict") for l in lines)
            assert any(l.startswith("2. 2026-11-25T10:00:00 FAIL (defect: IC U5)") and l.endswith("/r/vt_g1") for l in lines)
            assert "--- station ---" not in lines             # only a station knows those
        # a result without a serial: the line system could not ask for it
        self._add("vt_g3", "", "2026-11-26T11:00:00.000000")
        self.col.update_one({"result_id": "vt_g3"}, {"$set": {"serial": ""}})
        page = authed_client.get("/r/vt_g3").get_data(as_text=True)
        assert "VERDICT=NOT_INSPECTED" in page and "EXIT WITH ERRORLEVEL==2" in page
        self.col.delete_one({"result_id": "vt_g3"})

    def test_station_script_render_matches_what_it_prints(self):
        import importlib.util
        from pathlib import Path
        path = Path(__file__).resolve().parent.parent / "integrations" / "windows" / "zi_check.py"
        spec = importlib.util.spec_from_file_location("zi_check_t", path)
        zi = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(zi)
        text, code = zi.render("SN9", {"verdict": "fail", "reason": "defect", "template": "B", "recipe_version": 2,
                                       "problem_zones": [{"label": "Z1", "status": "defect"}],
                                       "url": "https://x/r/1"}, {"station": False})
        assert code == 1 and text.splitlines()[0] == "ZONE-INSPECT CHECK SN=SN9"
        assert "zone Z1 = DEFECT" in text and text.splitlines()[-1] == "EXIT WITH ERRORLEVEL==1"
        assert zi.render("SN9", {"verdict": "not_inspected"})[1] == 2

    def test_result_page_login_returns_to_the_result(self, client):
        resp = client.get("/r/vt_page")
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/login?next=/r/vt_page")

    def test_result_page_respects_group(self, client):
        self._add("vt_page_g2", "VT-800", "2026-11-26T10:00:00.000000",
                  group="line2")
        client.set_cookie("pcb_auth_key", "test-operator-key-2222")
        assert client.get("/r/vt_page_g2").status_code == 404


@pytest.mark.auth
@pytest.mark.mongo
class TestResultImagesRespectGroup:
    """Result images are addressed by result id alone; a key of another
    group must not get them."""

    ROUTES = ("/api/results/{}/image/zone_0.jpg",
              "/api/v1/results/{}/images/zone_0.jpg")

    @pytest.fixture(autouse=True)
    def _data(self, mongo_available):
        if not mongo_available:
            pytest.skip("MongoDB not available")
        import app as app_module
        from tests.conftest import FAKE_R2
        col = app_module._results_col
        rids = {"vt_img_l1": "line1", "vt_img_l2": "line2", "vt_img_none": ""}
        for rid, group in rids.items():
            col.insert_one({"result_id": rid, "group": group, "serial": "VT-IMG",
                            "timestamp": "2026-11-26T10:00:00.000000"})
            FAKE_R2[f"results/{rid}/zone_0.jpg"] = b"\xff\xd8jpeg"
        yield
        col.delete_many({"result_id": {"$in": list(rids)}})
        for rid in rids:
            FAKE_R2.pop(f"results/{rid}/zone_0.jpg", None)

    def _codes(self, client, rid, key):
        return [client.get(route.format(rid), headers={"X-Auth-Key": key}).status_code
                for route in self.ROUTES]

    def test_operator_gets_own_group_only(self, client):
        key = "test-operator-key-2222"                      # line1
        assert self._codes(client, "vt_img_l1", key) == [200, 200]
        assert self._codes(client, "vt_img_l2", key) == [404, 404]
        assert self._codes(client, "vt_img_none", key) == [404, 404]

    def test_group_api_key_gets_own_group_only(self, client):
        key = "apk_test-read-key"                           # line1, /api/v1 only
        assert self._codes(client, "vt_img_l1", key) == [403, 200]
        assert self._codes(client, "vt_img_l2", key) == [403, 404]

    def test_admin_gets_everything(self, client):
        key = "test-admin-key-0000"
        for rid in ("vt_img_l1", "vt_img_l2", "vt_img_none"):
            assert self._codes(client, rid, key) == [200, 200]

    def test_missing_result_is_404(self, client):
        assert self._codes(client, "vt_img_absent", "test-admin-key-0000") == [404, 404]
