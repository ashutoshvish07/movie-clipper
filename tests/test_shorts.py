import json
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask

import clipper
import gaming
import shorts
import youtube_pub


class EditorialTests(unittest.TestCase):
    def test_dynamic_selection_removes_weak_and_overlapping_moments(self):
        peaks = [{"peak": t, "reaction": .9, "action": 1, "probe": 1, "aud": 0} for t in (14, 27, 75, 100, 125)]
        strong = {k: 85 for k in shorts.WEIGHTS}

        def edit(start, end, scores=strong, hook_offset=.5):
            return dict(start=start, hook=start + hook_offset, end=end, kind="action", scores=scores, filler=[])

        edits = {0: edit(5, 22), 1: edit(0, 21), 2: edit(4, 34),
                 3: edit(2, 16, {k: 38 for k in strong}), 4: edit(3, 15, hook_offset=1.2)}
        with (patch.object(shorts, "sources", return_value=[]), patch.object(shorts, "_peaks", return_value=peaks),
              patch.object(shorts, "_ai_edits", return_value=edits), patch.object(shorts, "load_feedback", return_value={}),
              patch.object(gaming, "transcribe_words", return_value=[]), patch.object(gaming, "frame_motion", return_value=(10,) * 43)):
            clips = shorts.select("source.mp4", 180, 6, gaming.clean_settings({"ocr": False}), "base", "gsk_test", [], {},
                                  lambda *_: None)
        self.assertEqual([c["end"] - c["start"] for c in clips], [17, 30])
        self.assertTrue(all(c["hook"] <= 1 for c in clips))
        self.assertTrue(all(c["components"] == strong for c in clips))

    def test_silence_does_not_remove_active_gameplay_or_opening(self):
        db = [-60.0 if i < 20 or 35 <= i < 57 or 80 <= i < 105 else -18.0 for i in range(150)]
        import numpy as np

        motion = (0, 0, 0, 12, 12, 12, 2, 2, 2, 2, 2, 2, 2, 2, 2)
        keep = gaming.retention_segments(np.asarray(db), .1, 15, [], motion, {}, True, 30)
        self.assertEqual(keep[0][0], 0)
        self.assertGreaterEqual(keep[0][1], 1.25)
        self.assertTrue(any(a <= 3.5 and b >= 5.7 for a, b in keep))
        self.assertFalse(any(a <= 9.25 <= b for a, b in keep))

    def test_short_metadata_uses_verified_identity_and_evidence(self):
        ctx = dict(adaptive_shorts=True, source_title="GTA 6", verified_game="GTA 5", events=["VICTORY"])
        draft = dict(title_candidates=[{"title": "The Minecraft plan", "angle": "curiosity"}],
                     description="The clip is from Fortnite.", hashtags=["#Warzone", "#viral"])
        script = clipper._clean_script(draft, 1, "GTA 6", 1, "", ctx=ctx)
        self.assertEqual(script["detected_game"], "GTA 5")
        self.assertIn("#GTA5", script["fb_hashtags"])
        self.assertIn("#Victory", script["fb_hashtags"])
        self.assertNotIn("Minecraft", script["chapter_title"])
        self.assertNotIn("Fortnite", script["fb_caption"])
        self.assertNotIn("Warzone", script["fb_hashtags"])

    def test_perceptual_duplicate_requires_a_changing_sequence(self):
        frames = [f"{int.from_bytes(bytes([i]) * 8, 'big'):016x}" for i in (32, 3, 67, 125, 54, 7, 207, 255)]
        reencoded = [f"{int(frame, 16) ^ 1:016x}" for frame in frames]
        self.assertTrue(shorts.matching_footage(frames, ["0000000000000000"] + reencoded))
        self.assertFalse(shorts.matching_footage(frames[:1] * 12, frames[:1] * 12))


class PublishingTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.root = Path(temp)
        self.out = self.root / "output"
        self.enterContext(patch.dict(youtube_pub._ctx, {"base": self.root, "out": self.out}, clear=True))
        self.enterContext(patch.object(youtube_pub, "_tokens", return_value={"scope": youtube_pub.SCOPE_ANALYTICS}))
        self.enterContext(patch.object(shorts, "visual_fingerprint", return_value=["0000000000000000"]))
        app = Flask(__name__)
        app.register_blueprint(youtube_pub.bp)
        self.client = app.test_client()

    def clip(self, run, start, content):
        cid = f"{run}/clip_01"
        directory = self.out / cid
        directory.mkdir(parents=True)
        video = directory / "clip_01_final.mp4"
        video.write_bytes(content)
        meta = dict(index=1, adaptive_shorts=True, duration=15, chapter_title="A gameplay moment",
                    source_ids=["youtube:test_video1"], source_segments=[[start, start + 15]])
        (directory / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
        youtube_pub.register_results(dict(aspect="9:16", output_root=str(directory.parent), clips=[meta]))
        return cid, video

    def approve(self, cid, **changes):
        url = f"/youtube/uploads/{cid}/review"
        state = self.client.get(url).json
        body = dict(revision=state["revision"], reviewed=True, basis="owned")
        return self.client.post(url, json={**body, **changes})

    def test_single_bulk_and_worker_require_review_even_with_auto_settings(self):
        youtube_pub._write("youtube_settings.json", {"auto_upload": True, "approval": "auto", "schedule_enabled": True})
        cid, _ = self.clip("first", 20, b"clip")
        self.assertFalse(youtube_pub._records()[cid]["approved"])
        path = f"/youtube/uploads/{cid}"
        when = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        self.assertEqual(self.client.post(path + "/publish").status_code, 409)
        bulk = self.client.post("/youtube/schedule", json={"items": [{"id": cid, "publish_at": when}]}).json
        self.assertEqual(bulk["scheduled"], 0)
        self.assertEqual(self.approve(cid, basis="permission").status_code, 400)
        youtube_pub._update(cid, approved=True)  # simulate an older waiting record with no review
        with patch.object(youtube_pub, "_insert") as insert:
            youtube_pub._upload_one(cid)
            insert.assert_not_called()
        self.assertFalse(youtube_pub._records()[cid]["approved"])
        self.assertTrue(self.approve(cid).json["queued"])

    def test_overlap_and_same_bytes_block_other_runs(self):
        first, _ = self.clip("first", 20, b"video A")
        other, _ = self.clip("other", 31, b"video B")
        same, _ = self.clip("same", 80, b"video A")
        self.assertEqual(self.approve(first).status_code, 200)
        self.assertEqual(self.client.post(f"/youtube/uploads/{first}/publish").status_code, 200)
        self.assertEqual(self.approve(other).status_code, 409)
        self.assertEqual(self.approve(same).status_code, 409)

    def test_video_or_metadata_edit_requires_new_review(self):
        cid, video = self.clip("first", 20, b"initial")
        self.assertEqual(self.approve(cid).status_code, 200)
        video.write_bytes(b"then changed")
        self.assertEqual(self.client.post(f"/youtube/uploads/{cid}/publish").status_code, 409)
        self.assertEqual(self.approve(cid).status_code, 200)
        youtube_pub._update(cid, title="Changed title")
        self.assertEqual(self.client.post(f"/youtube/uploads/{cid}/publish").status_code, 409)

    def test_feedback_needs_comparable_groups_and_stays_bounded(self):
        records = {}
        for i in range(6):
            short = i < 3
            records[str(i)] = dict(youtube_id=str(i), privacy="public", uploaded_at=time.time() - 6 * 86400,
                                   adaptive_shorts=True, duration=14 if short else 29,
                                   analytics={"avg_pct": 94 if short else 61, "engaged_views": 300, "shares": 1},
                                   editorial={"style": "split" if short else "facecam", "moment": "action"})
        with patch.object(youtube_pub, "BASE_DIR_CACHE", self.root):
            result = youtube_pub._save_shorts_feedback(records)
        self.assertEqual(result["samples"], 6)
        self.assertGreater(result["length"]["10–17 s"], result["length"]["26–35 s"])
        self.assertLessEqual(max(result["layout"].values()), 3)
        self.assertNotIn("moment", result)

    def test_analytics_persists_engaged_views_and_first_second_watch_ratio(self):
        cid, _ = self.clip("first", 20, b"video")
        youtube_pub._update(cid, status="uploaded", privacy="public", uploaded_at=time.time() - 5 * 86400,
                            youtube_id="published1")
        values = {"video": "published1", "engagedViews": 120, "views": 250, "averageViewDuration": 12,
                  "averageViewPercentage": 80, "estimatedMinutesWatched": 24, "shares": 4}

        def report(_url, *, params, **_kwargs):
            if params["dimensions"] == "video":
                self.assertIn("engagedViews", params["metrics"])
                self.assertEqual(params["sort"], "-views")
                data = {"columnHeaders": [{"name": name} for name in values], "rows": [list(values.values())]}
            else:
                self.assertEqual(params["filters"], "video==published1")
                data = {"rows": [[.05, 1.1], [.07, .93], [1, .55]]}
            return SimpleNamespace(status_code=200, json=lambda: data)

        with (patch.object(youtube_pub, "BASE_DIR_CACHE", self.root), patch.object(youtube_pub, "_access_token", return_value="test"),
              patch.object(youtube_pub.requests, "get", side_effect=report)):
            self.assertEqual(youtube_pub.refresh_analytics(), {"analytics_updated": 1})
        data = youtube_pub._records()[cid]["analytics"]
        self.assertEqual(data["engaged_views"], 120)
        self.assertEqual(data["shares"], 4)
        self.assertEqual(data["retention"]["first_second"], .93)
