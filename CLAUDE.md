# gameon-machine: movie-mode (CinemaSpark, @CinemaSparkTV)

Tool that turns movie news and film history into vertical Shorts. Run: `movie.bat [N|all|--bucket NAME|--dry-run]`.
Script and voice rules: `voice.md` (written for gaming; apply its style to film). Never upload: `autopost = false`,
a human reviews at `python -m clipper review` (http://127.0.0.1:8765).

## Non-negotiable
1. **Transformative only**: commentary, captions, reframing. Never raw footage unchanged. Source audio is stripped (`-an`).
2. **Credit line**: every export ends with `Sources & Credits:` naming outlet/channel and link. No line = invalid.
3. **Hard-skip** (log, do not edit/export): slurs/hate, harassment, gambling/betting promotion, minors in unsafe content,
   gore. Promo/deal rows and `HARD_SKIP` / `NEVER` (movie.py) filters must never be loosened.
4. **Profanity** masked in captions (`s***`).
5. **Output**: 1080x1920, under 58 s, hardware ffmpeg (qsv/nvenc) at below-normal priority, one render at a time
   (`max_renders = 1`). Scripts loop seamlessly into the silent Follow & Subscribe badge.
6. **Secrets**: never print `.env`; report only "set" / "not set".

## Pipeline (`movie.bat`)
`doctor` -> `runpod up` -> `movie-tts` (clipper/movie.py: radar, sources, duplicate guard, writer, voice) ->
`movie-batch` (clipper/movie_batch.py: clips, stills, vet, render) -> `runpod down` -> `movie-qa`.
- **Radar** `movie_trends.py`: Netflix, box office, Wikipedia views, TMDB, trailers, trade feeds; cached 3 h.
- **Buckets**: 30 in `config/movie_watchlist.json` (`BUCKET_NAMES` in movie.py), incl. `cinema_experiments`
  (ON-SET EXPERIMENTS) and the history buckets `score_sound`, `alternate_cut`, `casting_what_if`, `production_design`,
  `cult_comeback`, `filming_locations`, `quote_origins`, `budget_vs_gross`, `practical_stunts`, `franchise_order`,
  `film_connections`, `trailer_poster_breakdown`, `awards_trivia`, `cast_reunions` (own gates `GATES` / `SCRIPT_ANGLE`).
  Merged away: audience_split (into critic_consensus), aged_audit (into cult_comeback), box_office_news (into budget_vs_gross). Hooks: `data/hook_bank.json`. Router `llm.py`, chains set in `config.toml [llm]`:
  writer, research and vet are Claude only for now (Nemotron/Gemini/OpenRouter kept timing out or hit quota; the old chains are in a
  config.toml comment); pre-screen (only with `--note`) nemotron Nano -> gemini. An over-long closing line is trimmed to its last 12 words.
  A bucket with `"writer_provider": "claude"` (showdown, score_sound, post_credits, director_signature, quote_origins: they skip
  often on the small models) asks Claude first, then the chain above.
- **Candidate flow** (`movie.source_sets`): feed rows (incl. leak/set-scoop rows, flagged and boosted) -> radar films ->
  evergreen list -> bucket catalog when feeds are sparse or the bucket has `catalog_fallback: true` (critic_consensus,
  micro_essay, ending_explained, cult_comeback: live radar films first, own list after). `source_gap` runs
  BEFORE the TMDB/Wikidata lookups, then `movie_brief.plan` (role `research`: Claude for now; grounded search off,
  cached 12 h) makes a story plan the writer follows; then, with `[movie] visuals_first = true`, `movie_batch.prepare_visuals` gathers
  and frame-checks the film's clips and stills BEFORE any writer call (too little = skipped free, noted in `no_footage.json`; the
  result is kept in `data/movie_work/visuals/` and reused by the render); no traceable facts = no writer call; a rejection the source cannot fix (`SOURCE_BOUND`) or a repeated one ends the retries.
- **Batch**: 7 Shorts by default, a hard cap even across refills (`movie.bat`, `movie7.bat`); buckets rotate, pointer in
  `data/movie_rotation_state.json` (by name; `--bucket` / `--dry-run` do not move it). Review shows 4-5 Instagram and 4-5
  TikTok hashtags per Short with Copy buttons (`movie_hashtags.py`, stored in `analysis.json`).
- **Token guards**: a one-word writer skip ("no") is retried on the next model (`usable_reply`); a source the writer refused
  is remembered 24 h per bucket in `data/movie_work/skipped_sources.json` and not sent again, dry runs included
  (`[movie] skip_memory_hours`, 0 = off).
- **Writer budget**: `[movie] writer_attempts` (default 3 sources per slot; critic_consensus / talk_of_town 5), a repeat
  is skipped without re-asking. `film_repeat_days = 0` means no cross-angle ban; same film + same angle is still blocked
  unless the source article is new.
- **movie_qa.py**: warns only (ghost captions, dark opening, face under title, third-party logo); `movie_batch.check_short`
  checks size, decode, credit-line contract.
- **videosearch.py**: B-roll order: own `assets/movies`, verified/official YouTube channels (yt-dlp), Dailymotion
  accounts, Commons; muted, credited, deleted once cut.
- **RunPod**: EU-RO-1, volume `kvrb8z9iat` at `/workspace`; caps in `[runpod]` (90 min, $2). Voice falls back to
  edge-tts and render to local QSV when the pod is off.

## Engineering
Windows, Python 3.13 in `.venv`, `pathlib.Path` for paths, one config `config.toml`, one DB `data/clips.sqlite`, logs
`data/logs/clipper.log`. A failed film or clip is caught, logged, and the batch continues. Tests:
`.venv\Scripts\python.exe -m unittest discover -s tests -t .`. Check a render: contact sheet via `clipper.render._ffmpeg_out`, then look at it.
