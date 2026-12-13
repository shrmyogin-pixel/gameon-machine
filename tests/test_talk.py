"""Movie mode, talk-of-the-town buckets: source checks, subjects, news boosts, Reddit scrubbing and the refill loop.
No network, no Claude."""
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from clipper import movie, movie_batch, movie_learn, movie_trends
from clipper.config import load_config


def src(text, title="Row", film=""):
    return movie.Source(1, "Variety", title, "https://variety.com/a", text, film=film)


def draft(bucket, films, script, text="Batman Begins and The Dark Knight and Batman Returns and Batman Forever."):
    return movie.Draft(bucket=bucket, badge="X", sources=[src(text)], films=films, hook="h", hook_pattern="p",
                       script=script, headline="Batman", title="Every Batman ranked here", description="d",
                       tags=["a"] * 8, hashtags=["#f"], sensitive=False, sensitive_reason="")


class NewSourceGaps(unittest.TestCase):
    def test_each_new_bucket_needs_its_kind_of_source(self):
        cases = {
            "post_credits": "In a mid-credits scene, Doom appears.",
            "true_story": "The film's historical accuracy was questioned by the family.",
            "fan_theories": "Fans have a theory that the ending sets up the sequel.",
            "showdown": "Keaton played him, Bale portrayed him, and Affleck starred as him.",
            "director_signature": "Nolan prefers practical effects and shoots on IMAX film.",
        }
        for bucket, good in cases.items():
            self.assertEqual(movie.source_gap(bucket, [src(good)]), "", bucket)
            self.assertTrue(movie.source_gap(bucket, [src("The film opened on Friday.")]), bucket)

    def test_feed_buckets_without_a_check_pass(self):
        for bucket in ("talk_of_town", "hype_watch", "actor_spotlight"):
            self.assertEqual(movie.source_gap(bucket, [src("anything")]), "")


class NewFactChecks(unittest.TestCase):
    def test_a_showdown_compares_three_to_five_films(self):
        two = draft("showdown", ["Batman Begins", "The Dark Knight"], "Two Batmen.")
        self.assertTrue(any("3 to 5" in p for p in movie.fact_problems("showdown", two, {}, 10)))
        three = draft("showdown", ["Batman Begins", "The Dark Knight", "Batman Returns"], "Three Batmen.")
        self.assertEqual(movie.fact_problems("showdown", three, {}, 10), [])

    def test_a_fan_theory_is_told_as_a_theory_and_names_no_user(self):
        text = "Batman Begins theory: fans think the ending sets up more."
        flat = draft("fan_theories", ["Batman Begins"], "Batman Begins ends with a twist.", text)
        self.assertTrue(any("as a theory" in p for p in movie.fact_problems("fan_theories", flat, {}, 10)))
        named = draft("fan_theories", ["Batman Begins"], "Fans think u/someone_here is right about Batman Begins.", text)
        self.assertTrue(any("Reddit user" in p for p in movie.fact_problems("fan_theories", named, {}, 10)))
        ok = draft("fan_theories", ["Batman Begins"], "Fans think Batman Begins hides a clue.", text)
        self.assertEqual(movie.fact_problems("fan_theories", ok, {}, 10), [])


class Subjects(unittest.TestCase):
    def test_role_and_person_articles_name_their_subject(self):
        self.assertEqual(movie.subject_name("Batman in film"), "Batman")
        self.assertEqual(movie.subject_name("Joker in other media"), "Joker")
        self.assertEqual(movie.subject_name("George Miller (filmmaker)"), "George Miller")
        self.assertEqual(movie.subject_name("Christopher Nolan"), "Christopher Nolan")

    def test_a_subject_in_todays_headlines_comes_first(self):
        bucket = {"evergreen": True, "subject": True, "films": ["Superman in film", "James Bond in film"],
                  "hot_words": {"James Bond in film": "Bond|007"}}
        radar = {"rows": [{"title": "Denis Villeneuve Pledges Traditional Bond"},
                          {"title": "Judi Dench on playing M in the Bond films"}]}
        flat = {"Superman in film": [100] * 17, "James Bond in film": [100] * 17}
        with mock.patch.object(movie_trends, "page_views", return_value=flat):
            ranked = movie.evergreen_articles(bucket, radar=radar)
        self.assertEqual([a for a, _ in ranked], ["James Bond in film", "Superman in film"])
        self.assertEqual(ranked[0][1]["film"], "James Bond")
        self.assertIn("in the news", ranked[0][1]["why"])

    def test_last_name_is_the_default_news_match(self):
        self.assertEqual(movie.hot_pattern({}, "Christopher Nolan"), "Nolan")

    def test_role_and_person_buckets_take_no_single_radar_film(self):
        radar = {"films": [{"title": "Hot", "article": "Hot (film)", "year": "2025", "parts":
                            {"velocity": 1, "recency": 1, "buzz": 1, "views_per_day": 9000, "view_ratio": 2}}]}
        wl = {"settings": {}}
        self.assertEqual(movie.trending_articles(wl, {"name": "showdown", "trending": False}, radar), [])

    def test_most_anticipated_takes_only_unreleased_films(self):
        parts = {"velocity": 1, "recency": 1, "buzz": 1, "views_per_day": 9000, "view_ratio": 2}
        radar = {"films": [{"title": "Out", "article": "Out (film)", "year": "2024", "parts": parts},
                           {"title": "Soon", "article": "Soon", "year": "", "parts": parts}]}
        now = datetime(2026, 11, 30, tzinfo=timezone.utc)
        got = movie.trending_articles({"settings": {}}, {"name": "hype_watch"}, radar, now)
        self.assertEqual([a for a, _ in got], ["Soon"])


class Sections(unittest.TestCase):
    TEXT = "Lead text.\n== Batman (1989) ==\nKeaton played him.\n== Video games ==\nGames.\n== The Batman (2022) ==\nPattinson."

    def test_sampled_mode_keeps_every_film_section_and_drops_the_rest(self):
        body = movie.sampled_sections(self.TEXT)
        self.assertIn("Keaton", body)
        self.assertIn("Pattinson", body)
        self.assertNotIn("Games.", body)

    def test_a_section_pattern_matches_differently_named_headings(self):
        text = "Lead.\n== Filmmaking style and techniques ==\nPractical effects.\n== Personal life ==\nPrivate."
        body = movie.bucket_body({"section_pattern": "style|technique"}, text)
        self.assertIn("Practical", body)
        self.assertNotIn("Private", body)


class FeedSignals(unittest.TestCase):
    def test_reddit_text_loses_user_names(self):
        text = movie_trends.scrub("Great theory here submitted by /u/someone_cool [link] [comments] and u/other_guy agrees")
        self.assertNotIn("someone_cool", text)
        self.assertNotIn("other_guy", text)
        self.assertNotIn("[link]", text)

    def test_reddit_gets_its_own_client_name(self):
        self.assertTrue(movie_trends.is_reddit("https://old.reddit.com/r/movies/top/.rss?t=day"))
        self.assertFalse(movie_trends.is_reddit("https://variety.com/feed/"))

    def test_a_story_many_outlets_run_counts_their_coverage(self):
        rows = [{"outlet": "Deadline", "title": "Villeneuve Pledges Unapologetic Bond"},
                {"outlet": "THR", "title": "Denis Villeneuve on his Bond plans"},
                {"outlet": "Variety", "title": "Bond producers say more soon"},
                {"outlet": "Collider", "title": "A quiet indie opens"}]
        self.assertEqual(movie_trends.coverage("What Villeneuve's Bond will look like", rows, "Screen Rant"), 3)
        self.assertEqual(movie_trends.coverage("a lowercase headline", rows), 0)

    def test_feeds_are_read_once_per_half_hour(self):
        movie_trends._feed_cache.clear()
        with mock.patch("feedparser.parse", return_value={"entries": []}) as parse:
            movie_trends.parse_url("https://example.org/feed")
            movie_trends.parse_url("https://example.org/feed")
        parse.assert_called_once()
        movie_trends._feed_cache.clear()


class Refill(unittest.TestCase):
    def test_a_bucket_with_nothing_left_is_replaced_by_the_next(self):
        cfg = load_config()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg.data_dir = Path(tmp.name)                    # no rotation pointer: the run starts at the first bucket
        wl = movie.load_watchlist()
        made = []

        def write(cfg_, wl_, bucket, *a, **k):
            if bucket["name"] == "talk_of_town":
                raise movie.MovieError("nothing new")
            made.append(bucket["name"])
            return movie.Draft(bucket=bucket["name"], badge="X", sources=[src("t", "T")], films=[f"F{len(made)}"],
                               hook=f"Hook number {len(made)} here?", hook_pattern="p", script="s", headline="h",
                               title="t", description="d", tags=[], hashtags=[], sensitive=False, sensitive_reason="")
        with mock.patch.object(movie, "write_draft", side_effect=write), \
             mock.patch.object(movie, "current_radar", return_value={"films": []}), \
             mock.patch.object(movie, "history", return_value=[]),              mock.patch.object(movie.movie_learn, "bucket_stats", return_value={}):
            queue = movie.run_tts(cfg, 4, dry_run=True)
        self.assertEqual(len(queue["drafts"]), 4)
        self.assertEqual(made, ["hype_watch", "showdown", "score_sound", "budget_vs_gross"])
        self.assertEqual([f[0] for f in queue["failed"]], ["talk_of_town"])

    def test_one_bucket_can_fill_several_slots(self):
        cfg = load_config()
        calls = []

        def write(cfg_, wl_, bucket, *a, **k):
            calls.append(bucket["name"])
            return movie.Draft(bucket=bucket["name"], badge="X", sources=[src("t", "T")], films=[f"F{len(calls)}"],
                               hook=f"Hook {len(calls)} here?", hook_pattern="p", script="s", headline="h", title="t",
                               description="d", tags=[], hashtags=[], sensitive=False, sensitive_reason="")
        with mock.patch.object(movie, "write_draft", side_effect=write), \
             mock.patch.object(movie, "current_radar", return_value={"films": []}), \
             mock.patch.object(movie, "history", return_value=[]):
            queue = movie.run_tts(cfg, 3, only=["showdown"], dry_run=True)
        self.assertEqual(calls, ["showdown"] * 3)
        self.assertEqual(len(queue["drafts"]), 3)

    def test_a_render_that_fails_is_refilled_from_another_bucket(self):
        cfg = load_config()
        result = {"made": [], "failed": [("talk_of_town", "no footage")]}
        with mock.patch.object(movie, "replacement", return_value=Path("item")) as repl, \
             mock.patch.object(movie_batch, "render_slot", return_value=Path("done")):
            movie_batch.refill(cfg, {}, {}, ["1"], result, 58.0, None)
        self.assertEqual(result["made"], ["done"])
        self.assertEqual(repl.call_args[0][2], "hype_watch")            # not the bucket that just failed



class Learning(unittest.TestCase):
    BUCKETS = [{"name": n} for n in ("a", "b", "c", "d")]

    def test_nothing_reviewed_keeps_the_watchlist_order(self):
        self.assertEqual(movie_learn.learned_order(self.BUCKETS, {}), self.BUCKETS)

    def test_kept_buckets_go_first_and_rejected_or_failing_ones_later(self):
        stats = {"a": {"kept": 0, "rejected": 5, "failed": 0, "made": 5},
                 "b": {"kept": 0, "rejected": 0, "failed": 4, "made": 0},
                 "c": {"kept": 5, "rejected": 0, "failed": 0, "made": 5}}
        names = [b["name"] for b in movie_learn.learned_order(self.BUCKETS, stats)]
        self.assertEqual(names[0], "c")
        self.assertEqual(names[1], "d")                     # untried: neutral prior plus the explore bonus
        self.assertEqual(set(names[2:]), {"a", "b"})

    def test_lessons_show_own_kept_and_rejected_hooks(self):
        stats = {"showdown": {"kept": 1, "rejected": 1, "failed": 2, "made": 2,
                              "kept_hooks": ["Five actors played Batman"], "rejected_hooks": ["Batman is a 1989 film"]}}
        text = movie_learn.lessons(stats, "showdown")
        self.assertIn("Five actors played Batman", text)
        self.assertIn("Batman is a 1989 film", text)
        self.assertIn("failed to render", text)
        self.assertEqual(movie_learn.lessons(stats, "other"), "")

    def test_stats_come_from_review_outcomes(self):
        import sqlite3, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.sqlite"
            con = sqlite3.connect(path)
            con.execute("CREATE TABLE clips (platform TEXT, handle TEXT, status TEXT, title TEXT, hook TEXT, "
                        "created_at TEXT DEFAULT (datetime('now')))")
            con.executemany("INSERT INTO clips (platform, handle, status, title, hook) VALUES (?,?,?,?,?)",
                            [("movie", "x", "approved", "t", "KEPT"), ("movie", "x", "rejected", "t", "NOPE"),
                             ("movie", "x", "failed", "t", ""), ("news", "x", "approved", "t", "OTHER")])
            con.commit()
            con.close()
            cfg = mock.Mock(database=path)
            s = movie_learn.bucket_stats(cfg)["x"]
        self.assertEqual((s["kept"], s["rejected"], s["failed"], s["made"]), (1, 1, 1, 2))
        self.assertEqual((s["kept_hooks"], s["rejected_hooks"]), (["KEPT"], ["NOPE"]))


class Framing(unittest.TestCase):
    def test_a_widescreen_crop_keeps_under_a_third_of_the_width(self):
        from clipper import movie_frame
        self.assertLess(movie_frame.crop_share(1920, 1080), 0.32)
        self.assertGreater(movie_frame.crop_share(1080, 1920), 0.9)                 # 9:16: only the zoom margin

    def test_no_face_found_means_the_picture_is_shown_whole(self):
        import numpy as np
        from clipper import movie_frame
        wide = [np.full((1080, 1920, 3), 90, np.uint8)] * 3            # nothing to recognise: masks, helmets, crowds
        self.assertFalse(movie_frame.full_bleed_fits(wide, 0.5))
        tall = [np.full((1920, 1080, 3), 90, np.uint8)]                 # already 9:16: nothing is cut
        self.assertTrue(movie_frame.full_bleed_fits(tall, 0.5))

    def test_a_face_outside_the_crop_means_the_picture_is_shown_whole(self):
        import numpy as np
        from clipper import movie_frame
        frames = [np.zeros((1080, 1920, 3), np.uint8)] * 2
        two_shot = [[(0.10, 0.20), (0.70, 0.80)]] * 2                     # two people far apart
        with mock.patch.object(movie_frame, "faces_in", return_value=two_shot):
            self.assertFalse(movie_frame.full_bleed_fits(frames, 0.15))
        one = [[(0.45, 0.55)]] * 2                                        # one face in the middle
        with mock.patch.object(movie_frame, "faces_in", return_value=one):
            self.assertTrue(movie_frame.full_bleed_fits(frames, 0.5))

    def test_the_whole_picture_layout_keeps_every_pixel_and_unique_labels(self):
        import numpy as np
        from clipper import movie_frame
        canvas = movie_frame.wide_still(np.full((1080, 1920, 3), 200, np.uint8))
        self.assertEqual(canvas.shape[:2], (2880, 1620))
        a, b = movie_frame.wide_filter(Path("x/news_video_1.mp4")), movie_frame.wide_filter(Path("x/news_video_2.mp4"))
        self.assertIn("scale=1080:-2", a)
        self.assertNotEqual(a.split("[")[1], b.split("[")[1])


class NoFilmTwice(unittest.TestCase):
    def test_a_story_subject_listed_second_still_counts(self):
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        past = [{"film": f, "angle": "talk_of_town", "url": "", "hook": "x", "created": now}
                for f in ("Avengers: Doomsday", "Thor: Love and Thunder")]
        self.assertIn("Avengers: Doomsday", movie.duplicate_of(past, ["Avengers: Doomsday"], "hype_watch", [], days=3))


class FootageFollowsTheScript(unittest.TestCase):
    def words(self):
        text = ("Four actors played this role . First Nicholas Hammond did it on TV in a cheap suit . Then Tobey "
                "Maguire swung in with a huge hit and a sequel . Andrew Garfield came next with a reboot that "
                "stopped early . Finally Tom Holland joined the big team and stayed for years and years now ...").split()
        return [[i * 0.5, i * 0.5 + 0.45, w] for i, w in enumerate(text)]

    def test_each_cut_shows_the_film_whose_actor_is_being_talked_about(self):
        d = draft("showdown", ["TV", "Raimi", "Amazing", "Homecoming"], "s")
        d.actors = ["Nicholas Hammond", "Tobey Maguire", "Andrew Garfield", "Tom Holland"]
        words = self.words()
        total = words[-1][1] + 0.03
        clips = [{"file": Path(f"c{f}{k}.mp4"), "film": f} for f in range(4) for k in range(4)]
        got = movie_batch.follow_script(d, words, total, clips, [], 12)
        self.assertEqual(len(got), 12)
        times = movie_batch.mention_times(words, d.actors)
        at = 0.0
        for item, length in zip(got, movie_batch.cut_lengths(words, total, 12)):
            middle = at + length / 2
            expected = max([i for i, t in enumerate(times) if t <= middle] or [0])
            self.assertEqual(item["film"], expected, (middle, times))
            at += length

    def test_the_actor_photo_shows_as_their_name_is_said_then_their_film(self):
        d = draft("showdown", ["TV", "Raimi", "Amazing", "Homecoming"], "s")
        d.actors = ["Nicholas Hammond", "Tobey Maguire", "Andrew Garfield", "Tom Holland"]
        words = self.words()
        total = words[-1][1] + 0.03
        clips = [{"file": Path(f"c{f}{k}.mp4"), "film": f, "kind": "clip"} for f in range(4) for k in range(4)]
        faces = {i: {"file": Path(f"p{i}.jpg"), "film": i, "kind": "portrait"} for i in range(4)}
        got = movie_batch.follow_script(d, words, total, clips, [], 12, faces)
        kinds = [(x["film"], x["kind"]) for x in got]
        for i in range(1, 4):                                   # each later actor: photo first, then their film
            at = kinds.index((i, "portrait"))
            self.assertTrue(all(f == i for f, _ in kinds[at:at + 2]), kinds)
            self.assertFalse(any(k == "portrait" for f, k in kinds[:at] if f == i))


    def test_without_every_actor_named_the_usual_order_is_kept(self):
        d = draft("showdown", ["A", "B"], "s")
        d.actors = ["Nobody Here", "Someone Else"]
        self.assertIsNone(movie_batch.follow_script(d, self.words(), 40.0, [{"file": Path("a.mp4"), "film": 0}], [], 1))

    def test_the_writer_must_name_one_actor_per_film_in_the_script(self):
        body = "Tobey Maguire swung first and Andrew Garfield followed."
        self.assertEqual(movie.showdown_actors({"actors": ["Tobey Maguire", "Andrew Garfield"]}, ["A", "B"], body),
                         ["Tobey Maguire", "Andrew Garfield"])
        with self.assertRaises(movie.MovieError):
            movie.showdown_actors({"actors": ["Tobey Maguire"]}, ["A", "B"], body)
        with self.assertRaises(movie.MovieError):
            movie.showdown_actors({"actors": ["Tobey Maguire", "Tom Holland"]}, ["A", "B"], body)


class ActorPhotos(unittest.TestCase):
    def test_a_second_mention_shows_a_different_photo_of_that_actor(self):
        words = [[i * 0.5, i * 0.5 + 0.45, w] for i, w in enumerate(
            ("Tobey Maguire went first with a huge hit . Andrew Garfield came next with a reboot that was short . "
             "Unlike Tobey , Andrew had a darker suit and a lot more jokes in every single fight scene ...").split())]
        d = draft("showdown", ["Raimi", "Amazing"], "s")
        d.actors = ["Tobey Maguire", "Andrew Garfield"]
        total = words[-1][1] + 0.03
        clips = [{"file": Path(f"c{f}{k}.mp4"), "film": f, "kind": "clip"} for f in range(2) for k in range(6)]
        photos = {i: [{"file": Path(f"p{i}{k}.jpg"), "film": i, "kind": "portrait"} for k in range(3)] for i in range(2)}
        got = movie_batch.follow_script(d, words, total, clips, [], 10, photos)
        shown = [x["file"].name for x in got if x["kind"] == "portrait"]
        self.assertIn("p00.jpg", shown)
        self.assertIn("p01.jpg", shown)                          # "Unlike Tobey": another photo of him
        self.assertEqual(len(shown), len(set(shown)))

    def test_a_photo_never_shows_before_the_actor_is_named(self):
        text = ("Tobey Maguire went first with a huge hit and a very famous upside down kiss in the rain that "
                "everyone still remembers today . Then Andrew Garfield came next with a reboot that was short").split()
        words = [[i * 0.5, i * 0.5 + 0.45, w] for i, w in enumerate(text)]
        d = draft("showdown", ["Raimi", "Amazing"], "s")
        d.actors = ["Tobey Maguire", "Andrew Garfield"]
        total = words[-1][1] + 0.03
        clips = [{"file": Path(f"c{f}{k}.mp4"), "film": f, "kind": "clip"} for f in range(2) for k in range(6)]
        photos = {i: [{"file": Path(f"p{i}{k}.jpg"), "film": i, "kind": "portrait"} for k in range(3)] for i in range(2)}
        n = 6
        got = movie_batch.follow_script(d, words, total, clips, [], n, photos)
        named = text.index("Andrew") * 0.5
        starts = [0.0]
        for length in movie_batch.cut_lengths(words, total, n)[:-1]:
            starts.append(starts[-1] + length)
        shown = [s for s, x in zip(starts, got) if x["kind"] == "portrait" and x["film"] == 1]
        self.assertEqual(len(shown), 1)
        self.assertGreaterEqual(shown[0], named - movie_batch.PHOTO_LEAD)

    def _portraits(self, recent_names):
        import tempfile
        import numpy as np
        cands = {0: [("A1.jpg", "u/A1"), ("A2.jpg", "u/A2")], 1: [("B1.jpg", "u/B1"), ("B2.jpg", "u/B2")]}
        img = np.zeros((800, 800, 3), dtype=np.uint8)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(movie_batch, "portrait_candidates", return_value=cands), \
                mock.patch("clipper.newsimage.download_retry", side_effect=lambda url, *a, **k: (url.encode(), "")), \
                mock.patch("clipper.newsimage.is_duplicate", side_effect=lambda a, b: a == b), \
                mock.patch("clipper.imagesearch.hash_of", side_effect=lambda p: p.read_bytes().decode()), \
                mock.patch("cv2.imread", return_value=img), \
                mock.patch.object(movie_batch.movie_frame, "opens_on_a_face", return_value=True), \
                mock.patch("time.sleep"):
            got = movie_batch.actor_portraits(mock.MagicMock(), ["Tobey Maguire", "Andrew Garfield"], Path(tmp),
                                              [f"u/{n}" for n in recent_names])
            return {i: sorted(x["credit"].rsplit(":", 1)[-1] for x in v) for i, v in got.items()}

    def test_recent_photos_are_skipped_when_fresh_ones_exist(self):
        got = self._portraits(["A1"])
        self.assertEqual(got[0], ["A2.jpg"])
        self.assertEqual(got[1], ["B1.jpg", "B2.jpg"])

    def test_an_actor_with_only_recent_photos_still_gets_one(self):
        got = self._portraits(["A1", "A2"])
        self.assertEqual(len(got[0]), 1)                         # a repeat beats an unnamed face
        self.assertEqual(got[1], ["B1.jpg", "B2.jpg"])

    def test_name_moments_count_a_full_name_once(self):
        words = [[0.0, 0.4, "Tobey"], [0.4, 0.8, "Maguire"], [5.0, 5.4, "Tobey"]]
        self.assertEqual(movie_batch.name_moments(words, ["Tobey Maguire"]), [(0.0, 0), (5.0, 0)])

    def test_photos_come_only_from_the_actors_own_commons_category(self):
        wiki = {"query": {"pages": {"1": {"title": "Tom Holland", "description": "British actor (born 1996)",
                                         "pageimage": "Lead.jpg", "pageprops": {"wikibase_item": "Q1"},
                                         "thumbnail": {"source": "https://upload.wikimedia.org/wikipedia/commons/a/Lead.jpg"}}}}}
        data = {"entities": {"Q1": {"claims": {"P373": [{"mainsnak": {"datavalue": {"value": "Tom Holland (actor)"}}}]}}}}
        files = {"query": {"pages": {"2": {"title": "File:Holland 2019.jpg",
                                           "imageinfo": [{"width": 1600, "height": 2000, "thumburl": "https://u/h.jpg"}]},
                                     "3": {"title": "File:Tiny.jpg", "imageinfo": [{"width": 200, "height": 300}]}}}}
        asked = []

        def api(cfg, base, query):
            asked.append(query.get("gcmtitle") or base)
            return wiki if "wikipedia" in base else data if "wikidata" in base else files
        with mock.patch.object(movie_batch, "_api", side_effect=api):
            got = movie_batch.portrait_candidates(mock.Mock(), ["Tom Holland"])
        self.assertEqual([n for n, _ in got[0]], ["Lead.jpg", "Holland 2019.jpg"])
        self.assertIn("Category:Tom Holland (actor)", asked)

    def test_a_namesake_who_is_not_an_actor_gets_no_photos(self):
        wiki = {"query": {"pages": {"1": {"title": "Tom Holland", "description": "British historian",
                                         "pageprops": {"wikibase_item": "Q2"}}}}}
        with mock.patch.object(movie_batch, "_api", return_value=wiki):
            self.assertEqual(movie_batch.portrait_candidates(mock.Mock(), ["Tom Holland"]), {0: []})


if __name__ == "__main__":
    unittest.main()
