"""media-job: sentence splitting, cut planning, job.json and source handling, overlay placement, and the export
checks. No network, no ffmpeg renders, no edge-tts."""
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clipper import media_job
from clipper.media_job import (CAPTION_Y, CUT_MAX, CUT_MIN, FPS, Cut, JobError, Visual, load_job, plan_cuts, plan_frames,
                               split_sentences)


def video(name="01_trailer.mp4", dur=150.0):
    return Visual(Path(name), "video", dur)


def still(name="03_backdrop_1.jpg"):
    return Visual(Path(name), "still")


class Sentences(unittest.TestCase):
    def test_plain_sentences_split_on_end_marks(self):
        self.assertEqual(split_sentences("One thing. Another thing! A third? Last"),
                         ["One thing.", "Another thing!", "A third?", "Last"])

    def test_an_unfinished_last_sentence_is_kept(self):
        self.assertEqual(split_sentences("Done. And it all started the moment")[-1], "And it all started the moment")

    def test_initialisms_and_titles_do_not_split_a_sentence(self):
        text = "Kong wields the B.E.A.S.T. glove today. Robert Downey Jr. returns as Doom."
        self.assertEqual(split_sentences(text),
                         ["Kong wields the B.E.A.S.T. glove today.", "Robert Downey Jr. returns as Doom."])

    def test_a_possessive_after_an_abbreviation_is_not_a_boundary(self):
        text = "Robert Downey Jr.'s Doom arrives. Nobody is safe."
        self.assertEqual(len(split_sentences(text)), 2)

    def test_blank_input_gives_nothing(self):
        self.assertEqual(split_sentences("   "), [])


class CutPlan(unittest.TestCase):
    def test_every_cut_is_between_2_5_and_3_5_seconds(self):
        for seconds in (12.0, 20.0, 24.2, 26.3, 30.2, 41.7, 56.0):
            frames = plan_frames(seconds)
            self.assertEqual(sum(frames), round(seconds * FPS), seconds)
            for f in frames:
                self.assertTrue(CUT_MIN * FPS <= f <= CUT_MAX * FPS, (seconds, f))

    def test_frames_are_shared_out_evenly(self):
        frames = plan_frames(26.328)
        self.assertLessEqual(max(frames) - min(frames), 1)

    def test_plan_has_one_cut_per_frame_slot_for_every_mix_of_sources(self):
        frames = plan_frames(26.3)
        mixes = {
            "trailers and stills": [video("01_a.mp4"), video("02_b.mp4"), *[still(f"03_backdrop_{i}.jpg") for i in range(6)]],
            "stills only": [still(f"02_backdrop_{i}.jpg") for i in range(2)],
            "one trailer only": [video()],
            "one trailer and one still": [video(), still()],
        }
        for name, visuals in mixes.items():
            cuts = plan_cuts(visuals, frames, seed=3)
            self.assertEqual([c.frames for c in cuts], frames, name)

    def test_trailers_carry_most_of_the_cuts(self):
        visuals = [video("01_a.mp4"), video("02_b.mp4"), *[still(f"03_backdrop_{i}.jpg") for i in range(6)]]
        cuts = plan_cuts(visuals, plan_frames(26.3), seed=1)
        videos = sum(c.visual.kind == "video" for c in cuts)
        self.assertGreater(videos, len(cuts) - videos)

    def test_one_trailer_hands_half_the_cuts_to_stills(self):
        visuals = [video(), *[still(f"02_backdrop_{i}.jpg") for i in range(8)]]
        cuts = plan_cuts(visuals, plan_frames(28.7), seed=1)
        stills = sum(c.visual.kind == "still" for c in cuts)
        self.assertGreaterEqual(stills, len(cuts) // 2 - 1)

    def test_the_same_source_never_plays_twice_in_a_row_when_there_are_several(self):
        visuals = [video("01_a.mp4"), video("02_b.mp4"), *[still(f"03_backdrop_{i}.jpg") for i in range(6)]]
        cuts = plan_cuts(visuals, plan_frames(26.3), seed=1)
        tail = [c.visual.path.name for c in cuts]
        for a, b in zip(tail, tail[1:6]):
            self.assertNotEqual(a, b)

    def test_stills_from_different_films_alternate(self):
        visuals = [video(), *[still(f"02_backdrop_{i}.jpg") for i in range(1, 5)],
                   *[still(f"03_backdrop_{i}.jpg") for i in range(1, 5)]]
        cuts = plan_cuts(visuals, plan_frames(28.7), seed=1)
        names = [c.visual.path.name[:2] for c in cuts if c.visual.kind == "still"]
        self.assertIn("02", names)
        self.assertIn("03", names)
        self.assertAlmostEqual(names.count("02"), names.count("03"), delta=1)

    def test_trailer_cuts_stay_inside_the_footage_and_away_from_the_logos(self):
        v = video(dur=150.0)
        cuts = [c for c in plan_cuts([v], plan_frames(28.0), seed=1) if c.visual.kind == "video"]
        length = max(c.frames for c in cuts) / FPS
        for c in cuts:
            self.assertGreaterEqual(c.start, 5.0)                       # past the studio logos
            self.assertLessEqual(c.start + length, v.dur - 6.0 + 0.01)  # before the end cards
        self.assertEqual(len({c.start for c in cuts}), len(cuts))       # no two cuts from the same spot

    def test_a_short_clip_is_used_from_its_start(self):
        v = video(dur=12.0)
        cuts = plan_cuts([v], plan_frames(9.0), seed=1)
        self.assertTrue(all(c.start >= 0 for c in cuts))
        self.assertTrue(all(c.start + c.frames / FPS <= v.dur for c in cuts))

    def test_a_still_never_repeats_a_motion_in_a_row(self):
        cuts = [c for c in plan_cuts([still()], plan_frames(12.0), seed=2)]
        motions = [c.motion for c in cuts]
        self.assertEqual(len(set(motions)), len(motions))

    def test_no_footage_at_all_is_an_error(self):
        with self.assertRaises(JobError):
            plan_cuts([], plan_frames(20.0), seed=1)


class JobFile(unittest.TestCase):
    def folder(self, data, bom=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        text = json.dumps(data)
        (Path(tmp.name) / "job.json").write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
        return Path(tmp.name)

    def test_job_json_written_by_windows_powershell_with_a_bom_loads(self):
        job = load_job(self.folder({"slug": "s", "badge": "B", "script": "One  two\nthree", "sources": ["u"]}))
        self.assertEqual(job["script"], "One two three")
        self.assertEqual(job["sources"], ["u"])

    def test_missing_fields_are_named(self):
        for missing in ("slug", "badge", "script"):
            data = {"slug": "s", "badge": "B", "script": "x"}
            data[missing] = " "
            with self.assertRaisesRegex(JobError, missing):
                load_job(self.folder(data))

    def test_no_sources_is_allowed_when_assets_are_already_there(self):
        self.assertEqual(load_job(self.folder({"slug": "s", "badge": "B", "script": "x"}))["sources"], [])

    def test_unreadable_job_file_is_a_job_error(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(JobError):
            load_job(Path(tmp))


class Sources(unittest.TestCase):
    def test_a_failing_source_is_skipped_and_the_others_still_run(self):
        calls = []

        def youtube(url, assets, number):
            calls.append(("yt", number))
            raise JobError("unavailable")

        def tmdb(url, assets, number, ledger=None):
            calls.append(("tmdb", number))
            return 3

        job = {"slug": "s", "sources": ["https://www.youtube.com/watch?v=x", "https://youtu.be/y",
                                         "https://www.themoviedb.org/movie/1-a/images/backdrops",
                                         "https://example.com/other"]}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(media_job, "_fetch_youtube", youtube), \
                mock.patch.object(media_job, "_fetch_tmdb", tmdb):
            media_job.gather_assets(job, Path(tmp) / "assets")
        self.assertEqual(calls, [("yt", 1), ("yt", 2), ("tmdb", 3), ("yt", 4)])      # an article page is tried with yt-dlp, and skipped when it fails

    def test_a_source_that_already_has_files_is_not_fetched_again(self):
        job = {"slug": "s", "sources": ["https://www.youtube.com/watch?v=x"]}
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets"
            assets.mkdir()
            (assets / "01_trailer.mp4").write_bytes(b"x" * 30_000)
            with mock.patch.object(media_job, "_fetch_youtube") as fetch:
                media_job.gather_assets(job, assets)
            fetch.assert_not_called()

    def test_a_leftover_part_file_does_not_count_as_a_download(self):
        job = {"slug": "s", "sources": ["https://www.youtube.com/watch?v=x"]}
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / "assets"
            assets.mkdir()
            (assets / "01_trailer.mp4.part").write_bytes(b"x" * 30_000)
            with mock.patch.object(media_job, "_fetch_youtube") as fetch:
                media_job.gather_assets(job, assets)
            fetch.assert_called_once()

    def backdrops(self, url, rows, key="set"):
        from clipper import movie_media
        with mock.patch.object(media_job, "get_env_key", return_value=key), \
                mock.patch.object(movie_media, "_tmdb", return_value={"backdrops": rows}):
            return media_job._tmdb_backdrops(url)

    def rows(self, n):
        # vote order is the reverse of the file order, so a wrong sort shows up
        return [{"file_path": f"/f{i}.jpg", "width": 3000 if i % 2 == 0 else 1280, "vote_average": float(i)}
                for i in range(n)]

    def test_default_takes_the_top_voted_full_size_backdrops(self):
        links = self.backdrops("https://www.themoviedb.org/movie/9738-x/images/backdrops", self.rows(30))
        self.assertTrue(links[0].endswith("/f28.jpg"))                # highest vote with width >= 1920
        self.assertLessEqual(len(links), 8)
        self.assertTrue(all(int(link.rsplit("/f", 1)[1][:-4]) % 2 == 0 for link in links))

    def test_pick_takes_exactly_those_positions_of_the_vote_sorted_list_in_order(self):
        links = self.backdrops("https://www.themoviedb.org/movie/9738-x/images/backdrops#pick=2,0,5", self.rows(10))
        self.assertEqual([link.rsplit("/", 1)[1] for link in links], ["f7.jpg", "f9.jpg", "f4.jpg"])

    def test_pick_ignores_positions_past_the_end(self):
        links = self.backdrops("https://www.themoviedb.org/movie/1-x/images/backdrops#pick=1,99", self.rows(4))
        self.assertEqual(len(links), 1)

    def test_a_url_without_a_film_id_has_no_backdrops(self):
        self.assertEqual(media_job._tmdb_backdrops("https://www.themoviedb.org/person/5"), [])


class Overlays(unittest.TestCase):
    words = [[0.0, 0.3, "He"], [0.3, 0.7, "drank"], [0.7, 1.2, "poison"], [1.3, 1.8, "Now"], [1.8, 2.4, "this."]]
    cfg = SimpleNamespace(raw={"movie": {"channel_handle": "@Handle"}})

    def build(self, subscribe, total=30.0):
        return media_job.build_ass(self.cfg, "Trailer Breakdown", self.words, total, subscribe)

    def test_captions_are_centred_at_58_percent_of_the_height(self):
        self.assertEqual(CAPTION_Y, round(1920 * 0.58))
        self.assertIn(f"\\pos(540,{CAPTION_Y})", self.build(False))

    def test_the_badge_is_uppercase_and_below_the_status_bar(self):
        ass = self.build(False)
        self.assertIn("TRAILER BREAKDOWN", ass)
        self.assertIn(f"\\an8\\pos(540,{media_job.BADGE_Y})", ass)
        self.assertGreaterEqual(media_job.BADGE_Y, 150)

    def test_the_clean_version_has_no_subscribe_pill_and_no_source_line(self):
        ass = self.build(False)
        for text in ("SUBSCRIBE", "@Handle", "Source", "SOURCE"):
            self.assertNotIn(text, ass)
        self.assertNotIn("Cta,", ass.split("[Events]")[1])

    def test_the_youtube_version_adds_the_pill_in_the_last_three_seconds(self):
        ass = self.build(True, total=30.0)
        self.assertIn("SUBSCRIBE", ass)
        self.assertIn("@Handle", ass)
        self.assertIn("Dialogue: 4,0:00:27.00", ass)                      # the pill pops in at total - 3 s
        self.assertNotIn("FOLLOW", ass)

    def test_the_pill_sits_below_the_captions(self):
        pill_top = media_job.CTA_PILL_Y - movie_cta_pill_h() // 2
        caption_bottom = CAPTION_Y + 100 * 1.25 * 1.1                      # a two-line caption at the Impact size
        self.assertGreater(pill_top, caption_bottom)
        self.assertLess(media_job.CTA_HANDLE_Y, 1450)                      # still inside the Shorts safe zone

    def test_a_profane_word_is_masked_in_the_captions(self):
        words = [[0.0, 0.4, "shit"], [0.4, 0.8, "happens"]]
        ass = media_job.build_ass(self.cfg, "B", words, 5.0, False)
        self.assertNotIn("SHIT", ass)

    def test_the_caption_style_uses_the_movie_fonts(self):
        self.assertIn("Style: Cap,Impact", self.build(False))

    def test_default_cta_position_is_unchanged_for_the_movie_flow(self):
        from clipper import movie_cta
        default = "\n".join(movie_cta.events(33.4, 36.3, "@H", "Arial"))
        self.assertIn("FOLLOW + SUBSCRIBE", default)
        self.assertIn(f"{movie_cta.PILL_Y}", default)


def movie_cta_pill_h():
    from clipper import movie_cta
    return movie_cta.PILL_H


class ExportChecks(unittest.TestCase):
    """verify(): a file is only valid when streams, size, pixel format, length, tags and sound all hold up."""

    def good(self, **over):
        info = {"streams": [
            {"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "width": 1080, "height": 1920,
             "sample_aspect_ratio": "1:1"},
            {"codec_type": "audio", "codec_name": "aac"}],
            "format": {"duration": "26.3", "tags": {"major_brand": "isom"}}}
        for key, value in over.items():
            if key == "video":
                info["streams"][0].update(value)
            elif key == "audio":
                info["streams"][1].update(value)
            elif key == "format":
                info["format"].update(value)
            elif key == "drop":
                info["streams"] = [s for s in info["streams"] if s["codec_type"] != value]
        return info

    def check(self, info, first_max="-3.0", mean="-20.0"):
        def ffmpeg(cfg, args, timeout=0):
            if "0.15" in args:
                return 0, f"max_volume: {first_max} dB"
            return 0, f"mean_volume: {mean} dB"

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.mp4"
            path.write_bytes(b"0" * 200_000)
            with mock.patch.object(media_job, "probe", return_value=info), \
                    mock.patch.object(media_job, "_ffmpeg_out", ffmpeg):
                return media_job.verify(None, path)

    def test_a_good_file_has_no_problems(self):
        self.assertEqual(self.check(self.good()), [])

    def test_a_missing_or_tiny_file_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(media_job.verify(None, Path(tmp) / "none.mp4"))
            tiny = Path(tmp) / "tiny.mp4"
            tiny.write_bytes(b"0" * 10)
            self.assertTrue(media_job.verify(None, tiny))

    def test_full_range_yuvj420p_is_rejected(self):
        self.assertTrue(any("yuvj420p" in p for p in self.check(self.good(video={"pix_fmt": "yuvj420p"}))))

    def test_wrong_size_codec_or_sar_is_rejected(self):
        self.assertTrue(self.check(self.good(video={"width": 1920, "height": 1080})))
        self.assertTrue(self.check(self.good(video={"codec_name": "hevc"})))
        self.assertTrue(self.check(self.good(video={"sample_aspect_ratio": "4:3"})))

    def test_missing_audio_or_a_wrong_audio_codec_is_rejected(self):
        self.assertIn("no audio stream", self.check(self.good(drop="audio")))
        self.assertTrue(self.check(self.good(audio={"codec_name": "mp3"})))

    def test_missing_video_is_rejected(self):
        self.assertIn("no video stream", self.check(self.good(drop="video")))

    def test_a_wrong_length_is_rejected(self):
        self.assertTrue(self.check(self.good(format={"duration": "58.4"})))
        self.assertTrue(self.check(self.good(format={"duration": "2.0"})))

    def test_leftover_metadata_is_rejected_but_container_brands_are_not(self):
        self.assertTrue(self.check(self.good(format={"tags": {"encoder": "Lavf", "title": "x"}})))
        self.assertEqual(self.check(self.good(format={"tags": {"major_brand": "isom", "minor_version": "512"}})), [])

    def test_a_silent_start_or_a_silent_file_is_rejected(self):
        self.assertTrue(any("first 0.15" in p for p in self.check(self.good(), first_max="-60.0")))
        self.assertTrue(any("silent" in p for p in self.check(self.good(), mean="-80.0")))


class JobResult(unittest.TestCase):
    def test_cuts_outside_the_cadence_fail_the_result(self):
        res = media_job.Result("s", True, {"reels_clean.mp4": "a", "shorts_yt.mp4": "b"}, [], {"cuts": [3.0, 4.2]})
        with mock.patch.object(media_job, "verify", return_value=[]):
            res = media_job.check_result(None, res)
        self.assertFalse(res.ok)
        self.assertTrue(any("outside" in p for p in res.problems))

    def test_both_exports_are_required(self):
        res = media_job.Result("s", True, {"reels_clean.mp4": "a"}, [], {"cuts": [3.0]})
        with mock.patch.object(media_job, "verify", return_value=[]):
            res = media_job.check_result(None, res)
        self.assertFalse(res.ok)
        self.assertTrue(any("shorts_yt.mp4 was not made" in p for p in res.problems))

    def test_a_clean_result_stays_ok(self):
        res = media_job.Result("s", True, {"reels_clean.mp4": "a", "shorts_yt.mp4": "b"}, [], {"cuts": [2.9, 3.0, 3.1]})
        with mock.patch.object(media_job, "verify", return_value=[]):
            self.assertTrue(media_job.check_result(None, res).ok)


class Metadata(unittest.TestCase):
    """Title, description, tags and hashtags in the review format; the description ends with the credit line."""
    cfg = SimpleNamespace(raw={})
    track = {"title": "T", "file": "t.mp3", "attribution": "Music: T by Kevin MacLeod, CC BY 4.0"}

    def job(self, **over):
        job = {"slug": "dune-1-2-recap", "badge": "TRAILER BREAKDOWN", "script": "He drank poison. Then he rose. And so on.",
               "sources": ["https://www.youtube.com/watch?v=abc&t=20s",
                           "https://www.themoviedb.org/movie/1-x/images/backdrops#pick=1,2",
                           "https://www.youtube.com/watch?v=unused"]}
        job.update(over)
        return job

    def plan(self):
        return {"cuts": [{"file": "01_trailer.mp4"}, {"file": "02_backdrop_1.jpg"}, {"file": "01_trailer.mp4"}]}

    def assets(self, tmp):
        assets = Path(tmp) / "assets"
        assets.mkdir()
        (assets / "01_trailer.credit.txt").write_text("Some Channel | A Trailer | https://y/abc", encoding="utf-8")
        return assets

    def pack(self, job=None, track="default"):
        with tempfile.TemporaryDirectory() as tmp:
            return media_job.build_upload_pack(self.cfg, job or self.job(), self.plan(),
                                               self.track if track == "default" else track, self.assets(tmp))

    def test_links_are_cleaned_for_the_credit_line(self):
        c = media_job.clean_source_link
        self.assertEqual(c("https://www.youtube.com/watch?v=abc&t=20s"), "https://www.youtube.com/watch?v=abc")
        self.assertEqual(c("https://youtu.be/abc?t=5"), "https://www.youtube.com/watch?v=abc")
        self.assertEqual(c("https://www.themoviedb.org/movie/9738-fantastic-four/images/backdrops#pick=16,18"),
                         "https://www.themoviedb.org/movie/9738-fantastic-four")

    def test_only_sources_the_cuts_use_are_credited(self):
        pack = self.pack()
        self.assertEqual([s["url"] for s in pack["sources"]],
                         ["https://www.youtube.com/watch?v=abc", "https://www.themoviedb.org/movie/1-x"])
        self.assertNotIn("unused", pack["credit_line"])

    def test_the_credit_line_names_the_channel_and_link_in_the_pipelines_format(self):
        self.assertEqual(self.pack()["credit_line"],
                         "Sources & Credits: Some Channel (YouTube), https://www.youtube.com/watch?v=abc; "
                         "TMDB, https://www.themoviedb.org/movie/1-x")

    def test_the_description_has_the_channel_line_footage_attribution_tmdb_notice_and_music(self):
        lines = self.pack(self.job(description="One line."))["description_body"].splitlines()
        self.assertEqual(lines[0], "One line.")
        self.assertTrue(lines[1].startswith("Follow and subscribe to CinemaSpark (@CinemaSparkTV)"))
        self.assertIn("official trailers by Some Channel via YouTube", lines[2])
        self.assertIn("film stills from TMDB", lines[2])
        self.assertIn("not endorsed or certified by TMDB", lines[3])
        self.assertEqual(lines[4], self.track["attribution"])

    def test_no_tmdb_notice_when_no_tmdb_still_is_used(self):
        job, plan = self.job(), {"cuts": [{"file": "01_trailer.mp4"}]}
        with tempfile.TemporaryDirectory() as tmp:
            pack = media_job.build_upload_pack(self.cfg, job, plan, None, self.assets(tmp))
        self.assertFalse(any("TMDB" in line for line in pack["description_body"].splitlines()))
        self.assertIsNone(pack["music"])

    def test_title_and_description_follow_the_review_limits(self):
        pack = self.pack(self.job(description="x " * 80))
        self.assertLessEqual(len(pack["description"]), 90)
        for title in ("short", "t" * 61):
            with self.assertRaises(JobError):
                self.pack(self.job(title=title))

    def test_a_missing_title_and_description_are_taken_from_the_script(self):
        pack = self.pack()
        self.assertEqual(pack["title"], "He drank poison")
        self.assertEqual(pack["description"], "Then he rose.")

    def test_tags_start_with_the_channels_and_stay_within_8_to_15(self):
        tags = self.pack(self.job(tags=["a one", "b two"]))["tags"]
        self.assertEqual(tags[:2], ["CinemaSpark", "CinemaSparkTV"])
        self.assertTrue(8 <= len(tags) <= 15)
        many = self.pack(self.job(tags=[f"tag {i}" for i in range(30)]))["tags"]
        self.assertEqual(len(many), 15)

    def test_social_hashtags_use_the_film_the_bucket_and_end_with_the_channel_tag(self):
        pack = self.pack(self.job(films=["Dune: Part Two"], bucket="trailer_poster_breakdown", actors=["Timothee Chalamet"]))
        for key in ("instagram_hashtags", "tiktok_hashtags"):
            tags = pack[key]
            self.assertTrue(4 <= len(tags) <= 5, tags)
            self.assertEqual(tags[-1], "#CinemaSpark")
            self.assertIn("#DunePartTwo", tags)
            self.assertFalse({"#fyp", "#viral", "#shorts"} & {t.lower() for t in tags})
        self.assertEqual(pack["hashtags"][0], "#CinemaSpark")
        self.assertLessEqual(len(pack["hashtags"]), 8)

    def test_the_bucket_comes_from_the_badge_unless_the_job_names_one(self):
        self.assertEqual(self.pack()["bucket"], "trailer_poster_breakdown")
        self.assertEqual(self.pack(self.job(badge="MARVEL THEORY"))["bucket"], "fan_theories")
        self.assertEqual(self.pack(self.job(bucket="hype_watch"))["bucket"], "hype_watch")
        self.assertEqual(self.pack(self.job(badge="SOMETHING NEW"))["bucket"], "talk_of_town")

    def test_a_job_whose_cuts_use_no_listed_source_cannot_be_documented(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(JobError):
            media_job.build_upload_pack(self.cfg, self.job(), {"cuts": []}, None, self.assets(tmp))

    def test_the_sheet_has_every_section_and_ends_its_description_with_the_credit(self):
        from clipper import export
        pack = self.pack(self.job(films=["Dune: Part Two"]))
        sheet = media_job.render_upload_sheet(pack, ["reels_clean.mp4", "shorts_yt.mp4"])
        for header in ("TITLE", "DESCRIPTION (paste as is", "HASHTAGS (YouTube", "TAGS (comma separated",
                       "INSTAGRAM HASHTAGS", "TIKTOK HASHTAGS"):
            self.assertIn(header, sheet)
        self.assertEqual(export.check_credit(export.sheet_description(sheet)), pack["credit_line"])
        self.assertIn(" ".join(pack["instagram_hashtags"]), sheet)
        self.assertIn(" ".join(pack["tiktok_hashtags"]), sheet)

    def folder(self, tmp, **job_over):
        folder = Path(tmp) / "job"
        (folder / "assets").mkdir(parents=True)
        self.assets_in(folder)
        job = self.job(**job_over)
        (folder / "job.json").write_text(json.dumps(job), encoding="utf-8")
        (folder / "plan.json").write_text(json.dumps(self.plan()), encoding="utf-8")
        for name in ("reels_clean.mp4", "shorts_yt.mp4"):
            (folder / name).write_bytes(b"video-" + name.encode())
        return folder

    def assets_in(self, folder):
        (folder / "assets" / "01_trailer.credit.txt").write_text("Some Channel | A Trailer | u", encoding="utf-8")

    def test_the_backfill_writes_both_files_and_never_touches_the_videos(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(media_job.music, "ensure_music", return_value=[
                {**self.track, "path": Path("t.mp3")}]):
            folder = self.folder(tmp)
            before = {n: (folder / n).read_bytes() for n in ("reels_clean.mp4", "shorts_yt.mp4")}
            stamps = {n: (folder / n).stat().st_mtime_ns for n in before}
            with mock.patch.object(media_job, "_ffmpeg") as ff, mock.patch.object(media_job, "_ffmpeg_out") as out, \
                    mock.patch.object(media_job, "run") as dl:
                media_job.backfill_metadata(self.cfg, folder)
            for fake in (ff, out, dl):
                fake.assert_not_called()                                       # no render, no download
            self.assertEqual({n: (folder / n).read_bytes() for n in before}, before)
            self.assertEqual({n: (folder / n).stat().st_mtime_ns for n in before}, stamps)
            pack = json.loads((folder / "upload_pack.json").read_text(encoding="utf-8"))
            sheet = (folder / "description.txt").read_text(encoding="utf-8")
        self.assertEqual(pack["description_full"].splitlines()[-1], pack["credit_line"])
        self.assertIn("Kevin MacLeod", pack["description_full"])
        self.assertIn("INSTAGRAM HASHTAGS", sheet)
        self.assertEqual(set(pack["files"]), {"reels_clean.mp4", "shorts_yt.mp4"})

    def test_the_backfill_reuses_the_music_track_recorded_in_the_plan(self):
        other = {"title": "Other", "file": "o.mp3", "attribution": "Music: Other"}
        tracks = [{**self.track, "path": Path("t.mp3")}, {**other, "path": Path("o.mp3")}]
        with mock.patch.object(media_job.music, "ensure_music", return_value=tracks):
            self.assertEqual(media_job.track_for(self.cfg, {"music": {"file": "o.mp3"}}, "slug")["file"], "o.mp3")
            picked = media_job.track_for(self.cfg, {}, "slug")                   # no record: the slug's own choice
            self.assertEqual(picked["file"], media_job.music.pick_track(tracks, "slug")["file"])

    def test_the_backfill_of_an_unrendered_job_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "job.json").write_text(json.dumps(self.job()), encoding="utf-8")
            with self.assertRaisesRegex(JobError, "plan.json"):
                media_job.backfill_metadata(self.cfg, folder)


if __name__ == "__main__":
    unittest.main()


class TmdbSearch(unittest.TestCase):
    def test_a_search_link_resolves_to_the_first_film(self):
        with mock.patch.object(media_job, "get_env_key", return_value="k"),                 mock.patch("clipper.movie_media._tmdb", return_value={"results": [{"id": 77}, {"id": 5}]}) as t:
            self.assertEqual(media_job._tmdb_search("https://www.themoviedb.org/search?query=The%20Odyssey%202026"), "77")
        self.assertEqual(t.call_args[0][1], {"query": "The Odyssey 2026"})

    def test_no_key_or_no_result_is_none(self):
        with mock.patch.object(media_job, "get_env_key", return_value=""):
            self.assertIsNone(media_job._tmdb_search("https://www.themoviedb.org/search?query=x"))
        with mock.patch.object(media_job, "get_env_key", return_value="k"),                 mock.patch("clipper.movie_media._tmdb", return_value={"results": []}):
            self.assertIsNone(media_job._tmdb_search("https://www.themoviedb.org/search?query=x"))

    def test_libx264_export_uses_the_requested_settings(self):
        args = media_job.export_args(Path("c.mp4"), Path("a.wav"), Path("c.ass"), 40.0, "libx264")
        i = args.index("-c:v")
        self.assertEqual(args[i + 1:i + 10], ["libx264", "-preset", "slow", "-crf", "18", "-maxrate", "10M", "-bufsize", "20M"])


class LoudnessTrim(unittest.TestCase):
    def test_gain_brings_the_mix_to_minus_14(self):
        self.assertEqual(media_job.trim_gain(-15.8), 1.8)
        self.assertEqual(media_job.trim_gain(-12.0), -2.0)

    def test_close_unmeasurable_or_wild_values_are_left_alone(self):
        self.assertEqual(media_job.trim_gain(-14.2), 0.0)
        self.assertEqual(media_job.trim_gain(None), 0.0)
        self.assertEqual(media_job.trim_gain(-70.0), 0.0)

    def test_gain_is_capped_at_6_db(self):
        self.assertEqual(media_job.trim_gain(-30.0), 6.0)


class BadgeRule(unittest.TestCase):
    TODAY = date(2026, 12, 13)

    def job(self, badge="TRAILER BREAKDOWN"):
        return {"badge": badge, "sources": []}

    def test_an_upcoming_film_keeps_the_badge(self):
        self.assertEqual(media_job.enforce_badge(self.job(), self.TODAY, [("Doomsday", "2026-12-18")]), ("TRAILER BREAKDOWN", ""))

    def test_released_today_or_earlier_loses_it(self):
        for released in ("2026-12-13", "2024-03-01"):
            badge, why = media_job.enforce_badge(self.job(), self.TODAY, [("Film", released)])
            self.assertEqual(badge, "CINEMA SPARK")
            self.assertIn("not after", why)

    def test_unknown_dates_cannot_prove_it(self):
        self.assertEqual(media_job.enforce_badge(self.job(), self.TODAY, [])[0], "CINEMA SPARK")
        self.assertEqual(media_job.enforce_badge(self.job(), self.TODAY, [("Film", "")])[0], "CINEMA SPARK")

    def test_one_released_film_among_upcoming_ones_is_enough_to_lose_it(self):
        rows = [("New", "2027-01-01"), ("Old", "2020-01-01")]
        self.assertEqual(media_job.enforce_badge(self.job(), self.TODAY, rows)[0], "CINEMA SPARK")

    def test_other_badges_are_not_touched(self):
        self.assertEqual(media_job.enforce_badge(self.job("CINEMA SPARK"), self.TODAY, []), ("CINEMA SPARK", ""))

    def test_category_is_the_bucket(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "job.json").write_text(json.dumps({"slug": "a", "badge": "X", "script": "Hi.",
                                                         "category": "trailer_breakdown"}), encoding="utf-8")
            self.assertEqual(media_job.load_job(Path(tmp))["bucket"], "trailer_poster_breakdown")


class BatchVariety(unittest.TestCase):
    def vis(self, name, kind, dur=0.0, source=""):
        return media_job.Visual(Path(name), kind, dur, None, "", source)

    def test_video_key_ignores_how_the_link_is_written(self):
        keys = {media_job.video_key(u) for u in ("https://www.youtube.com/watch?v=abc&t=20s", "https://youtu.be/abc",
                                                  "https://www.youtube.com/watch?v=abc")}
        self.assertEqual(keys, {"yt:abc"})

    def test_a_second_job_cuts_other_parts_of_the_same_trailer(self):
        ledger = media_job.BatchLedger()
        frames = [90] * 8
        v = self.vis("01_t.mp4", "video", 150.0, "https://youtu.be/abc")
        first = media_job.plan_cuts([v], frames, 1, ledger)
        second = media_job.plan_cuts([self.vis("01_t.mp4", "video", 150.0, "https://youtu.be/abc")], frames, 2, ledger)
        a = [(c.start, c.start + 3) for c in first]
        for c in second:
            self.assertEqual(sum(max(0, min(c.start + 3, y) - max(c.start, x)) for x, y in a), 0, c.start)

    def test_spots_do_not_overlap_each_other_within_a_job(self):
        ledger = media_job.BatchLedger()
        cuts = media_job.plan_cuts([self.vis("01_t.mp4", "video", 150.0, "https://youtu.be/abc")], [90] * 8, 1, ledger)
        starts = sorted(c.start for c in cuts)
        self.assertTrue(all(b - a >= 3 - 1e-6 for a, b in zip(starts, starts[1:])))

    def test_a_used_up_video_still_plans(self):
        ledger = media_job.BatchLedger()
        v = lambda: self.vis("01_t.mp4", "video", 30.0, "https://youtu.be/abc")
        for seed in range(3):
            self.assertEqual(len(media_job.plan_cuts([v()], [90] * 8, seed, ledger)), 8)

    def test_neighbouring_still_cuts_move_differently_and_use_all_eight(self):
        cuts = [media_job.Cut(self.vis("01_a.jpg", "still")) for _ in range(8)]
        media_job.assign_motions(cuts)
        moves = [c.motion for c in cuts]
        self.assertEqual(sorted(moves), list(range(8)))
        self.assertTrue(all(a != b for a, b in zip(moves, moves[1:])))

    def test_the_next_job_starts_its_rotation_elsewhere(self):
        ledger = media_job.BatchLedger()
        stills = [self.vis(f"01_{i}.jpg", "still") for i in range(6)]
        a = media_job.plan_cuts(stills, [90] * 6, 0, ledger)
        b = media_job.plan_cuts(stills, [90] * 6, 0, ledger)
        self.assertNotEqual([c.motion for c in a], [c.motion for c in b])

    def test_used_backdrops_go_last_and_a_taken_pick_is_replaced(self):
        rows = [{"file_path": f"/f{i}.jpg", "vote_average": 10 - i, "width": 2000} for i in range(6)]
        ledger = media_job.BatchLedger(stills={"f0.jpg", "f1.jpg"})
        with mock.patch.object(media_job, "get_env_key", return_value="k"), \
                mock.patch("clipper.movie_media._tmdb", return_value={"backdrops": rows}):
            plain = media_job._tmdb_backdrops("https://www.themoviedb.org/movie/5-x/images/backdrops", ledger)
            picked = media_job._tmdb_backdrops("https://www.themoviedb.org/movie/5-x/images/backdrops#pick=0,2", ledger)
        self.assertEqual([u.rsplit("/", 1)[-1] for u in plain][:4], ["f2.jpg", "f3.jpg", "f4.jpg", "f5.jpg"])
        self.assertEqual([u.rsplit("/", 1)[-1] for u in picked], ["f2.jpg", "f3.jpg"])
        self.assertTrue({2, 3} <= ledger.picks["5"])        # the positions that were really handed out are recorded


class ReuseDownload(unittest.TestCase):
    def test_a_refused_download_reuses_the_same_video_from_a_sibling_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a" / "assets").mkdir(parents=True)
            (root / "b" / "assets").mkdir(parents=True)
            (root / "a" / "job.json").write_text(json.dumps({"sources": ["https://www.youtube.com/watch?v=zzz&t=5s"]}), encoding="utf-8")
            (root / "a" / "assets" / "01_trailer.mp4").write_bytes(b"0" * 30000)
            (root / "a" / "assets" / "01_trailer.credit.txt").write_text("Studio | x", encoding="utf-8")
            (root / "b" / "job.json").write_text("{}", encoding="utf-8")
            self.assertTrue(media_job.reuse_downloaded("https://youtu.be/zzz", root / "b" / "assets", 2))
            self.assertTrue((root / "b" / "assets" / "02_trailer.mp4").is_file())
            self.assertTrue((root / "b" / "assets" / "02_trailer.credit.txt").is_file())
            self.assertFalse(media_job.reuse_downloaded("https://youtu.be/other", root / "b" / "assets", 3))


class OneRotation(unittest.TestCase):
    def test_jobs_of_a_batch_continue_the_same_rotation(self):
        ledger = media_job.BatchLedger()
        make = lambda: [media_job.Visual(Path(f"01_{i}.jpg"), "still", 0.0, None, "", "") for i in range(4)]
        a = media_job.plan_cuts(make(), [90] * 4, 7, ledger)
        b = media_job.plan_cuts(make(), [90] * 4, 7, ledger)
        seq = [c.motion for c in a + b]
        self.assertEqual(len(set(seq)), 8)                 # eight cuts over two jobs: eight different moves


class SourceVariety(unittest.TestCase):
    def test_sources_may_be_links_or_objects(self):
        urls, meta = media_job.normalize_sources([
            "https://youtu.be/a",
            {"url": "https://youtu.be/b", "kind": "TV Spot", "mirrors": ["https://example.com/b.mp4"], "start": 5, "end": "40"},
            {"url": "https://example.com/x", "kind": "weird", "mirrors": "https://m.example/x"},
            {"kind": "teaser"}, 7])
        self.assertEqual(urls[:3], ["https://youtu.be/a", "https://youtu.be/b", "https://example.com/x"])
        self.assertEqual(meta[0], {"kind": "", "mirrors": [], "start": None, "end": None})
        self.assertEqual(meta[1], {"kind": "tv_spot", "mirrors": ["https://example.com/b.mp4"], "start": 5.0, "end": 40.0})
        self.assertEqual(meta[2]["kind"], "")
        self.assertEqual(meta[2]["mirrors"], ["https://m.example/x"])
        self.assertEqual(len(urls), len(meta))

    def test_a_mirror_is_tried_when_the_first_link_fails(self):
        tried = []

        def fetch(url, assets, number, ledger):
            tried.append(url)
            if "bad" in url:
                raise JobError("nope")
        job = {"slug": "s", "sources": ["https://bad.example/1"], "source_meta": [{"mirrors": ["https://bad.example/2", "https://good.example/3"]}]}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(media_job, "_fetch_one", fetch):
            media_job.gather_assets(job, Path(tmp) / "a")
        self.assertEqual(tried, ["https://bad.example/1", "https://bad.example/2", "https://good.example/3"])

    def test_every_link_failing_is_skipped_not_fatal(self):
        job = {"slug": "s", "sources": ["https://bad.example/1"], "source_meta": [{"mirrors": ["https://bad.example/2"]}]}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(media_job, "_fetch_one", side_effect=JobError("no")):
            media_job.gather_assets(job, Path(tmp) / "a")

    def test_links_are_routed_by_what_they_are(self):
        with mock.patch.object(media_job, "_fetch_youtube") as yt, mock.patch.object(media_job, "_fetch_tmdb") as tm, \
                mock.patch.object(media_job, "_fetch_direct", return_value=False) as dr:
            media_job._fetch_one("https://www.themoviedb.org/movie/1", Path("a"), 1, None)
            media_job._fetch_one("https://youtu.be/x", Path("a"), 2, None)
            media_job._fetch_one("https://press.example/page", Path("a"), 3, None)      # not a file: yt-dlp tries the page
        self.assertEqual((tm.call_count, yt.call_count, dr.call_count), (1, 2, 1))
        with mock.patch.object(media_job, "_fetch_youtube") as yt, mock.patch.object(media_job, "_download", return_value=True) as dl, \
                tempfile.TemporaryDirectory() as tmp:
            media_job._fetch_one("https://cdn.example/poster.jpg", Path(tmp), 4, None)
            self.assertEqual(yt.call_count, 0)
            self.assertTrue(dl.called)
            self.assertTrue((Path(tmp) / "04_image.credit.txt").is_file())

    def test_a_span_limits_where_a_video_is_cut(self):
        v = Visual(Path("01_t.mp4"), "video", 200.0, None, "", "https://youtu.be/a", 1920, 1080, "trailer", (60.0, 90.0))
        cuts = plan_cuts([v], [90] * 8, 1)
        self.assertTrue(all(60 <= c.start <= 90 for c in cuts), [c.start for c in cuts])

    def test_the_kind_reaches_the_plan_and_the_credit_list(self):
        job = {"slug": "s", "sources": ["https://youtu.be/a"], "source_meta": [{"kind": "featurette"}]}
        with tempfile.TemporaryDirectory() as tmp:
            out = media_job.used_sources(job, {"cuts": [{"file": "01_trailer.mp4"}]}, Path(tmp))
        self.assertEqual(out[0]["kind"], "featurette")


class TmdbPools(unittest.TestCase):
    URL = "https://www.themoviedb.org/movie/5-x/images/backdrops"

    def rows(self, n, prefix, width, votes=10):
        return [{"file_path": f"/{prefix}{i}.jpg", "vote_average": votes - i, "width": width} for i in range(n)]

    def call(self, url, data, ledger=None):
        with mock.patch.object(media_job, "get_env_key", return_value="k"), mock.patch("clipper.movie_media._tmdb", return_value=data):
            return [u.rsplit("/", 1)[-1] for u in media_job._tmdb_backdrops(url, ledger)]

    def test_pool_all_adds_posters_after_the_backdrops(self):
        data = {"backdrops": self.rows(3, "b", 2000), "posters": self.rows(3, "p", 2000)}
        names = self.call(self.URL + "#pool=all&take=6", data)
        self.assertEqual(sorted(names[:6]), ["b0.jpg", "b1.jpg", "b2.jpg", "p0.jpg", "p1.jpg", "p2.jpg"])

    def test_pick_indexes_the_combined_list(self):
        data = {"backdrops": self.rows(3, "b", 2000), "posters": self.rows(3, "p", 2000)}
        self.assertEqual(self.call(self.URL + "#pick=4,0&pool=backdrops+posters", data), ["p1.jpg", "b0.jpg"])

    def test_smaller_backdrops_join_when_there_are_too_few_large_ones(self):
        data = {"backdrops": self.rows(2, "big", 2000) + self.rows(4, "mid", 1400), "posters": []}
        names = self.call(self.URL, data)
        self.assertTrue({"big0.jpg", "mid0.jpg"} <= set(names))

    def test_posters_are_a_last_resort_for_a_film_with_almost_no_backdrops(self):
        data = {"backdrops": self.rows(1, "b", 2000), "posters": self.rows(3, "p", 2000)}
        self.assertTrue(any(n.startswith("p") for n in self.call(self.URL, data)))

    def test_take_and_tv_links(self):
        data = {"backdrops": self.rows(12, "b", 2000)}
        with mock.patch.object(media_job, "_download", return_value=True) as dl, \
                mock.patch.object(media_job, "_tmdb_backdrops", return_value=[f"https://x/{i}.jpg" for i in range(12)]), \
                tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(media_job._fetch_tmdb(self.URL + "#take=9", Path(tmp), 3), 9)
        with mock.patch.object(media_job, "get_env_key", return_value="k"), mock.patch("clipper.movie_media._tmdb", return_value=data) as t:
            media_job._tmdb_backdrops("https://www.themoviedb.org/tv/77-show/images/backdrops")
        self.assertTrue(t.call_args[0][0].startswith("/tv/77/images"))

    def test_used_images_go_last_across_pools(self):
        data = {"backdrops": self.rows(4, "b", 2000), "posters": []}
        ledger = media_job.BatchLedger(stills={"b0.jpg", "b1.jpg"})
        names = self.call(self.URL + "#take=2", data, ledger)
        self.assertEqual(names[:2], ["b2.jpg", "b3.jpg"])


class BumperGuard(unittest.TestCase):
    def test_starts_move_off_logo_windows_and_stay_apart(self):
        v = Visual(Path("01_t.mp4"), "video", 120.0, None, "", "", 1920, 1080)
        bad = lambda start: 40 <= start <= 46                       # a title card around 40-46 s
        out = media_job.clean_starts([42.0, 43.0], 8, 110, 3.0, v, lambda vis, s, l: not bad(s) and not bad(s + l))
        self.assertTrue(all(not bad(s) and not bad(s + 3) for s in out), out)
        self.assertGreaterEqual(abs(out[0] - out[1]), 3.0)

    def test_no_clean_window_keeps_the_wanted_start(self):
        v = Visual(Path("01_t.mp4"), "video", 60.0, None, "", "", 1920, 1080)
        self.assertEqual(media_job.clean_starts([20.0], 8, 40, 3.0, v, lambda *a: False), [20.0])

    def test_plan_cuts_uses_the_guard_and_the_wider_edges(self):
        v = Visual(Path("01_t.mp4"), "video", 150.0, None, "", "https://youtu.be/a", 1920, 1080)
        seen = []
        cuts = plan_cuts([v], [90] * 6, 1, media_job.BatchLedger(), guard=lambda vis, s, l: seen.append(s) or True)
        self.assertTrue(seen)
        self.assertTrue(all(8 <= c.start <= 150 - 10 - 3 + 1e-6 for c in cuts), [c.start for c in cuts])
