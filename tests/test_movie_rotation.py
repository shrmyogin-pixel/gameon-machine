"""The 7-a-day rotation (data/movie_rotation_state.json), the five history buckets and the Instagram / TikTok hashtags.
No network, no Claude."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clipper import movie, movie_hashtags, review
from clipper.config import load_config

NEW = ("score_sound", "alternate_cut", "casting_what_if", "production_design", "cult_comeback", "filming_locations", "quote_origins")


def src(title="T"):
    return movie.Source(1, "Wikipedia", title, "https://en.wikipedia.org/wiki/T", "text", None, title, {})


def draft(bucket, n):
    return movie.Draft(bucket=bucket, badge="X", sources=[src()], films=[f"Film {n}"], hook=f"Hook number {n} here?",
                       hook_pattern="p", script="s", headline="h", title="t", description="d", tags=[], hashtags=[],
                       sensitive=False, sensitive_reason="")


class Rotation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = load_config()
        self.cfg.data_dir = Path(self.tmp.name)
        self.names = list(movie.BUCKET_NAMES)

    def run_tts(self, count=7, **kw):
        asked = []

        def write(cfg_, wl_, bucket, *a, **k):
            asked.append(bucket["name"])
            return draft(bucket["name"], len(asked))
        voiced = mock.patch.object(movie, "voiced_item")
        with mock.patch.object(movie, "write_draft", side_effect=write), voiced, \
                mock.patch.object(movie, "current_radar", return_value={"films": []}), \
                mock.patch.object(movie, "history", return_value=[]), \
                mock.patch.object(movie.movie_learn, "bucket_stats", return_value={}), \
                mock.patch.object(movie.movie_learn, "write_playbook"):
            movie.run_tts(self.cfg, count, **kw)
        return asked

    def state(self):
        return json.loads(movie.rotation_path(self.cfg).read_text(encoding="utf-8"))

    def test_there_are_26_buckets_and_the_new_seven_are_in(self):
        self.assertEqual(len(self.names), 26)
        self.assertEqual(len(set(self.names)), 26)
        for name in NEW:
            self.assertIn(name, self.names)
        self.assertIn("cinema_experiments", self.names)

    def test_default_batch_is_seven(self):
        self.assertEqual(movie.DEFAULT_COUNT, 7)

    def test_runs_pick_the_next_seven_and_wrap(self):
        seen = []
        for _ in range(4):
            seen += self.run_tts(7)
        self.assertEqual(seen, [self.names[i % 26] for i in range(28)])
        self.assertEqual(self.state()["next"], self.names[28 % 26])

    def test_every_bucket_is_reached_within_four_runs(self):
        seen = set()
        for _ in range(4):
            seen |= set(self.run_tts(7))
        self.assertEqual(seen, set(self.names))

    def test_pointer_is_kept_by_name_so_a_new_bucket_does_not_break_it(self):
        movie.write_json(movie.rotation_path(self.cfg), {"next": "easter_eggs", "index": 3})
        self.assertEqual(movie.rotation_start(self.cfg, self.names), self.names.index("easter_eggs"))
        movie.write_json(movie.rotation_path(self.cfg), {"next": "a_removed_bucket", "index": 5})
        self.assertEqual(movie.rotation_start(self.cfg, self.names), 5)
        movie.rotation_path(self.cfg).write_text("not json", encoding="utf-8")
        self.assertEqual(movie.rotation_start(self.cfg, self.names), 0)

    def test_explicit_bucket_and_dry_run_leave_the_pointer_alone(self):
        self.run_tts(3)
        before = self.state()
        self.assertEqual(self.run_tts(2, only=["showdown"]), ["showdown"] * 2)
        self.assertEqual(self.state(), before)
        self.run_tts(4, dry_run=True)
        self.assertEqual(self.state(), before)

    def test_explicit_count_still_rotates(self):
        self.assertEqual(self.run_tts(3), self.names[:3])
        self.assertEqual(self.run_tts(2), self.names[3:5])

    def test_a_bucket_with_nothing_today_is_stepped_over_and_not_repeated_next_run(self):
        calls = []

        def write(cfg_, wl_, bucket, *a, **k):
            calls.append(bucket["name"])
            if bucket["name"] == self.names[1]:
                raise movie.MovieError("nothing new")
            return draft(bucket["name"], len(calls))
        with mock.patch.object(movie, "write_draft", side_effect=write), mock.patch.object(movie, "voiced_item"), \
                mock.patch.object(movie, "current_radar", return_value={"films": []}), \
                mock.patch.object(movie, "history", return_value=[]), \
                mock.patch.object(movie.movie_learn, "bucket_stats", return_value={}), \
                mock.patch.object(movie.movie_learn, "write_playbook"):
            movie.run_tts(self.cfg, 3)
        self.assertEqual(calls, self.names[:4])                  # the failed one is replaced by the next in rotation
        self.assertEqual(self.state()["next"], self.names[4])

    def test_rotation_can_be_switched_off(self):
        self.cfg.raw.setdefault("movie", {})["rotation"] = False
        self.run_tts(3)
        self.assertFalse(movie.rotation_path(self.cfg).exists())


class NewBuckets(unittest.TestCase):
    def setUp(self):
        self.wl = movie.load_watchlist()
        self.by = {b["name"]: b for b in self.wl["buckets"]}

    def test_each_has_a_badge_films_a_task_and_hooks(self):
        bank = {h["bucket"] for h in self.wl["hook_patterns"]}
        for name in NEW:
            b = self.by[name]
            self.assertTrue(b["badge"].isupper(), name)
            self.assertGreaterEqual(len(b["films"]), 8, name)
            self.assertIn(name, movie.TASKS)
            self.assertIn(name, bank)
            self.assertGreaterEqual(sum(h["bucket"] == name for h in self.wl["hook_patterns"]), 3, name)
            self.assertIn(name, movie.RELEASED_ONLY)

    def test_hook_ids_are_unique_and_the_old_ones_are_still_there(self):
        ids = [h["id"] for h in self.wl["hook_patterns"]]
        self.assertEqual(len(ids), len(set(ids)))
        for old in ("mv3_talk_01", "mv2_exp_01", "mv2_craft_01", "mv3_post_01"):
            self.assertIn(old, ids)

    def test_buckets_have_distinct_angles(self):
        badges = [b["badge"] for b in self.wl["buckets"]]
        self.assertEqual(len(badges), len(set(badges)))
        self.assertEqual(self.by["cinema_experiments"]["badge"], "ON-SET EXPERIMENTS")

    def test_gates_refuse_a_source_with_no_such_story(self):
        plain = [src()]
        plain[0].text = "A film about a man who goes to the shops and comes back. It was released in March."
        for name in NEW:
            self.assertTrue(movie.source_gap(name, plain), name)

    def test_gates_accept_a_source_that_has_one(self):
        texts = {
            "score_sound": "The composer wrote the score for strings and a choir. The soundtrack used silence and an orchestra.",
            "alternate_cut": "The original ending was cut after test screenings and a reshoot replaced it.",
            "casting_what_if": "He was originally cast but turned down the role, and she was replaced by another actor.",
            "production_design": "The production designer built a full-scale set; the costume designer made the costumes by hand.",
            "cult_comeback": "The film flopped, then built a cult following after a restoration and a festival re-release.",
        }
        for name, text in texts.items():
            s = src()
            s.text = text
            self.assertEqual(movie.source_gap(name, [s]), "", name)

    def test_script_angle_checks(self):
        d = draft("cult_comeback", 1)
        d.script = "It sold almost nothing. Then a midnight cult crowd found it."
        self.assertTrue(movie.SCRIPT_ANGLE["cult_comeback"][0].search(d.script))
        self.assertFalse(movie.SCRIPT_ANGLE["cult_comeback"][0].search("A quiet drama about a dentist."))

    def test_existing_watchlist_buckets_keep_their_keyword_gates(self):
        for name in ("post_credits", "cinema_experiments", "talk_of_town", "hype_watch"):
            self.assertTrue(self.by[name].get("feeds") or name == "post_credits" or name == "cinema_experiments")


class Hashtags(unittest.TestCase):
    VERIFIED = {"directors": ["Christopher Nolan"], "cast": ["Cillian Murphy", "Emily Blunt"], "canonical_title": "Oppenheimer"}

    def test_counts_and_channel_tag(self):
        for bucket in movie.BUCKET_NAMES:
            tags = movie_hashtags.build(bucket, ["Oppenheimer (film)"], self.VERIFIED, {"why": "recent box-office number one"})
            self.assertTrue(4 <= len(tags["instagram"]) <= 5, (bucket, tags))
            self.assertTrue(4 <= len(tags["tiktok"]) <= 5, (bucket, tags))
            self.assertEqual(tags["instagram"][-1], "#CinemaSpark")
            self.assertEqual(tags["tiktok"][-1], "#CinemaSpark")

    def test_topic_signals_are_used(self):
        tags = movie_hashtags.build("director_signature", ["Inception"], self.VERIFIED, {"why": "Netflix Top 10 films rank 3"})
        self.assertIn("#Inception", tags["instagram"])
        self.assertIn("#ChristopherNolan", tags["instagram"])
        self.assertIn("#FilmDirector", tags["instagram"])
        self.assertIn("#Netflix", tags["instagram"])
        self.assertIn("#MovieTok", movie_hashtags.build("easter_eggs", ["Heat"], {}, {})["tiktok"])

    def test_no_spammy_tags_and_no_duplicates(self):
        spam = {"fyp", "foryou", "foryoupage", "viral", "love", "trending", "instagood", "explore", "reels", "shorts", "follow"}
        for bucket in movie.BUCKET_NAMES:
            tags = movie_hashtags.build(bucket, ["Fyp"], {"directors": ["Viral Love"]}, {})
            for platform in tags.values():
                low = [t.lower() for t in platform]
                self.assertEqual(len(low), len(set(low)))
                self.assertFalse(spam & {t.lstrip("#") for t in low}, (bucket, platform))
                for t in platform:
                    self.assertRegex(t, r"^#[A-Za-z0-9]{3,29}$")

    def test_tag_of(self):
        self.assertEqual(movie_hashtags.tag_of("The Big Lebowski (1998 film)"), "#TheBigLebowski")
        self.assertEqual(movie_hashtags.tag_of("Amélie"), "#Amelie")
        self.assertEqual(movie_hashtags.tag_of("Up"), "")
        self.assertEqual(movie_hashtags.tag_of(""), "")

    def test_from_analysis_prefers_the_stored_lists_and_builds_old_ones(self):
        stored = {"social_hashtags": {"instagram": ["#A1Tag", "#B2Tag", "#C3Tag", "#CinemaSpark"],
                                      "tiktok": ["#D4Tag", "#E5Tag", "#F6Tag", "#CinemaSpark"]}}
        self.assertEqual(movie_hashtags.from_analysis(stored)["instagram"][0], "#A1Tag")
        old = {"movie": {"bucket": "easter_eggs", "films": ["Heat (film)"], "signals": {"why": ""}}}
        self.assertEqual(movie_hashtags.from_analysis(old)["instagram"][-1], "#CinemaSpark")
        self.assertEqual(movie_hashtags.from_analysis({"title": "a news clip"}), {"instagram": [], "tiktok": []})


class ReviewView(unittest.TestCase):
    def test_clip_view_carries_both_lists_for_a_movie_clip(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = load_config()
        cfg.clips_dir = Path(tmp.name)
        folder = Path(tmp.name) / "movie-easter-eggs-1"
        folder.mkdir()
        tags = movie_hashtags.build("easter_eggs", ["Heat (film)"], {}, {})
        (folder / "analysis.json").write_text(json.dumps({"social_hashtags": tags}), encoding="utf-8")
        clip = {"id": 1, "folder": folder.name, "platform": "movie", "status": "rendered", "description": "x\n\nSources & Credits: y",
                "credit_line": "Sources & Credits: y", "tags": []}
        view = review.clip_view(clip, cfg)
        self.assertEqual(view["hashtags_instagram"], tags["instagram"])
        self.assertEqual(view["hashtags_tiktok"], tags["tiktok"])
        clip["platform"] = "news"
        self.assertEqual(review.clip_view(clip, cfg)["hashtags_instagram"], [])

    def test_the_page_has_copy_buttons(self):
        page = (Path(review.__file__).parent / "review_page.html").read_text(encoding="utf-8")
        self.assertIn("hashtagRow(\"Instagram\"", page)
        self.assertIn("hashtagRow(\"TikTok\"", page)
        self.assertIn("clipboard", page)


if __name__ == "__main__":
    unittest.main()
