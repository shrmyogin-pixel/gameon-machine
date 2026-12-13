"""The extra movie sources: Dailymotion (studio accounts only), Internet Archive (free licence + year), Fandom and
Wikidata for the comic category, TMDB / Flickr (off without a key), and the new feeds. No network."""
from __future__ import annotations

import unittest
from unittest import mock

from clipper import movie, movie_media, movie_sources, videosearch


class Dailymotion(unittest.TestCase):
    def reply(self, *rows):
        return {"list": [{"id": f"x{i}", "title": t, "duration": 120, "owner.screenname": o, "url": f"https://dm/{i}",
                          "private": False, "explicit": False} for i, (t, o) in enumerate(rows)]}

    def test_only_a_studios_own_account_counts(self):
        studios = {videosearch.channel_key("Warner Bros. Pictures")}
        rows = self.reply(("Logan Official Trailer", "FilmAffinity"), ("Logan Official Trailer", "Warner Bros. Pictures"))
        with mock.patch.object(videosearch, "_json", return_value=rows):
            got = videosearch.dailymotion_sources("Logan", "movie", studios)
        self.assertEqual([g["url"] for g in got], ["https://dm/1"])
        self.assertIn("Dailymotion", got[0]["credit"])
        with mock.patch.object(videosearch, "_json", return_value=rows):
            self.assertEqual(videosearch.dailymotion_sources("Logan", "movie", set()), [])

    def test_a_failed_search_is_empty(self):
        with mock.patch.object(videosearch, "_json", side_effect=OSError("down")):
            self.assertEqual(videosearch.dailymotion_sources("Logan", "movie", {"x"}), [])


class Archive(unittest.TestCase):
    def search(self, *docs):
        return {"response": {"docs": list(docs)}}

    def test_needs_a_free_licence_and_the_films_year(self):
        free = {"identifier": "a", "title": "Nosferatu", "year": "1922", "licenseurl": "https://creativecommons.org/licenses/by/4.0/"}
        locked = {"identifier": "b", "title": "Nosferatu", "year": "1922", "licenseurl": "https://example.com/all-rights"}
        other = {"identifier": "c", "title": "Nosferatu", "year": "1979", "licenseurl": "https://creativecommons.org/licenses/by/4.0/"}
        meta = {"files": [{"name": "n.mp4", "size": "5000000"}]}
        with mock.patch.object(videosearch, "_json", side_effect=[self.search(free, locked, other), meta]):
            got = videosearch.archive_sources("Nosferatu", "1922")
        self.assertEqual(len(got), 1)
        self.assertIn("archive.org/download/a/n.mp4", got[0]["url"])
        self.assertIn("creativecommons.org", got[0]["credit"])

    def test_a_modern_or_unknown_year_finds_nothing(self):
        with mock.patch.object(videosearch, "_json") as call:
            self.assertEqual(videosearch.archive_sources("Heretic", ""), [])
        call.assert_not_called()


class ComicSources(unittest.TestCase):
    def test_fandom_page_and_wikidata_become_credited_rows(self):
        bucket = {"fandom": {"Logan (film)": ["marvel", "Old Man Logan (Storyline)"]}}
        film = movie.Source(1, "Wikipedia (CC BY-SA 4.0)", "Logan", "https://en.wikipedia.org/wiki/Logan", "x", None, "Logan", {})
        with mock.patch.object(movie_sources, "fandom_text", return_value=("Old Man Logan", "https://marvel.fandom.com/wiki/OML", "p " * 900)), \
                mock.patch.object(movie_sources, "wikidata_facts", return_value=("https://www.wikidata.org/wiki/Q1", "Logan (film); based on: X-Men")):
            rows = movie.more_comic_sources(bucket, "Logan (film)", film)
        self.assertEqual([r.id for r in rows], [3, 4])
        self.assertTrue(rows[0].title.startswith("THE COMIC"))
        self.assertIn("CC BY-SA 3.0", rows[0].outlet)
        self.assertEqual(rows[1].outlet, "Wikidata (CC0)")

    def test_a_stub_page_is_left_out(self):
        film = movie.Source(1, "Wikipedia (CC BY-SA 4.0)", "X", "u", "x", None, "X", {})
        with mock.patch.object(movie_sources, "fandom_text", return_value=("P", "u", "tiny")), \
                mock.patch.object(movie_sources, "wikidata_facts", return_value=("", "")):
            self.assertEqual(movie.more_comic_sources({"fandom": {"A": ["dc", "P"]}}, "A", film), [])

    def test_unreadable_sources_never_raise(self):
        with mock.patch.object(movie_sources, "_json", side_effect=OSError("down")):
            self.assertEqual(movie_sources.fandom_text("marvel", "x"), ("", "", ""))
            self.assertEqual(movie_sources.wikidata_facts("x"), ("", ""))


class KeyedSources(unittest.TestCase):
    def test_everything_is_off_without_a_key(self):
        with mock.patch.object(movie_media, "get_env_key", return_value=None), mock.patch.object(movie_media, "_get") as call:
            self.assertEqual(movie_media.trending_films(), [])
            self.assertEqual(movie_media.tmdb_hits("Logan"), [])
            self.assertEqual(movie_media.image_hits("Logan")("q"), [])
        call.assert_not_called()

    def test_flickr_photos_keep_their_credit_and_only_free_licences(self):
        reply = {"photos": {"photo": [
            {"id": "9", "owner": "o", "ownername": "Ann", "license": "4", "url_l": "https://f/y.jpg", "width_l": 1024, "height_l": 683},
            {"id": "8", "owner": "o", "ownername": "Bob", "license": "0", "url_l": "https://f/z.jpg", "width_l": 1024, "height_l": 683}]}}
        with mock.patch.object(movie_media, "get_env_key", return_value="k"), mock.patch.object(movie_media, "_get", return_value=reply):
            hits = movie_media.flickr_hits("Logan")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["credit"], "Photo: Ann / Flickr, CC BY 2.0, https://www.flickr.com/photos/o/9")

    def test_tmdb_stills_are_asked_once_per_film(self):
        with mock.patch.object(movie_media, "tmdb_hits", return_value=[{"url": "u"}]) as tmdb, \
                mock.patch.object(movie_media, "flickr_hits", return_value=[]):
            extra = movie_media.image_hits("Logan", "2017")
            self.assertEqual((len(extra("a")), len(extra("b"))), (1, 0))
        tmdb.assert_called_once()


class SafeStills(unittest.TestCase):
    def test_web_image_search_is_off_for_movies_and_commons_is_asked_every_time(self):
        from clipper import imagesearch
        import tempfile
        from pathlib import Path
        self.assertFalse(movie.load_watchlist()["settings"]["web_image_search"])
        with tempfile.TemporaryDirectory() as tmp,                 mock.patch.object(imagesearch, "search_ddgs") as web,                 mock.patch.object(imagesearch, "search_commons", return_value=[]) as commons:
            imagesearch.fetch_topic_images("Logan", Path(tmp), Path(tmp) / "c", 3, [], 1, suffixes=("a", "b", "c"), web=False)
        web.assert_not_called()
        self.assertEqual(commons.call_count, 3)


class Feeds(unittest.TestCase):
    def test_every_bucket_feed_is_listed_and_the_new_ones_are_in(self):
        wl = movie.load_watchlist()
        for bucket in wl["buckets"]:
            self.assertFalse(set(bucket.get("feeds") or []) - set(wl["feeds"]), bucket["name"])
        for name in ("The Wrap", "The Playlist", "CinemaBlend", "Pinkvilla", "Filmibeat", "PR Newswire Film", "Disney Company"):
            self.assertIn(name, wl["feeds"])


if __name__ == "__main__":
    unittest.main()


class OpenDailymotionAccounts(unittest.TestCase):
    def rows(self, *items):
        return {"list": [{"id": f"x{i}", "title": t, "duration": d, "owner.screenname": o, "url": f"https://dm/{i}",
                          "private": False, "explicit": False, "owner.verified": not o.startswith("Anon")}
                         for i, (t, o, d) in enumerate(items)]}

    def test_other_accounts_give_trailer_sized_promos_one_per_account(self):
        rows = self.rows(("Logan Official Trailer", "Acct A", 140), ("Logan Official Teaser", "Acct A", 90),
                         ("Logan Full Movie HD", "Acct B", 140), ("Logan official trailer download free", "Acct C", 100),
                         ("Logan Official Movie Clip", "Acct D", 600), ("Logan Official TV Spot", "Acct E", 30),
                         ("Logan Trailer", "Acct F", 100), ("Logan Official Trailer", "Anon G", 100))
        with mock.patch.object(videosearch, "_json", return_value=rows):
            got = videosearch.dailymotion_sources("Logan", "movie", set(), open_accounts=True)
            off = videosearch.dailymotion_sources("Logan", "movie", set())
        # A once and E; B (full movie), C (download), D (too long), F (not "official"), G (not verified) refused
        self.assertEqual(sorted(g["url"] for g in got), ["https://dm/0", "https://dm/5"])
        self.assertTrue(all(not g["studio"] and "belongs to its studio" in g["credit"] for g in got))
        self.assertEqual(off, [])
        with mock.patch.object(videosearch, "_json", return_value=rows):
            only_listed = videosearch.dailymotion_sources("Logan", "movie", set(), open_accounts=True, accounts={"acct e"})
        self.assertEqual([g["url"] for g in only_listed], ["https://dm/5"])         # only a listed account

    def test_a_studio_account_still_comes_first(self):
        rows = self.rows(("Logan Official Trailer", "Reuploader", 140), ("Logan Official Trailer", "20th Century Studios", 140))
        with mock.patch.object(videosearch, "_json", return_value=rows):
            got = videosearch.dailymotion_sources("Logan", "movie", {videosearch.channel_key("20th Century Studios")},
                                                  open_accounts=True)
        self.assertEqual([g["studio"] for g in got], [True, False])


class FilmVerification(unittest.TestCase):
    """clipper/movie_metadata.py and its use by movie.py. No network: the HTTP layer is replaced."""

    def client(self, tmp, replies):
        from pathlib import Path
        from clipper import movie_metadata
        c = movie_metadata.MovieMetadataClient(cache_path=Path(tmp) / "cache.json")
        c.tmdb_api_key = "k"
        c._http_json = lambda url, headers=None, retries=2: replies(url)
        return c

    def test_only_tmdb_and_wikidata_settings_are_read_from_env(self):
        import os, tempfile
        from pathlib import Path
        from clipper import movie_metadata
        with tempfile.TemporaryDirectory() as tmp:
            env = Path(tmp) / ".env"
            env.write_text("GROQ_API_KEY=secret1\nTMDB_API_KEY=tmdbkey\nRUNPOD_API_KEY=secret2\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TMDB_API_KEY", None)
                os.environ.pop("GROQ_API_KEY", None)
                movie_metadata.load_dotenv_if_present(env)
                self.assertEqual(os.environ.get("TMDB_API_KEY"), "tmdbkey")
                self.assertNotIn("GROQ_API_KEY", os.environ)
                os.environ.pop("TMDB_API_KEY", None)

    def test_a_different_title_is_not_accepted_as_the_film(self):
        import tempfile

        def replies(url):
            if "search/movie" in url:
                return {"results": [{"id": 7, "title": "Logan's Run"}]}
            if "/movie/7" in url:
                return {"id": 7, "title": "Logan's Run", "release_date": "1976-06-23", "credits": {}}
            return {}
        with tempfile.TemporaryDirectory() as tmp:
            facts = self.client(tmp, replies).verify_movie("Logan", 1976)
        self.assertFalse(facts["title_match"])
        with mock.patch("clipper.movie_metadata.shared_client") as shared:
            shared.return_value.verify_movie.return_value = facts
            self.assertEqual(movie.verify_film("Logan", "1976"), {})            # a wrong film's people never reach a script

    def test_the_same_title_from_another_year_is_a_conflict(self):
        import tempfile

        def replies(url):
            if "search/movie" in url:
                return {"results": [{"id": 9, "title": "Logan"}]}
            if "/movie/9" in url:
                return {"id": 9, "title": "Logan", "release_date": "2017-02-28",
                        "credits": {"crew": [{"job": "Director", "name": "James Mangold"}], "cast": [{"name": "Hugh Jackman"}]}}
            return {}
        with tempfile.TemporaryDirectory() as tmp:
            c = self.client(tmp, replies)
            self.assertTrue(c.verify_movie("Logan", 1950)["year_conflict"])
            ok = c.verify_movie("Logan", 2017)
        self.assertFalse(ok["year_conflict"])
        self.assertEqual((ok["directors"], ok["cast"], ok["sources"]), (["James Mangold"], ["Hugh Jackman"], ["TMDB"]))

    def test_a_missing_key_and_a_dead_network_give_no_facts_and_no_error(self):
        import tempfile
        from pathlib import Path
        from clipper import movie_metadata
        with tempfile.TemporaryDirectory() as tmp:
            c = movie_metadata.MovieMetadataClient(cache_path=Path(tmp) / "c.json")
            c.tmdb_api_key = c.tmdb_bearer_token = ""
            c._http_json = lambda *a, **k: None
            facts = c.verify_movie("Logan", 2017)
        self.assertEqual(facts["sources"], [])
        with mock.patch("clipper.movie_metadata.shared_client", side_effect=OSError("down")):
            self.assertEqual(movie.verify_film("Logan", "2017"), {})

    def test_verified_facts_become_credited_rows_that_never_make_a_repeat(self):
        facts = {"canonical_title": "Logan", "release_date": "2017-02-28", "directors": ["James Mangold"],
                 "cast": ["Hugh Jackman"], "tmdb_id": 263115, "wikidata_qid": "Q1", "sources": ["TMDB", "Wikidata (CC0)"]}
        rows = movie.verified_sources(facts, 2)
        self.assertEqual([(r.id, r.outlet) for r in rows], [(2, "TMDB"), (3, "Wikidata (CC0)")])
        self.assertIn("James Mangold", rows[0].text)
        self.assertEqual(movie.verified_sources({}, 2), [])
        past = [{"film": "Logan", "angle": "talk_of_town", "url": rows[0].link, "hook": ""}]
        fresh = ["https://deadline.com/new-story", *(r.link for r in rows)]
        self.assertEqual(movie.duplicate_of(past, ["Logan"], "talk_of_town", fresh), "")     # a new article is a new story
        self.assertEqual(movie.duplicate_of(past, ["Logan"], "talk_of_town", [r.link for r in rows])[:7], "already")
        credit = movie.credit_line(type("D", (), {"sources": rows})(), [])
        self.assertTrue(credit.startswith("Sources & Credits: TMDB, https://www.themoviedb.org/movie/263115"))
        self.assertIn("Wikidata (CC0), https://www.wikidata.org/wiki/Q1", credit)

    def test_upcoming_films_come_from_the_shared_client_most_popular_first(self):
        rows = [{"title": "A", "release_date": "2026-12-25", "popularity": 5}, {"title": "B", "release_date": "2026-12-18", "popularity": 90}]
        with mock.patch.object(movie_media, "tmdb_enabled", return_value=True), \
                mock.patch("clipper.movie_metadata.shared_client") as shared:
            shared.return_value.get_tmdb_upcoming.return_value = rows
            self.assertEqual(list(movie_media.upcoming_films()), ["B", "A"])
        with mock.patch.object(movie_media, "tmdb_enabled", return_value=False):
            self.assertEqual(movie_media.upcoming_films(), {})
