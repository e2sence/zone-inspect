"""Recipe Studio: versions, samples, publish gates, recipe-owned strictness."""

import io
import json

import cv2
import numpy as np
import pytest

import recipes as R
from tests.synth import make_board, shoot

ZONE = {"x": 0.10, "y": 0.15, "w": 0.35, "h": 0.40, "label": "Z1",
        "subzones": [{"x": 0.0, "y": 0.0, "w": 0.5, "h": 0.5,
                      "label": "S1", "critical": True}]}


# ─── Model (no database) ─────────────────────────────────────────────────────

class _FakeCol:
    def __init__(self):
        self.docs = []

    def find_one(self, q, proj=None):
        return next((d for d in self.docs
                     if all(d.get(k) == v for k, v in q.items())), None)

    def insert_many(self, docs):
        self.docs.extend(docs)


@pytest.mark.unit
class TestModel:
    def test_migrate_legacy_template(self):
        col = _FakeCol()
        doc = {"id": "t1", "name": "Old", "version": 3, "zones": [ZONE],
               "ref_image": "ref.jpg",
               "versions": [{"version": 1, "zones": []},
                            {"version": 2, "zones": [ZONE]}]}
        assert R.migrate_template(doc, col) == 3
        status = {d["version"]: d["status"] for d in col.docs}
        assert status == {1: "archived", 2: "archived", 3: "active"}
        assert R.migrate_template(doc, col) == 0          # idempotent

    def test_zone_visibility_and_locate_box(self):
        H = np.eye(3)  # photo == reference
        zones = [ZONE, {"x": 0.7, "y": 0.7, "w": 0.2, "h": 0.2}]
        # zone 1 spans 120..540 x 135..495 px; zone 2 starts at 840 px
        vis = R.zone_visibility(H, (700, 600), (1200, 900), zones)
        assert vis == [True, False]
        assert R.locate_box({"x": .12, "y": .17, "w": .02, "h": .02}, zones) == (0, 0)
        assert R.locate_box({"x": .40, "y": .50, "w": .01, "h": .01}, zones) == (0, None)
        assert R.locate_box({"x": .01, "y": .01, "w": .01, "h": .01}, zones) == (None, None)

    def test_publish_check_lists_what_is_missing(self):
        v = {"ref_image": "v1/ref.jpg", "ref_quality": {"level": "ok"},
             "zones": [ZONE]}
        summary = R.sample_summary(v, [])
        check = R.publish_check(v, summary)
        assert not check["ok"]
        text = " ".join(check["blockers"])
        assert "good samples" in text and "defect samples" in text
        assert "critical" in text and "phone" not in text
        assert any("phone" in w for w in check["warnings"])       # one phone is a warning, not a blocker

    @staticmethod
    def _sample(kind, device, visible, defects=(), scale=1.0):
        H = np.diag([scale, scale, 1.0]).tolist()   # ref px per photo px = scale
        return {"kind": kind, "device": device, "aligned": True, "excluded": False,
                "visible_zones": visible, "align": {"H": H}, "board": "1",
                "defects": [{"zone": z, "subzone": sz} for z, sz in defects]}

    def _version(self, zones=None):
        return {"ref_image": "v1/ref.jpg", "ref_quality": {"level": "ok"},
                "ref_size": [1200, 900], "zones": zones or [dict(ZONE, subzones=[])]}

    def test_defect_counts_only_when_zone_fully_in_frame(self):
        v = self._version()
        samples = [self._sample("defect", "A", [0], [(0, None)]),
                   self._sample("defect", "A", [], [(0, None)])]      # zone cut off
        assert R.sample_summary(v, samples)["zones"][0]["defect"] == 1

    def test_one_phone_among_good_samples_only_warns(self):
        v = self._version()
        samples = ([self._sample("good", "iPhone 14", [0]) for _ in range(15)] +
                   [self._sample("defect", "iPhone 12", [0], [(0, None)]) for _ in range(2)])
        check = R.publish_check(v, R.sample_summary(v, samples))
        assert check["ok"] and not check["blockers"] and not check["trial_ok"]      # a full version, not a trial
        assert any("Good samples from 1 phone" in w for w in check["warnings"])
        samples[0]["device"] = "Xiaomi 14"
        again = R.publish_check(v, R.sample_summary(v, samples))
        assert again["ok"] and not any("phone" in w for w in again["warnings"])

    def test_missing_samples_allow_a_trial_but_hard_blockers_do_not(self):
        v = self._version()
        samples = [self._sample("good", "A", [0]) for _ in range(5)]
        fresh = {"present": True, "fresh": True}
        check = R.publish_check(v, R.sample_summary(v, samples), fresh)
        assert not check["ok"] and check["trial_ok"] and not check["hard"]
        assert check["blockers"] == check["shortfalls"]
        assert any("5/15 good samples" in b for b in check["shortfalls"])
        # no calibration, or no reference: not even a trial
        stale = R.publish_check(v, R.sample_summary(v, samples), {"present": False})
        assert not stale["trial_ok"] and any("Not calibrated" in b for b in stale["hard"])
        noref = dict(v, ref_image=None)
        assert not R.publish_check(noref, R.sample_summary(noref, samples), fresh)["trial_ok"]
        # a complete recipe is not a trial
        full = ([self._sample("good", d, [0]) for d in ("A", "B") * 8] +
                [self._sample("defect", "A", [0], [(0, None)]) for _ in range(2)])
        done = R.publish_check(v, R.sample_summary(v, full), fresh)
        assert done["ok"] and not done["trial_ok"]

    def test_small_subzone_warning(self):
        zone = dict(ZONE, subzones=[{"x": 0, "y": 0, "w": 0.2, "h": 0.1, "label": "S1"}])
        v = self._version([zone])
        # S1 short side in ref: 0.1*0.40*900 = 36 px; photos at 1:1 scale → 36 px
        samples = [self._sample("good", d, [0]) for d in ("A", "B") * 8]
        summary = R.sample_summary(v, samples)
        assert summary["zones"][0]["smallest"] == {"name": "S1", "px_in_photos": 36}
        assert any("S1 is about 36 px" in w for w in R.publish_check(v, summary)["warnings"])

    def test_photo_quality_flags_blur_and_darkness(self):
        board = make_board()
        assert R.photo_quality(board)["level"] == "ok"
        blurred = cv2.GaussianBlur(board, (0, 0), 12)
        assert R.photo_quality(blurred)["level"] == "bad"
        dark = (board * 0.12).astype(np.uint8)
        assert "Too dark" in R.photo_quality(dark)["issues"]


# ─── API (test MongoDB) ──────────────────────────────────────────────────────

pytestmark_api = [pytest.mark.mongo, pytest.mark.templates]


@pytest.fixture()
def mongo(mongo_available):
    if not mongo_available:
        pytest.skip("MongoDB not available")


@pytest.fixture()
def nn(flask_app):
    import app as app_module
    if not app_module.NN_AVAILABLE:
        pytest.skip("neural engine not available")


@pytest.fixture(scope="module")
def board():
    return make_board()


def _new_recipe(client, name="Board A"):
    r = client.post("/api/recipes", json={"name": name, "barcode_mask": "77"})
    assert r.status_code == 200, r.get_json()
    return r.get_json()["recipe_id"]


def _upload_reference(client, tid, board):
    jpg = cv2.imencode(".jpg", board, [cv2.IMWRITE_JPEG_QUALITY, 95])[1].tobytes()
    r = client.post(f"/api/recipes/{tid}/draft/reference",
                    data={"image": (io.BytesIO(jpg), "ref.jpg")},
                    content_type="multipart/form-data")
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def _add(client, tid, photo, kind, device, board_no):
    r = client.post(f"/api/recipes/{tid}/samples",
                    data={"photo": (io.BytesIO(photo), "s.jpg"), "kind": kind,
                          "device": device, "board": board_no},
                    content_type="multipart/form-data")
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def _calibrate(client, tid, timeout=180):
    import time
    r = client.post(f"/api/recipes/{tid}/calibrate")
    assert r.status_code == 202, r.get_json()
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = client.get(f"/api/recipes/{tid}/calibrate").get_json()
        if st["job"]["state"] != "running":
            assert st["job"]["state"] == "done", st["job"]
            return st
        time.sleep(0.5)
    raise AssertionError("calibration did not finish")


def _ready_recipe(client, board, zone_sens=None, calibrate=True):
    """Recipe with reference, one zone, 15 good + 2 labelled defect samples
    (calibrated unless calibrate=False)."""
    tid = _new_recipe(client)
    _upload_reference(client, tid, board)
    upd = {"zones": [ZONE]}
    if zone_sens is not None:
        upd["zone_sensitivity"] = zone_sens
    assert client.put(f"/api/recipes/{tid}/draft", json=upd).status_code == 200
    for i in range(15):
        photo = shoot(board, ZONE, quality=80 + i, brightness=(i % 3) * 6)
        _add(client, tid, photo, "good", ("iPhone 13", "Xiaomi 14")[i % 2], str(i % 3 + 1))
    for i in range(2):
        out = _add(client, tid, shoot(board, ZONE, defect=True, quality=90 - i),
                   "defect", "Xiaomi 14", "9")
        sid = out["samples"][0]["id"]
        box = {"x": ZONE["x"] + 0.02, "y": ZONE["y"] + 0.02, "w": 0.05, "h": 0.05}
        r = client.patch(f"/api/samples/{sid}",
                         json={"defects": [{"box": box, "type": "wrong_part"}]})
        assert r.status_code == 200
    if calibrate:
        _calibrate(client, tid)
    return tid


@pytest.mark.mongo
class TestRecipeLifecycle:
    def test_new_recipe_is_hidden_until_published(self, mongo, authed_client):
        tid = _new_recipe(authed_client, "Hidden")
        ids = [t["id"] for t in authed_client.get("/api/templates").get_json()["templates"]]
        assert tid not in ids
        d = authed_client.get(f"/api/recipes/{tid}/draft").get_json()
        assert d["version"] == 1 and d["status"] == "draft"

    def test_publish_blocked_until_samples(self, mongo, nn, authed_client, board):
        tid = _new_recipe(authed_client)
        q = _upload_reference(authed_client, tid, board)
        assert q["quality"]["level"] == "ok"
        authed_client.put(f"/api/recipes/{tid}/draft", json={"zones": [ZONE]})
        r = authed_client.post(f"/api/recipes/{tid}/publish")
        assert r.status_code == 409
        assert any("good samples" in b for b in r.get_json()["check"]["blockers"])

    def test_lead_cannot_force_admin_can(self, mongo, flask_app, authed_client, board):
        tid = _new_recipe(authed_client)
        _upload_reference(authed_client, tid, board)
        authed_client.put(f"/api/recipes/{tid}/draft", json={"zones": [ZONE]})
        with flask_app.test_client() as lead:
            lead.set_cookie("pcb_auth_key", "test-lead-key-1111")
            # admin-created recipe has no group → not visible to line1 lead
            assert lead.post(f"/api/recipes/{tid}/publish",
                             json={"force": True}).status_code in (404, 409)
        r = authed_client.post(f"/api/recipes/{tid}/publish", json={"force": True})
        assert r.status_code == 200

    def test_a_subzone_that_raises_the_status_is_named_in_the_verdict(self, mongo, nn, authed_client,
                                                                      board, monkeypatch):
        """The zone was OK, subzone S1 gave a warning: the text used to read
        'OK ✅ … (subzone: S1)' under a warning status."""
        import calibration
        tid = _ready_recipe(authed_client, board)
        assert authed_client.post(f"/api/recipes/{tid}/publish").status_code == 200
        real = calibration.ZoneModel.inspect

        def inspect(self, *a, **k):
            res = real(self, *a, **k)
            if res:
                res["status"] = "ok"
                res.pop("presence", None)
                for sz in res["subzones"]:
                    sz["status"] = "warn"
            return res

        monkeypatch.setattr(calibration.ZoneModel, "inspect", inspect)
        sid = authed_client.get(f"/api/templates/{tid}").get_json()["session_id"]
        r = authed_client.post(f"/api/session/{sid}/check",
                               data={"photo": (io.BytesIO(shoot(board, ZONE)), "p.jpg")},
                               content_type="multipart/form-data").get_json()
        assert r["defect"]["status"] == "warn"
        assert r["defect"]["verdict"] == "Warning ⚠️ — subzone S1: unusual area, check it"

    def test_full_flow_publish_inspect_version(self, mongo, nn, authed_client, board):
        tid = _ready_recipe(authed_client, board)
        d = authed_client.get(f"/api/recipes/{tid}/draft").get_json()
        assert d["check"]["ok"], d["check"]
        assert d["summary"]["zones"][0]["good"] == 15
        assert d["summary"]["zones"][0]["defect"] == 2
        assert d["summary"]["zones"][0]["critical_subzones"][0]["defects"] == 2
        assert authed_client.get(f"/api/recipes/{tid}/live").status_code == 404      # nothing on the line yet
        # The known-defect check is offered, not used, until the lead switches it on;
        # the choice survives a recalibration.
        z = d["calibration"]["zones"][0]
        assert z["presence"]["active"] and z["presence"]["enabled"] is False
        r = authed_client.put(f"/api/recipes/{tid}/draft/calibration", json={"known_defects": {"0": True}})
        assert r.status_code == 200 and r.get_json()["calibration"]["zones"][0]["presence"]["enabled"] is True
        assert r.get_json()["calibration"]["zones"][0]["t_ok"] == z["t_ok"]           # limits untouched
        _calibrate(authed_client, tid)
        d = authed_client.get(f"/api/recipes/{tid}/draft").get_json()
        assert d["calibration"]["zones"][0]["presence"]["enabled"] is True and d["check"]["ok"], d["check"]
        assert authed_client.post(f"/api/recipes/{tid}/publish").status_code == 200

        listed = {t["id"]: t for t in authed_client.get("/api/templates").get_json()["templates"]}
        assert listed[tid]["version"] == 1
        load = authed_client.get(f"/api/templates/{tid}").get_json()
        sid = load["session_id"]
        authed_client.post(f"/api/session/{sid}/check",
                           data={"photo": (io.BytesIO(shoot(board, ZONE)), "p.jpg")},
                           content_type="multipart/form-data")
        rid = authed_client.post(f"/api/session/{sid}/save_result",
                                 json={}).get_json()["result_id"]
        import app as app_module
        assert app_module._results_col.find_one({"result_id": rid})["recipe_version"] == 1

        # The recipe page without a draft shows what the line is using
        live = authed_client.get(f"/api/recipes/{tid}/live").get_json()
        assert live["version"] == 1 and not live["trial"] and live["has_reference"]
        z = live["zones"][0]
        assert z["label"] == ZONE["label"] and z["calibrated"] and z["n_good"] == 15
        assert (z["caught"], z["n_defects"]) == (2, 2) and z["t_ok"] > 0 and z["presence"] is True
        assert [s["critical"] for s in z["subzones"]] == [bool(s.get("critical")) for s in ZONE["subzones"]]
        assert live["line"]["total"] == 1 and live["line"]["last"]
        assert sum(live["line"][k] for k in ("ok", "warn", "defect")) == 1
        ref = authed_client.get(f"/api/recipes/{tid}/live/ref.jpg")
        assert ref.status_code == 200 and ref.mimetype == "image/jpeg"
        assert authed_client.get("/api/recipes/nope/live").status_code == 404

    def test_new_version_rollback_and_reference_per_version(
            self, mongo, nn, authed_client, board):
        tid = _ready_recipe(authed_client, board)
        authed_client.post(f"/api/recipes/{tid}/publish")
        r = authed_client.post(f"/api/recipes/{tid}/draft").get_json()
        assert r["version"] == 2
        # new reference for v2 → v1's file must stay untouched
        _upload_reference(authed_client, tid, cv2.flip(board, 1))
        import app as app_module
        from tests.conftest import FAKE_R2
        assert f"templates/{tid}/v1/ref.jpg" in FAKE_R2
        assert f"templates/{tid}/v2/ref.jpg" in FAKE_R2
        d = authed_client.get(f"/api/recipes/{tid}/draft").get_json()
        assert d["summary"]["stale"] == 17           # aligned to v1's reference
        authed_client.post(f"/api/recipes/{tid}/publish", json={"force": True})
        assert authed_client.get(f"/api/templates/{tid}").get_json()["version"] == 2
        assert authed_client.post(f"/api/recipes/{tid}/rollback/1").status_code == 200
        doc = app_module._templates_col.find_one({"id": tid})
        assert doc["active_version"] == 1 and doc["ref_image"] == "v1/ref.jpg"

    def test_samples_survive_zone_edit(self, mongo, nn, authed_client, board):
        tid = _ready_recipe(authed_client, board)
        moved = [dict(ZONE, x=ZONE["x"] + 0.01)]
        st = authed_client.put(f"/api/recipes/{tid}/draft",
                               json={"zones": moved}).get_json()
        assert st["summary"]["zones"][0]["good"] == 15

    def test_legacy_history_kept_when_migrated_from_the_list(self, mongo, authed_client):
        """Opening the Studio list must not lose embedded version history."""
        import app as app_module
        app_module._templates_col.insert_one({
            "id": "legacy02", "name": "Legacy list", "version": 3, "zones": [ZONE],
            "ref_image": "ref.jpg", "group": "",
            "versions": [{"version": 1, "zones": [ZONE]}, {"version": 2, "zones": [ZONE]}]})
        authed_client.get("/api/recipes")
        assert app_module._versions_col.count_documents({"recipe_id": "legacy02"}) == 3

    def test_legacy_template_is_migrated_on_access(self, mongo, authed_client):
        import app as app_module
        app_module._templates_col.insert_one({
            "id": "legacy01", "name": "Legacy", "version": 2, "zones": [ZONE],
            "ref_image": "ref.jpg", "group": "",
            "versions": [{"version": 1, "zones": [ZONE], "ref_image": "ref.jpg"}]})
        r = authed_client.get("/api/recipes/legacy01").get_json()
        assert [(v["version"], v["status"]) for v in r["versions"]] == \
            [(2, "active"), (1, "archived")]


@pytest.mark.mongo
class TestRealignUnaligned:
    def test_samples_that_failed_to_align_are_retried(self, mongo, nn, authed_client, board):
        import app as app_module
        tid = _new_recipe(authed_client, "Retry")
        _upload_reference(authed_client, tid, board)
        authed_client.put(f"/api/recipes/{tid}/draft", json={"zones": [ZONE]})
        sid = _add(authed_client, tid, shoot(board, ZONE), "good", "iPhone 13", "1")["samples"][0]["id"]
        # as if an earlier, stricter alignment had rejected this photo
        app_module._samples_col.update_one(
            {"id": sid}, {"$set": {"align.H": None, "align.reason": "low inlier ratio"}})
        d = authed_client.get(f"/api/recipes/{tid}/draft").get_json()
        assert d["summary"]["unaligned"] == 1 and d["summary"]["zones"][0]["good"] == 0
        r = authed_client.post(f"/api/recipes/{tid}/samples/realign").get_json()
        assert r["realigned"] == 1
        assert r["summary"]["unaligned"] == 0 and r["summary"]["zones"][0]["good"] == 1
        # nothing left to do: aligned samples are not touched again
        assert authed_client.post(f"/api/recipes/{tid}/samples/realign").get_json()["realigned"] == 0


@pytest.mark.unit
class TestOnlyZones:
    """A sample taken from a line inspection counts only for the zone that was
    judged in it, found again by its box."""

    Z1 = {"x": 0.10, "y": 0.10, "w": 0.30, "h": 0.30, "label": "A", "subzones": []}
    Z2 = {"x": 0.55, "y": 0.10, "w": 0.30, "h": 0.30, "label": "B", "subzones": []}

    def _sample(self, only=None):
        s = {"id": "s", "kind": "good", "width": 1200, "height": 900, "defects": [],
             "align": {"ref_image": "v1/ref.jpg", "H": np.eye(3).tolist()}}
        if only is not None:
            s["only_zones"] = only
        return s

    def _version(self, zones):
        return {"ref_image": "v1/ref.jpg", "ref_size": [1200, 900], "zones": zones}

    def test_ordinary_sample_counts_for_every_zone_in_frame(self):
        d = R.derive_sample(self._sample(), self._version([self.Z1, self.Z2]))
        assert d["visible_zones"] == [0, 1]

    def test_line_sample_counts_for_its_zone_only(self):
        box = {k: self.Z2[k] for k in "xywh"}
        d = R.derive_sample(self._sample([box]), self._version([self.Z1, self.Z2]))
        assert d["visible_zones"] == [1]
        # zones reordered: still the same zone
        d = R.derive_sample(self._sample([box]), self._version([self.Z2, self.Z1]))
        assert d["visible_zones"] == [0]
        # nudged a little: still counts; moved away or deleted: no longer
        nudged = dict(self.Z2, x=0.56)
        assert R.derive_sample(self._sample([box]), self._version([self.Z1, nudged]))["visible_zones"] == [1]
        moved = dict(self.Z2, x=0.65)
        assert R.derive_sample(self._sample([box]), self._version([self.Z1, moved]))["visible_zones"] == []
        assert R.derive_sample(self._sample([box]), self._version([self.Z1]))["visible_zones"] == []

    def test_box_iou(self):
        assert R.box_iou(self.Z1, self.Z1) == pytest.approx(1.0)
        assert R.box_iou(self.Z1, self.Z2) == 0.0


@pytest.mark.mongo
class TestSamplesFromTheLine:
    A = {"x": 0.08, "y": 0.20, "w": 0.30, "h": 0.40, "label": "A", "subzones": []}
    B = {"x": 0.55, "y": 0.20, "w": 0.30, "h": 0.40, "label": "B", "subzones": []}
    BOTH = {"x": 0.08, "y": 0.20, "w": 0.77, "h": 0.40}

    def _recipe_with_inspections(self, c, board):
        """Trial recipe with two zones, then saved inspections: board SN-1 all OK,
        board SN-2 with a marked zone A that the operator accepts, board SN-3 with
        a marked zone A left as it is."""
        import app as app_module
        tid = _new_recipe(c, "Line learning")
        _upload_reference(c, tid, board)
        assert c.put(f"/api/recipes/{tid}/draft", json={"zones": [self.A, self.B]}).status_code == 200
        for i in range(5):
            _add(c, tid, shoot(board, self.BOTH, quality=82 + i, brightness=i * 3), "good", "iPhone 13", "1")
        _calibrate(c, tid)
        assert c.post(f"/api/recipes/{tid}/publish",
                      json={"trial": True, "trial_reason": "test recipe"}).status_code == 200

        def inspect(serial, defect_a, decisions):
            sid = c.get(f"/api/templates/{tid}").get_json()["session_id"]
            app_module.sessions[sid]["serial"] = serial
            token = c.post(f"/api/session/{sid}/mobile_qr").get_json()["token"]
            for zi in (0, 1):
                photo = shoot(board, self.BOTH, defect=defect_a and zi == 0, quality=87 + zi)
                r = c.post(f"/api/mobile/{token}/zone_photo",
                           data={"photo": (io.BytesIO(photo), "p.jpg"), "zone_index": str(zi)},
                           content_type="multipart/form-data")
                assert r.status_code == 200, r.get_json()
            return c.post(f"/api/session/{sid}/save_result",
                          json={"user_decisions": decisions}).get_json()["result_id"]

        rids = [inspect("SN-1", False, {}), inspect("SN-2", True, {"0": "ok"}),
                inspect("SN-3", True, {})]
        assert c.post(f"/api/recipes/{tid}/draft").status_code == 200       # draft v2
        return tid, rids

    def test_ok_zones_become_good_samples_for_their_zone(self, mongo, nn, authed_client, board):
        import app as app_module
        c = authed_client
        tid, (r1, r2_, r3) = self._recipe_with_inspections(c, board)
        before = c.get(f"/api/recipes/{tid}/draft").get_json()["summary"]["zones"]

        cands = c.get(f"/api/recipes/{tid}/line_samples").get_json()
        got = {(x["result_id"], x["zone"]): x for x in cands["candidates"]}
        # Offered: exactly the zones that ended up OK. Zone A of SN-1 was calculated OK,
        # zone A of SN-2 was accepted by the operator, zone A of SN-3 stayed a defect.
        # (Zone B depends on the synthetic model, so it is read from the saved results.)
        expected = set()
        for r in app_module._results_col.find({"result_id": {"$in": [r1, r2_, r3]}}):
            for i, z in enumerate(r["zones"]):
                if (z.get("user_decision") or z["status"]) == "ok":
                    expected.add((r["result_id"], i))
        assert set(got) == expected
        assert {(r1, 0), (r2_, 0)} <= expected and (r3, 0) not in expected
        assert got[(r2_, 0)]["accepted_by_operator"] and got[(r2_, 0)]["calculated"] != "ok"
        assert not got[(r1, 0)]["accepted_by_operator"]
        assert cands["new"] == len(expected) and got[(r1, 0)]["zone_label"] == "A"
        img = c.get(got[(r1, 0)]["image"])
        assert img.status_code == 200 and img.mimetype == "image/jpeg"

        items = [{"result_id": r, "zone": z} for r, z in got]
        d = c.post(f"/api/recipes/{tid}/line_samples", json={"items": items}).get_json()
        assert (d["added"], d["not_aligned"], d["left"]) == (len(expected), 0, 0)
        after = d["summary"]["zones"]
        # both zones are in every photo, yet each photo counts only for its own zone
        assert after[0]["good"] == before[0]["good"] + sum(1 for _, z in expected if z == 0)
        assert after[1]["good"] == before[1]["good"] + sum(1 for _, z in expected if z == 1)
        assert after[0]["good"] == before[0]["good"] + 2
        assert set(d["summary"]["boards"]) >= {"SN-1", "SN-2"}
        assert d["calibration_state"]["fresh"] is False          # new samples: recalibrate

        line = list(app_module._samples_col.find({"recipe_id": tid, "source": "line"}))
        assert len(line) == len(expected)
        assert all(s["kind"] == "good" and s["only_zones"] for s in line)
        accepted = [s for s in line if s["line"]["accepted_by_operator"]]
        assert len(accepted) == 1 and accepted[0]["line"]["serial"] == "SN-2"

        # adding again does nothing; the list shows them as added
        again = c.post(f"/api/recipes/{tid}/line_samples", json={"items": items}).get_json()
        assert again["added"] == 0
        assert c.get(f"/api/recipes/{tid}/line_samples").get_json()["new"] == 0
        # and the recipe calibrates with them — each line photo only in its own zone's
        # model, although both zones are in every frame
        st = _calibrate(c, tid)
        assert st["job"]["state"] == "done"
        cal = app_module._versions_col.find_one({"recipe_id": tid, "status": "draft"})["calibration"]
        summary = c.get(f"/api/recipes/{tid}/draft").get_json()["summary"]["zones"]
        assert [z["n_good"] for z in cal["zones"]] == [z["good"] for z in summary]
        assert cal["zones"][0]["n_good"] == before[0]["good"] + 2

    def test_any_inspected_zone_can_become_a_defect_sample(self, mongo, nn, authed_client, board):
        """The defect list offers every inspected zone photo: the one worth adding is
        often a defect the recipe judged OK. It has its own "Clear the list"."""
        import app as app_module
        c = authed_client
        tid, (r1, r2_, r3) = self._recipe_with_inspections(c, board)
        url = f"/api/recipes/{tid}/line_samples"
        good = {(x["result_id"], x["zone"]) for x in c.get(url).get_json()["candidates"]}
        d = c.get(url + "?kind=defect").get_json()
        got = {(x["result_id"], x["zone"]): x for x in d["candidates"]}
        assert d["kind"] == "defect" and set(got) == {(r, z) for r in (r1, r2_, r3) for z in (0, 1)}
        assert good < set(got) and (r3, 0) not in good
        assert got[(r3, 0)]["effective"] != "ok" and not got[(r3, 0)]["marked_defect"]   # calculated, nobody decided
        assert got[(r2_, 0)]["effective"] == "ok" and got[(r1, 0)]["effective"] == "ok"

        # a missed defect (judged OK) and a caught one, added as defect samples
        before = c.get(f"/api/recipes/{tid}/draft").get_json()["summary"]["zones"]
        r = c.post(url, json={"kind": "defect", "items": [{"result_id": r1, "zone": 0},
                                                          {"result_id": r3, "zone": 0}]}).get_json()
        assert (r["added"], r["not_aligned"], r["left"]) == (2, 0, 0)
        line = list(app_module._samples_col.find({"recipe_id": tid, "source": "line"}))
        assert len(line) == 2 and all(x["kind"] == "defect" and x["only_zones"] and x["defects"] == [] for x in line)
        assert {x["line"]["effective"] for x in line} == {"ok", got[(r3, 0)]["effective"]}
        # not labelled yet: they do not count; with a box in the zone they do, for that zone only
        assert r["summary"]["zones"][0]["defect"] == before[0]["defect"]
        for x in line:
            box = {"x": self.A["x"] + 0.05, "y": self.A["y"] + 0.05, "w": 0.05, "h": 0.05}
            assert c.patch(f"/api/samples/{x['id']}", json={"defects": [{"box": box, "type": "other"}]}).status_code == 200
        after = c.get(f"/api/recipes/{tid}/draft").get_json()["summary"]["zones"]
        assert after[0]["defect"] == before[0]["defect"] + 2 and after[1]["defect"] == before[1]["defect"]
        assert after[0]["good"] == before[0]["good"]

        # a photo is one sample: it is no longer offered in either list
        assert {(x["result_id"], x["zone"]) for x in c.get(url).get_json()["candidates"] if not x["added"]} \
            == good - {(r1, 0)}
        left = [x for x in c.get(url + "?kind=defect").get_json()["candidates"] if not x["added"]]
        assert len(left) == 4

        # clearing the defect list leaves the good list alone
        cleared = c.post(url + "/clear", json={"kind": "defect"}).get_json()
        assert cleared["offered"] == 0 and cleared["cleared"] == 4
        assert c.get(url).get_json()["offered"] == len(good) - 1
        assert c.post(url + "/clear", json={"kind": "defect", "restore": True}).get_json()["offered"] == 4

    def test_new_mark_and_shared_clearing(self, mongo, nn, flask_app, authed_client, board):
        """"New" = inspected with the version that is live now. "Clear the list" hides what
        is offered, for everyone, without deleting anything; later inspections show up again."""
        import app as app_module
        c = authed_client
        tid, (r1, r2_, r3) = self._recipe_with_inspections(c, board)
        url = f"/api/recipes/{tid}/line_samples"
        st = c.get(url).get_json()
        n = st["offered"]
        assert n >= 2 and st["cleared"] == 0 and st["live_version"] == 1
        assert all(x["new"] and not x["cleared"] for x in st["candidates"])   # all inspected with live v1

        cleared = c.post(url + "/clear").get_json()
        assert (cleared["offered"], cleared["cleared"], cleared["new"]) == (0, n, 0)
        assert all(x["cleared"] for x in cleared["candidates"])
        assert app_module._results_col.count_documents({"result_id": {"$in": [r1, r2_, r3]}}) == 3
        # shared: another editor of the recipe sees the cleared list too
        with flask_app.test_client() as other:
            other.set_cookie("pcb_auth_key", "test-admin-key-0000")
            assert other.get(url).get_json()["offered"] == 0

        # an inspection made after the clearing is offered again, alone
        late = dict(app_module._results_col.find_one({"result_id": r1}, {"_id": 0}),
                    result_id="vt_late_1", serial="SN-LATE", timestamp="2099-01-01T00:00:00.000000")
        app_module._results_col.insert_one(late)
        from tests.conftest import FAKE_R2
        for z in late["zones"]:
            FAKE_R2[f"results/vt_late_1/{z['image']}"] = FAKE_R2[f"results/{r1}/{z['image']}"]
        try:
            st = c.get(url).get_json()
            fresh = [x for x in st["candidates"] if not x["cleared"]]
            assert st["offered"] == len(fresh) >= 1 and {x["result_id"] for x in fresh} == {"vt_late_1"}
            assert st["cleared"] == n
            # a cleared photo can still be added on purpose
            pick = next(x for x in st["candidates"] if x["cleared"])
            d = c.post(url, json={"items": [{"result_id": pick["result_id"], "zone": pick["zone"]}]}).get_json()
            assert d["added"] == 1
            # restore: everything not yet added is offered again
            back = c.post(url + "/clear", json={"restore": True}).get_json()
            assert back["cleared"] == 0 and back["offered"] == n - 1 + len(fresh)
        finally:
            app_module._results_col.delete_many({"result_id": "vt_late_1"})

        # a new version goes live: the old photos are no longer "new"
        _calibrate(c, tid)
        assert c.post(f"/api/recipes/{tid}/publish",
                      json={"trial": True, "trial_reason": "test recipe"}).status_code == 200
        assert c.post(f"/api/recipes/{tid}/draft").status_code == 200
        st = c.get(url).get_json()
        assert st["live_version"] == 2 and not any(x["new"] for x in st["candidates"])
        with flask_app.test_client() as op:
            op.set_cookie("pcb_auth_key", "test-operator-key-2222")
            assert op.post(url + "/clear").status_code == 403

    def test_result_page_shows_what_was_compared(self, mongo, nn, authed_client, board):
        """The page behind the link in the line system's log: zones on the board,
        and per zone the reference, the same area of this board and the differences."""
        import os
        import app as app_module
        from tests.conftest import FAKE_R2
        c = authed_client
        tid, (r1, r2_, r3) = self._recipe_with_inspections(c, board)
        rec = app_module._results_col.find_one({"result_id": r3})
        za = rec["zones"][0]
        assert za["image_extracted"] == "zone_0_extracted.jpg"
        assert za["image_defects"] == "zone_0_defects.jpg" and za["verdict"]
        cut = cv2.imdecode(np.frombuffer(FAKE_R2[f"results/{r3}/zone_0_extracted.jpg"], np.uint8), 1)
        # the cut-out keeps the zone's own proportions (zone A: 360 x 360 px of the reference)
        assert abs(cut.shape[1] / cut.shape[0] - (self.A["w"] * 1200) / (self.A["h"] * 900)) < 0.05

        page = c.get(f"/r/{r3}")
        assert page.status_code == 200
        html = page.get_data(as_text=True)
        for text in ("Reference — how it should look", "This board — the same area",
                     "Differences found — outlined in red", f"/r/{r3}/board.jpg",
                     f"/api/results/{r3}/image/zone_0_extracted.jpg", 'href="#zone-2"'):
            assert text in html, text
        assert "saved before zone cut-outs were kept" not in html
        img = c.get(f"/r/{r3}/board.jpg")
        assert img.status_code == 200 and img.mimetype == "image/jpeg"
        for name in ("zone_0_extracted.jpg", "zone_0_defects.jpg", "ref_0.jpg"):
            assert c.get(f"/api/results/{r3}/image/{name}").status_code == 200, name

        # the whole photo can be had with the inspected zone outlined; the stored photo stays clean
        assert len(za["photo_quad"]) == 4 and all(-0.2 < v < 1.2 for pt in za["photo_quad"] for v in pt)
        plain = c.get(f"/api/results/{r3}/image/zone_0.jpg")
        marked = c.get(f"/api/results/{r3}/image/zone_0.jpg?mark=1")
        assert marked.status_code == 200 and marked.data != plain.data
        assert plain.data == FAKE_R2[f"results/{r3}/zone_0.jpg"]
        a_img = cv2.imdecode(np.frombuffer(plain.data, np.uint8), 1)
        b_img = cv2.imdecode(np.frombuffer(marked.data, np.uint8), 1)
        assert a_img.shape == b_img.shape
        changed = (cv2.absdiff(a_img, b_img).max(axis=2) > 60).mean()
        assert 0.002 < changed < 0.25              # an outline and a label, not a repaint
        assert f"/api/results/{r3}/image/zone_0.jpg?mark=1" in html
        # zone A is the left one of the two: its outline sits in the left part of the photo
        xs = [pt[0] for pt in za["photo_quad"]]
        assert max(xs) < 0.6
        cand = c.get(f"/api/recipes/{tid}/line_samples").get_json()["candidates"]
        assert all("mark=1" in x["image"] for x in cand)
        assert c.get(cand[0]["image"]).status_code == 200

        # a result saved before cut-outs were kept still opens, with the whole photo
        app_module._results_col.update_one(
            {"result_id": r1}, {"$unset": {"zones.0.image_extracted": "", "zones.0.image_defects": "",
                                           "zones.0.photo_quad": ""}})
        old = c.get(f"/r/{r1}").get_data(as_text=True)
        assert "saved before zone cut-outs were kept" in old
        # no position kept: ?mark=1 gives the photo as it is
        assert c.get(f"/api/results/{r1}/image/zone_0.jpg?mark=1").data == FAKE_R2[f"results/{r1}/zone_0.jpg"]

        if os.environ.get("ZI_DUMP_PAGE"):
            open(os.path.join(os.environ["ZI_DUMP_PAGE"], "marked.jpg"), "wb").write(marked.data)
        if os.environ.get("ZI_DUMP_PAGE"):       # self-contained copy for a look in a browser
            import base64, re
            def inline(m):
                r = c.get(m.group(1))
                return 'src="data:image/jpeg;base64,%s"' % base64.b64encode(r.data).decode() if r.status_code == 200 else m.group(0)
            for rid, name in ((r3, "defect"), (r2_, "accepted"), (r1, "old")):
                out = re.sub(r'src="(/(?:api/results|r)/[^"]+)"', inline, c.get(f"/r/{rid}").get_data(as_text=True))
                out = out.replace('<link rel="stylesheet" href="/static/jbmono.css">', "")
                open(os.path.join(os.environ["ZI_DUMP_PAGE"], f"result_{name}.html"), "w").write(out)

    def test_guards(self, mongo, nn, flask_app, authed_client, board):
        c = authed_client
        tid = _new_recipe(c, "No inspections")
        _upload_reference(c, tid, board)
        c.put(f"/api/recipes/{tid}/draft", json={"zones": [self.A]})
        assert c.get(f"/api/recipes/{tid}/line_samples").get_json()["candidates"] == []
        assert c.post(f"/api/recipes/{tid}/line_samples", json={"items": []}).status_code == 400
        assert c.get(f"/api/recipes/{tid}/line_samples/image?result_id=nope&zone=0").status_code == 404
        with flask_app.test_client() as op:
            op.set_cookie("pcb_auth_key", "test-operator-key-2222")
            assert op.get(f"/api/recipes/{tid}/line_samples").status_code == 403


@pytest.mark.mongo
class TestTrialPublish:
    """A lead may put a recipe on the line with missing samples, as a trial."""

    @pytest.fixture()
    def lead(self, flask_app):
        with flask_app.test_client() as c:
            c.set_cookie("pcb_auth_key", "test-lead-key-1111")
            yield c

    def _few_samples_recipe(self, client, board, calibrate=True):
        tid = _new_recipe(client, "New product")
        _upload_reference(client, tid, board)
        assert client.put(f"/api/recipes/{tid}/draft",
                          json={"zones": [ZONE]}).status_code == 200
        for i in range(5):
            _add(client, tid, shoot(board, ZONE, quality=80 + i, brightness=i * 4),
                 "good", "iPhone 13", "1")
        if calibrate:
            _calibrate(client, tid)
        return tid

    def test_lead_publishes_a_trial_with_a_reason(self, mongo, nn, lead, board):
        import app as app_module
        tid = self._few_samples_recipe(lead, board)
        url = f"/api/recipes/{tid}/publish"
        check = lead.get(f"/api/recipes/{tid}/draft").get_json()["check"]
        assert check["trial_ok"] and not check["ok"]

        assert lead.post(url).status_code == 409                      # plain publish
        assert lead.post(url, json={"force": True}).status_code == 409   # not an admin
        assert lead.post(url, json={"trial": True}).status_code == 409   # no reason
        assert lead.post(url, json={"trial": True, "trial_reason": "abc"}).status_code == 409
        r = lead.post(url, json={"trial": True,
                                 "trial_reason": "New product, no defect boards yet"})
        assert r.status_code == 200 and r.get_json()["trial"] is True

        v = app_module._versions_col.find_one({"recipe_id": tid, "version": 1})
        assert v["status"] == "active" and not v["published_forced"]
        assert v["published_trial"]["reason"] == "New product, no defect boards yet"
        assert any("defect samples" in u for u in v["published_trial"]["unmet"])
        listed = {t["id"]: t for t in lead.get("/api/templates").get_json()["templates"]}
        assert listed[tid]["trial"] is True
        versions = lead.get(f"/api/recipes/{tid}").get_json()["versions"]
        assert versions[0]["published_trial"]["reason"]

        # the mark follows the recipe into the session and the saved result
        load = lead.get(f"/api/templates/{tid}").get_json()
        assert load["trial"] is True
        app_module.sessions[load["session_id"]]["checked"] = {
            0: {"score": 0.9, "defect_info": {"status": "ok", "defect_pct": 0, "verdict": "OK"}}}
        rid = lead.post(f"/api/session/{load['session_id']}/save_result",
                        json={}).get_json()["result_id"]
        assert app_module._results_col.find_one({"result_id": rid})["recipe_trial"] is True

    def test_no_trial_without_calibration(self, mongo, nn, lead, board):
        tid = self._few_samples_recipe(lead, board, calibrate=False)
        r = lead.post(f"/api/recipes/{tid}/publish",
                      json={"trial": True, "trial_reason": "want it on the line"})
        assert r.status_code == 409
        assert r.get_json()["check"]["trial_ok"] is False

    def test_full_publish_is_not_a_trial_and_rollback_keeps_the_mark(
            self, mongo, nn, authed_client, board):
        import app as app_module
        tid = self._few_samples_recipe(authed_client, board)
        authed_client.post(f"/api/recipes/{tid}/publish",
                           json={"trial": True, "trial_reason": "first boards"})
        # v2 gets the missing samples and is published normally
        assert authed_client.post(f"/api/recipes/{tid}/draft").get_json()["version"] == 2
        for i in range(10):
            _add(authed_client, tid, shoot(board, ZONE, quality=70 + i),
                 "good", "Xiaomi 14", str(i % 3 + 2))
        for i in range(2):
            out = _add(authed_client, tid, shoot(board, ZONE, defect=True, quality=90 - i),
                       "defect", "Xiaomi 14", "9")
            box = {"x": ZONE["x"] + 0.02, "y": ZONE["y"] + 0.02, "w": 0.05, "h": 0.05}
            authed_client.patch(f"/api/samples/{out['samples'][0]['id']}",
                                json={"defects": [{"box": box, "type": "wrong_part"}]})
        _calibrate(authed_client, tid)
        d = authed_client.get(f"/api/recipes/{tid}/draft").get_json()
        body = {"accept_missed": True, "reason": "test data"} if d["check"]["needs_ack"] else {}
        assert d["check"]["ok"], d["check"]
        r = authed_client.post(f"/api/recipes/{tid}/publish", json=body)
        assert r.status_code == 200 and r.get_json()["trial"] is False
        assert app_module._templates_col.find_one({"id": tid})["trial"] is False
        assert authed_client.get(f"/api/templates/{tid}").get_json()["trial"] is False
        # back to v1: it is a trial again
        assert authed_client.post(f"/api/recipes/{tid}/rollback/1").status_code == 200
        assert app_module._templates_col.find_one({"id": tid})["trial"] is True
        v1 = app_module._versions_col.find_one({"recipe_id": tid, "version": 1})
        assert v1["published_trial"]["reason"] == "first boards"


@pytest.mark.mongo
class TestPhonePhotoWithSeveralZonesInFrame:
    """One photo can hold more than one zone. After a warning or defect on a
    zone the phone moves on; the next photo must go to the zone the phone
    shows (or, without that hint, to a zone not shot yet) — not back to the
    zone that was just shot."""

    A = {"x": 0.08, "y": 0.20, "w": 0.30, "h": 0.40, "label": "A", "subzones": []}
    B = {"x": 0.55, "y": 0.20, "w": 0.30, "h": 0.40, "label": "B", "subzones": []}
    BOTH = {"x": 0.08, "y": 0.20, "w": 0.77, "h": 0.40}

    @pytest.fixture(scope="class")
    @classmethod
    def recipe(cls, flask_app, mongo_available):
        self = cls
        if not mongo_available:
            pytest.skip("MongoDB not available")
        import app as app_module
        if not app_module.NN_AVAILABLE:
            pytest.skip("neural engine not available")
        board = make_board()
        with flask_app.test_client() as c:
            c.set_cookie("pcb_auth_key", "test-admin-key-0000")
            tid = _new_recipe(c, "Two zones")
            _upload_reference(c, tid, board)
            assert c.put(f"/api/recipes/{tid}/draft",
                         json={"zones": [self.A, self.B]}).status_code == 200
            for i in range(5):
                _add(c, tid, shoot(board, self.BOTH, quality=82 + i, brightness=i * 3),
                     "good", "iPhone 13", "1")
            _calibrate(c, tid)
            r = c.post(f"/api/recipes/{tid}/publish",
                       json={"trial": True, "trial_reason": "test recipe"})
            assert r.status_code == 200, r.get_json()
        return tid, board

    @staticmethod
    def _phone(client, tid):
        sid = client.get(f"/api/templates/{tid}").get_json()["session_id"]
        token = client.post(f"/api/session/{sid}/mobile_qr").get_json()["token"]

        def send(photo, zone_index=None):
            data = {"photo": (io.BytesIO(photo), "p.jpg")}
            if zone_index is not None:
                data["zone_index"] = str(zone_index)
            r = client.post(f"/api/mobile/{token}/zone_photo", data=data,
                            content_type="multipart/form-data")
            assert r.status_code == 200, r.get_json()
            return r.get_json()
        return send

    def test_next_photo_goes_to_the_zone_on_screen(self, recipe, authed_client):
        tid, board = recipe
        send = self._phone(authed_client, tid)
        first = send(shoot(board, self.BOTH, defect=True), zone_index=0)
        assert first["zone"] == "A" and first["result"] in ("warn", "defect")
        # the phone has moved on to B; A is still in the frame
        second = send(shoot(board, self.BOTH, quality=88), zone_index=1)
        assert second["zone"] == "B"
        assert sorted(second["checked_zones"]) == [0, 1]
        # going back to A on the phone retakes A
        assert send(shoot(board, self.BOTH, quality=86), zone_index=0)["zone"] == "A"

    def test_without_the_hint_an_unshot_zone_comes_first(self, recipe, authed_client):
        tid, board = recipe
        send = self._phone(authed_client, tid)
        first = send(shoot(board, self.BOTH, defect=True))
        assert first["zone"] == "A" and first["result"] in ("warn", "defect")
        assert send(shoot(board, self.BOTH, quality=88))["zone"] == "B"

    def test_unmatched_photo_says_why_and_is_kept(self, recipe, authed_client):
        from tests.conftest import FAKE_R2
        tid, board = recipe
        send = self._phone(authed_client, tid)
        prefix = f"debug/unmatched/{tid}/"
        before = {k for k in FAKE_R2 if k.startswith(prefix)}

        # closer than the zone: only part of zone A is in the frame
        part = send(shoot(board, {"x": 0.0, "y": 0.20, "w": 0.24, "h": 0.40}), zone_index=0)
        assert part["matched"] is False
        assert "in the frame" in part["hint"] and "A is only" in part["hint"]

        # not this board at all
        other = cv2.imencode(".jpg", make_board(seed=99))[1].tobytes()
        lost = send(other, zone_index=0)
        assert lost["matched"] is False and "Could not find this place" in lost["hint"]

        # blurred beyond use
        blurred = cv2.GaussianBlur(cv2.imdecode(np.frombuffer(shoot(board, self.BOTH), np.uint8), 1), (0, 0), 14)
        soft = send(cv2.imencode(".jpg", blurred)[1].tobytes(), zone_index=0)
        if not soft["matched"]:
            assert "blurry" in soft["hint"]

        kept = sorted(k for k in FAKE_R2 if k.startswith(prefix) and k not in before)
        assert len([k for k in kept if k.endswith(".jpg")]) >= 2
        meta = json.loads(FAKE_R2[next(k for k in kept if k.endswith(".json"))])
        assert meta["expected_zone"] == 0 and meta["why"] in ("partly_in_frame", "not_aligned")
        assert meta["recipe"] == tid and meta["size"][0] > 0
        # a photo that is checked is not kept
        n = len([k for k in FAKE_R2 if k.startswith(prefix)])
        assert send(shoot(board, self.BOTH), zone_index=0)["matched"] is True
        assert len([k for k in FAKE_R2 if k.startswith(prefix)]) == n

    def test_hint_is_ignored_when_that_zone_is_not_in_the_frame(self, recipe, authed_client):
        tid, board = recipe
        send = self._phone(authed_client, tid)
        assert send(shoot(board, self.A), zone_index=1)["zone"] == "A"
        assert send(shoot(board, self.B), zone_index=99)["zone"] == "B"


@pytest.mark.mongo
class TestRecipeStrictness:
    def test_operator_cannot_override_recipe_sensitivity(
            self, mongo, nn, flask_app, authed_client, board):
        # reference-comparison (uncalibrated) recipe: strictness applies
        tid = _ready_recipe(authed_client, board, zone_sens=1.9, calibrate=False)
        # give the recipe to line1 so the operator can see it
        import app as app_module
        app_module._templates_col.update_one({"id": tid}, {"$set": {"group": "line1"}})
        assert authed_client.post(f"/api/recipes/{tid}/publish",
                                  json={"force": True}).status_code == 200
        photo = shoot(board, ZONE)
        with flask_app.test_client() as op:
            op.set_cookie("pcb_auth_key", "test-operator-key-2222")
            sid = op.get(f"/api/templates/{tid}").get_json()["session_id"]
            r = op.post(f"/api/session/{sid}/check",
                        data={"photo": (io.BytesIO(photo), "p.jpg"),
                              "zone_sensitivity": "0.0"},
                        content_type="multipart/form-data").get_json()
        assert r["defect"]["zone_sensitivity"] == 1.9
        sid = authed_client.get(f"/api/templates/{tid}").get_json()["session_id"]
        r = authed_client.post(f"/api/session/{sid}/check",
                               data={"photo": (io.BytesIO(photo), "p.jpg"),
                                     "zone_sensitivity": "0.3"},
                               content_type="multipart/form-data").get_json()
        assert r["defect"]["zone_sensitivity"] == 0.3


@pytest.mark.mongo
class TestPhoneSampleCapture:
    def test_sample_token_flow(self, mongo, nn, flask_app, authed_client, board):
        tid = _new_recipe(authed_client)
        _upload_reference(authed_client, tid, board)
        authed_client.put(f"/api/recipes/{tid}/draft", json={"zones": [ZONE]})
        token = authed_client.post(f"/api/recipes/{tid}/sample_qr").get_json()["token"]
        with flask_app.test_client() as phone:              # no auth cookie
            st = phone.get(f"/api/mobile/{token}/sample_status").get_json()
            assert st["has_reference"] and st["min_good"] == R.MIN_GOOD_PER_ZONE
            r = phone.post(f"/api/mobile/{token}/sample",
                           data={"photo": (io.BytesIO(shoot(board, ZONE)), "p.jpg"),
                                 "kind": "good", "device": "iPhone 14", "board": "1"},
                           content_type="multipart/form-data").get_json()
            assert r["sample"]["aligned"] and r["sample"]["visible_zones"] == [0]
            assert r["summary"]["zones"][0]["good"] == 1
            # an inspection token endpoint must not accept a sample token
            assert phone.get(f"/api/mobile/{token}/info").status_code == 404


@pytest.mark.mongo
class TestSharedRecipes:
    def test_recipe_without_group_is_usable_by_every_group(
            self, mongo, flask_app, authed_client):
        import app as app_module
        app_module._templates_col.insert_one({
            "id": "shared01", "name": "Shared", "version": 1, "zones": [ZONE],
            "ref_image": "ref.jpg"})            # legacy: no group field at all
        from tests.conftest import FAKE_R2
        FAKE_R2["templates/shared01/ref.jpg"] = cv2.imencode(".jpg", make_board())[1].tobytes()
        with flask_app.test_client() as op:
            op.set_cookie("pcb_auth_key", "test-operator-key-2222")   # line1
            ids = [t["id"] for t in op.get("/api/templates").get_json()["templates"]]
            assert "shared01" in ids
            assert op.get("/api/templates/shared01").status_code == 200
        with flask_app.test_client() as lead:
            lead.set_cookie("pcb_auth_key", "test-lead-key-1111")      # line1
            # editing a shared recipe is for admins
            assert lead.get("/api/recipes/shared01").status_code == 404


@pytest.mark.mongo
class TestCalibration:
    def test_publish_needs_fresh_calibration(self, mongo, nn, authed_client, board):
        tid = _ready_recipe(authed_client, board, calibrate=False)
        r = authed_client.post(f"/api/recipes/{tid}/publish")
        assert r.status_code == 409
        assert any("Not calibrated" in b for b in r.get_json()["check"]["blockers"])
        st = _calibrate(authed_client, tid)
        z = st["calibration"]["zones"][0]
        assert z["n_good"] == 15 and z["caught"] == 2 and z["false_alarms"] == 0
        # progress polling returns the job only
        light = authed_client.get(f"/api/recipes/{tid}/calibrate?job=1").get_json()
        assert set(light) == {"job"} and light["job"]["state"] == "done"
        assert st["check"]["ok"], st["check"]
        # excluding a sample makes the calibration stale
        sid = authed_client.get(f"/api/recipes/{tid}/samples?kind=good").get_json()["samples"][0]["id"]
        authed_client.patch(f"/api/samples/{sid}", json={"excluded": True})
        st = authed_client.get(f"/api/recipes/{tid}/draft/state").get_json()
        assert any("out of date" in b for b in st["check"]["blockers"])

    def test_strictness_slider_recomputes_thresholds(self, mongo, nn, authed_client, board):
        tid = _ready_recipe(authed_client, board)
        cal = authed_client.get(f"/api/recipes/{tid}/calibrate").get_json()["calibration"]
        r = authed_client.put(f"/api/recipes/{tid}/draft/calibration", json={"margin": 1.5}).get_json()
        assert r["calibration"]["zones"][0]["t_ok"] > cal["zones"][0]["t_ok"]
        assert r["calibration"]["margin"] == 1.5

    def test_zone_limit_and_publishing_with_accepted_misses(self, mongo, nn, authed_client, board):
        import app as app_module
        tid = _ready_recipe(authed_client, board)
        cal = authed_client.get(f"/api/recipes/{tid}/calibrate").get_json()["calibration"]
        z = cal["zones"][0]
        # synthetic defects are far too obvious for the limit range: make them subtle
        worst = max(z["good_scores"])
        for d in z["defects"]:
            d["score"] = worst * 1.5
            d["sub_scores"] = [worst * 1.5 for _ in d["sub_scores"]]
        app_module._versions_col.update_one({"recipe_id": tid, "status": "draft"},
                                            {"$set": {"calibration": cal}})
        above = round(worst * 1.6, 2)
        r = authed_client.put(f"/api/recipes/{tid}/draft/calibration", json={"zones": {"0": above}}).get_json()
        z = r["calibration"]["zones"][0]
        assert abs(z["t_ok"] - above) < 0.01 and z["caught"] == 0
        assert r["check"]["ok"] and r["check"]["needs_ack"]          # not a blocker any more
        assert "Z1: 2 of 2 defect samples pass as OK" in r["check"]["needs_ack"]
        r = authed_client.post(f"/api/recipes/{tid}/publish", json={})
        assert r.status_code == 409 and "accept" in r.get_json()["error"]
        r = authed_client.post(f"/api/recipes/{tid}/publish", json={"accept_missed": True, "reason": "x"})
        assert r.status_code == 409                                   # reason too short
        r = authed_client.post(f"/api/recipes/{tid}/publish",
                               json={"accept_missed": True, "reason": "no more defect boards"})
        assert r.status_code == 200
        v = authed_client.get(f"/api/recipes/{tid}").get_json()["versions"][0]
        assert v["published_accepted"]["reason"] == "no more defect boards"
        assert v["published_accepted"]["missed"] and not v["published_forced"]

    def test_zone_limit_survives_recalibration(self, mongo, nn, authed_client, board):
        tid = _ready_recipe(authed_client, board)
        z = authed_client.get(f"/api/recipes/{tid}/calibrate").get_json()["calibration"]["zones"][0]
        limit = round(max(z["good_scores"]) * 1.4, 2)
        authed_client.put(f"/api/recipes/{tid}/draft/calibration", json={"zones": {"0": limit}})
        st = _calibrate(authed_client, tid)
        assert abs(st["calibration"]["zones"][0]["margin"] - 1.4) < 0.01

    def test_live_viewpoint_hints(self, mongo, nn, authed_client, client, board, monkeypatch):
        import app as app_module
        monkeypatch.setattr(app_module, "GUIDE_SPACING", 0.0)       # no server-wide pacing here
        tid = _ready_recipe(authed_client, board)
        photo = shoot(board, ZONE, quality=88)
        # lead's phone while collecting samples: typical viewpoint from the good samples
        token = authed_client.post(f"/api/recipes/{tid}/sample_qr").get_json()["token"]
        d = client.post(f"/api/mobile/{token}/sample_guide",
                        data={"photo": (io.BytesIO(photo), "f.jpg")}, content_type="multipart/form-data").get_json()
        assert d["aligned"] and d["zones"][0]["in_frame"]
        assert isinstance(d["zones"][0]["view_dev"], float) and len(d["zones"][0]["move"]) == 2
        # operator's phone: typical viewpoint from the published calibration
        assert authed_client.post(f"/api/recipes/{tid}/publish").status_code == 200
        sid = authed_client.get(f"/api/templates/{tid}").get_json()["session_id"]
        token = authed_client.post(f"/api/session/{sid}/mobile_qr").get_json()["token"]
        d = client.post(f"/api/mobile/{token}/guide",
                        data={"photo": (io.BytesIO(photo), "f.jpg")}, content_type="multipart/form-data").get_json()
        assert d["aligned"] and d["zones"][0]["in_frame"] and d["zones"][0]["view_dev"] is not None
        assert d["limits"] == [10.0, 20.0]
        # pacing: a second hint right after the first is refused cheaply
        monkeypatch.setattr(app_module, "GUIDE_SPACING", 60.0)
        d = client.post(f"/api/mobile/{token}/guide",
                        data={"photo": (io.BytesIO(photo), "f.jpg")}, content_type="multipart/form-data").get_json()
        assert d == {"busy": True}

    def test_calibrated_inspection(self, mongo, nn, authed_client, board):
        tid = _ready_recipe(authed_client, board)
        assert authed_client.post(f"/api/recipes/{tid}/publish").status_code == 200
        sid = authed_client.get(f"/api/templates/{tid}").get_json()["session_id"]

        def check(photo):
            import app as app_module
            app_module.sessions[sid]["checked"] = {}
            return authed_client.post(f"/api/session/{sid}/check",
                                      data={"photo": (io.BytesIO(photo), "p.jpg")},
                                      content_type="multipart/form-data").get_json()
        good = check(shoot(board, ZONE, quality=87, brightness=7))
        assert good["mode"] == "calibrated" and good["matched"]
        assert good["defect"]["status"] == "ok", good["defect"]["anomaly"]
        bad = check(shoot(board, ZONE, defect=True, quality=86))
        assert bad["defect"]["status"] in ("warn", "defect")
        rid = authed_client.post(f"/api/session/{sid}/save_result", json={}).get_json()["result_id"]
        import app as app_module
        rec = app_module._results_col.find_one({"result_id": rid})
        assert rec["zones"][0]["anomaly"]["mode"] == "calibrated"
