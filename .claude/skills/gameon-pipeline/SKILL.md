---
name: gameon-pipeline
description: Locked rules for the Game On Shorts pipeline (1080x1920, h264_qsv, captions, yellow category pill, credits, autopost off, delete on Reject / Mark Uploaded). Use before changing rendering, captions, badges, images, hooks, story selection, export or review in this repo.
---

# Game On pipeline rules

These are fixed. Change one only when the user explicitly asks for that change; then update this file and
`tests/test_rules.py` in the same commit. Script and voice rules live in `voice.md`; safety rules in `CLAUDE.md`.

## Render
- Output is 1080x1920 (`render.W`, `render.H`), 30 fps, for every render and export.
- Encoder: Intel `h264_qsv` on this PC (first working entry of `[encoding] encoders`; `libx264` only if none work).
- Every FFmpeg process runs at below-normal priority (`[encoding] below_normal_priority = true`).
- `[render] max_renders = 1`, held across processes too (`render._machine_slot`).
- `[general] autopost = false`. Never add code that uploads or publishes.

## Look
- **Captions: layout as in `refs/no change.JPG` (colours changed on request). Do not restyle or move them.**
  Word-by-word, 2-3 words, Impact 100, white with the spoken word in golden yellow #FFD400 (green #3DFF6E for numbers and trigger words),
  black outline and shadow, no glow (hook: same white, gold, black), centred at y=1180; small `Source: <outlet>` line at y=1330.
  News captions spell the script's words; the transcription only times them (`news.spell_from_script`).
  Code: `render.pop_caption_events`, style `Cap` in `news_render.build_news_ass`.
- **Category pill: normal solid yellow fill, dark text.** Opaque box (ASS `BorderStyle 3`), fill `&H0000D4FF&`,
  text `&H00141414&`, no glow, no neon, no shadow. `refs/change 1.JPG` shows the old glowing pill: do not go back to it.
- Pill words (`buckets.badge_label`): `GTA 6`, `FREE GAME`, `PATCH UPDATE`, `WILD BUG`, `CREATOR NEWS`, `GAMING TECH`.
  A flagship story that is not about GTA shows `BIG GAME`; GTA Online and older GTA games show `GTA`.
- Game On watermark bottom-left, above the y=1450 safe zone.

## Pictures and hooks
- 8-10 real pictures per news Short (at least 5, else skip the story, unless it has 3 or more video clips). No placeholders or generated cards.
- Reject low-res (under 1000x560 either way up), blurry, odd-shaped and duplicate pictures (`newsimage.save_picture`).
- Pictures from an article page come only from the block holding the article's text, never from a link to another page
  or a related / popular / sign-up box (`newsimage._own_picture`). Web search skips websites' share cards
  (`imagesearch.is_share_card`).
- Never a picture from, or naming, a betting or casino business (`newsimage.GAMBLING_SOURCE`). A sponsor logo inside
  an ordinary photo is not detected: check pictures in review.
- Never a thumbnail of someone else's video or stream (`newsimage.is_video_thumbnail`).
- Never an outlet's own promo graphic (subscribe / follow / newsletter banners).
- A Short avoids pictures that Shorts of the last 48 hours showed, reusing one only to avoid having too few.
- A Short never shows video footage that Shorts of the last 48 hours showed (`[news] video_repeat_hours`,
  `videosearch.shown_before`): it takes other windows or sources, then pictures, and is skipped if still short.
- Hooks: curiosity gap or concrete stake, never the headline read back, no vague "Nobody expected this" teaser,
  and the first script sentence adds a new fact (`hookscore.py`, `news.validate_reply`).

## Stories
- Six buckets (`buckets.py`): flagship, freebie, update, glitch, creator, tech. At most 2 per bucket per run.
- Never gambling or betting, piracy, cheat tools or scams (`news.HARD_SKIP`), and the other hard skips in `CLAUDE.md`.
- Only facts the source supports; leaks are labelled as leaks.
- A story that cannot answer its own hook (the platform, name, price or date it teases is not in the source) is
  dropped before rendering (`answers_hook`).
- A game covered in the last 24 hours returns only for a first-hand announcement, never a report, claim or leak
  (`topics.is_new_announcement`).

## GTA-only mode
- `gta.bat` or `python -m clipper news --only-gta`: stories with GTA in the headline (`gta.py`), looking back
  `[news] gta_hours`, no trend Shorts. Same filters, look, queue and review as `news.bat`, which is unchanged.
- Several GTA Shorts are allowed when each covers a different angle.

## Creators-only mode
- `creators.bat` or `python -m clipper news --creators`: creator, streamer and esports headlines about any game
  (`creators.py`), looking back `[news] creators_hours`, no trend Shorts, every pill `CREATOR NEWS`.
- Never real people's arrests, allegations, abuse, deaths or private life. One Short per creator or event.
- `news.bat`, `export.bat` and the GTA-only filter are unaffected.

## Video clips (every command)
- `videosearch.py` gives each news Short as many clips as its length needs (at most 15): own recordings in `assets/gameplay/<game-slug>/`, then VERIFIED
  YouTube channels through `yt-dlp` (`[news] youtube`), Steam store trailers, Wikimedia Commons.
- **Official publisher footage only** (`[news] official_only = true`, the user's choice): YouTube video must come from a
  verified publisher or platform channel (`official_channels`, the game's own channel, or its Steam developer /
  publisher). Never outlets, creators or compilation channels, and no Wikimedia Commons video. Own recordings and Steam
  trailers stay. Pictures are not covered by this rule.
- Clips are 3-4 s of the liveliest moments (never the first 5 s or last 10 s), muted, reframed to 1080x1920 over a
  blurred fill. Stills stay 2-2.5 s with a Ken Burns move. No signing in, no age-restricted or live videos.
- Every video source is named on the `Sources & Credits:` line itself.
- Games the Steam store marks for gore or sexual content get no Steam trailers. Check all footage in review.
- `tech.bat` or `python -m clipper news --topic tech`: gaming tech headlines only, pill `GAMING TECH`.

## Watchlist, source check, QA and hook bank
- `config/watchlist.json` is read by news, GTA, creators and tech runs, never promo: yt-dlp metadata only, cached
  (`watchlist.py`). An outlier title is a signal, never a source: it only ranks and pairs stories the feeds report, and it
  is not shown to the writer. No sponsored, deal or affiliate items; credit links lose affiliate parameters.
- Its `badge_hint` values are not used: pill words stay the ones above.
- Source check before any voiceover, B-roll or render (`factcheck.py`): link and outlet, numbers and months found in the
  source, leaks and rumours labelled.
- Post-render QA (`qa.py`): 1080x1920, video decodes, `Sources & Credits:` present. Warnings show on the dashboard only.
- `data/hook_bank.json` (`hookbank.py`): use count at render; approval / rejection counts and a note from dashboard
  actions, once per clip. Reject / Mark Uploaded still delete the folder at once.

## Steam mature flag
- A news Short about a game Steam flags for gore or sexual content (descriptors 1-4) is NOT skipped (the user's choice):
  it renders as normal and the dashboard shows `MATURE / STEAM FLAG: GORE OR SEXUAL CONTENT` and asks again on Approve.
  Steam trailers stay excluded for descriptors 2-4. Games not on Steam are never tagged.

## Batch mode and dense Shorts
- `banger12.bat` (`news --all-niches --count 12 --min-videos 12 --min-photos 22 --no-promo`, `batch.py`): up to 12
  Shorts over every watchlist niche (eight, with free_games, secrets_glitches, game_updates), round-robin up to
  ceil(count / niches) each; a short niche's places pass to the others, one at a time, until the batch is full. GTA 6 never
  takes more than one above the first cap. No repeated story or game (GTA 6: angle), no repeated hook opening, one pattern at
  most twice. Never promo, deal or sponsored items; no trend Shorts.
- Dense Shorts (this mode, or `--min-videos` / `--min-photos`) need 10+ video cuts, or 20+ distinct pictures / clip
  frames; otherwise the story is skipped. The flags say how many to try for. Only here, cuts are shorter than the usual
  3-4 s / 2-2.5 s: video from 2.5 s, pictures from 1.2 s (the user asked for this density). Everything else is unchanged.

## Tech stories
- Video for a `tech` story must name the product in its title; a company or platform alone ("Lenovo") is not enough
  (`videosearch.product_words`). The picture search looks for the product too. No product footage = pictures.

## Promo mode
- `promo.bat` or `python -m clipper news --topic promo`: deals, discounts, bundles and gear spotlights, pill
  `GAME DEAL` or `TECH PICK` (same solid yellow).
- Isolated: promo Shorts are invisible to the other commands' repeat checks and daily quota, and never take a YouTube
  slot automatically. A promo run does avoid stories the other commands already made.
- No monetised links, codes or disclosures anywhere in the code or upload sheets.

## Credit and attribution
- Every export's description ends with a `Sources & Credits:` line naming the source and its link. No line, no export.
- Music is CC-BY: its attribution line goes into the description automatically and survives manual edits at export.

## Review
- **Reject** and **Mark Uploaded** delete the clip folder immediately (`lifecycle.discard`), after the story is
  recorded so it is never made again. Copies in `data/exports` are never touched.

## Movie mode (`movie.bat`, `movie10.bat`)
Movie Shorts only; every gaming rule above is unchanged.
- `movie.bat` = 3 Shorts, `movie.bat all` / `full` = 19, one per bucket (also `movie10.bat`, `movie9.bat`), `movie.bat N` (1-30), `--bucket NAME`, `--dry-run`.
  Order: doctor, `movie-tts` (every voiceover), `movie-batch` (renders, below-normal, one at a time), `movie-qa`.
- comic_vs_screen (user's request): a superhero film against its comics; only differences the source states, a
  verdict only as the source reports it; film footage only, no comic panels. `pairs` in the watchlist gives each film its
  comic storyline article, so both plots are sources and both are credited.
- Thirty buckets (`config/movie_watchlist.json`, `movie.BUCKET_NAMES`, in rotation order): talk_of_town, hype_watch,
  showdown, score_sound, budget_vs_gross (`BUDGET VS GROSS`), post_credits, director_signature, actor_spotlight,
  quote_origins, practical_stunts (`REAL STUNTS`), alternate_cut, true_story, fan_theories, announcements_roundup,
  casting_what_if, film_connections (`HIDDEN LINKS`), critic_consensus (now also the critics-vs-audience split), micro_essay,
  production_design, filming_locations, franchise_order (`WATCH ORDER`), global_cinema, cult_comeback (now also the
  re-evaluation angle), trailer_poster_breakdown (`TRAILER BREAKDOWN`), easter_eggs, awards_trivia, ending_explained,
  cinema_experiments, cast_reunions (`CAST REUNION`, careers only), comic_vs_screen. audience_split, aged_audit and
  box_office_news were merged into those. The history buckets have their own source gates (`movie.GATES`) and script
  checks (`movie.SCRIPT_ANGLE`). Before the writer, `movie_brief.plan` makes a cached story plan (facts traceable to the
  source, angle, hook ideas, 115-128 word target) with Gemini / Nemotron first; no usable plan means no writer call.
- A batch is 7 Shorts by default (`movie.bat`, `movie7.bat`). The buckets rotate: each run takes the next 7 after where
  the last one stopped (`data/movie_rotation_state.json`, kept by bucket name; `--bucket` and `--dry-run` leave it alone;
  `[movie] rotation = false` goes back to review-ranked order). Past the end of the list it wraps.
- Hashtags: each rendered movie Short stores 4-5 Instagram and 4-5 TikTok tags (`analysis.json` `social_hashtags`, built by
  `movie_hashtags.py` from the film, TMDB / Wikidata people, trend signals and the bucket, always ending `#CinemaSpark`,
  never `#fyp` and the like). The review page shows each list with a Copy button.
- Older rule, kept for `all`: every bucket once before any twice, cycling up to the count. A bucket with nothing left today is dropped
  for the run and the next bucket fills its place; a slot that renders nothing is refilled from another bucket
  (`movie_batch.refill`). With `[movie] rotation = false`, review decides the order: buckets whose Shorts were kept go first, rejected or failing ones
  later, new ones get a small bonus (`movie_learn.py`, summary in `data/movie_playbook.md`); each bucket's kept and
  rejected hooks reach the writer as data. `--bucket` keeps the given order.
- talk_of_town / hype_watch / actor_spotlight / fan_theories need a big franchise, star or director in the row
  (`settings.talk_entities`); a story several outlets run ranks higher (`movie_trends.coverage`). showdown (3-5 actors in
  one role), director_signature and true_story have their own article lists (`"evergreen"`), moved up when the subject is
  in today's headlines. Fan theories are told as theories and never name a user.
- showdown follows the script (`movie_batch.follow_script`, the user's request): the writer names one actor per film
  and says each name; every cut shows the film of the actor being talked about at that moment. Whenever an actor's
  name is said, that cut shows a photo of them - a different one each time, none shown in the last 48 h (reused only
  when the actor would otherwise get none) - then their film. A photo never starts more than 1 s before the name is said. Photos come only from the actor's own Wikimedia Commons category (Wikidata P373) or their Wikipedia lead photo,
  only when the article describes an actor (never a namesake); every one is credited on the `Sources & Credits:` line.
  Wikimedia requests are paced and stop at the first 429. Red-carpet or agency photos from web search stay refused.
- cinema_experiments: one documented on-set experiment (real reaction, actor preparation, or practical illusion) the
  source itself describes (`movie.EXPERIMENTS`); never injury, real distress, mistreatment or animal harm, and risky
  preparation is never praised. Released films only. It is the one bucket with its own film list (`"evergreen"`),
  used after the trending films, because trending titles rarely document such stories yet.
- Under 58 s (`movie.MAX_SECONDS`), 1080x1920, same encoder, captions and yellow pill (pill words per bucket).
- Source video audio is always stripped; sound is the voiceover and the credited music bed.
- At least 10 visuals, every cut 2.5-4 s: muted clips first, stills filling the rest; otherwise the slot is skipped.
- Channel: CinemaSpark, `@CinemaSparkTV` (its own text watermark, `assets/cinemaspark.png`; follow line in the
  description; channel tags first); gaming Shorts keep the Game On mark.
- Ending (movie only): nothing spoken wraps the Short up. The narration's last sentence is a lead-in ending "..." on a
  connector word that runs into the opening hook when the Short repeats (`movie.LOOP_END`); sign-offs and any mention
  of following or subscribing are refused. At most 0.15 s of quiet at the end, no music fades. A silent animated
  Follow + Subscribe (`@CinemaSparkTV`) pill shows for the last 3 s (close-up faces are kept out of those shots) inside y 1150-1350; captions then sit at y 1040,
  above it. Gaming Shorts never get a call-to-action.
- Captions: no fade and no two lines at once.
- Frame check (`movie_vet.py`): before rendering, Claude looks at a numbered sheet of every candidate; watermarks, logo
  or title cards, posters, event photos, other productions and repeats of a shot already kept (stills are compared with the kept
  clips) are refused. If it cannot run, QA flags the Short.
  A film that shares its title also needs each video's description to name its year or people.
- Cuts land on phrase ends where one is near, still 2.5-4 s. `movie-qa` also flags frozen stretches, a wrong file
  format and a face behind the pill; `--frames` saves a contact sheet in `data/movie_work/qa/`.
- Similar channels (`competitor_intel.py`, `settings.competitors`): public titles and view counts only, saved to
  `data/competitor_benchmarks.json`; competitor activity adds at most 1 to buzz (still capped); only counts, never
  their titles, reach the writer. `python -m clipper competitors` lists candidates with ai and pre scores.
- A trending film may come back at once with different content (user's request; `film_repeat_days` 0). Never the same
  topic: the writer is given earlier hooks about the film (`movie.earlier_note`). Never the same scene: clips and
  stills shown in the last `scene_repeat_days` (14) are left out. Vague tease hooks are refused.
- A film with too few clean pictures is passed over for 24 h and the batch writes, voices and renders the next
  candidate, 3 films per slot at most (never in place of a `--film` chosen by hand, never for the roundup).
- Framing (`movie_frame.py`): full-bleed 9:16 (face in the upper middle, slow pan / zoom) ONLY when faces are found
  in most frames and all of them fit inside the crop (`full_bleed_fits`). Otherwise (masks, helmets, profiles, two-shots,
  wide action, no face) the whole picture is shown at full width, centred at y about 690, over a darkened blur of itself
  (`wide_filter`, `wide_still`): never half a character (the user's request). No letterbox bars. Title cards, tall
  posters, interviews and featurettes are rejected. Captions and pill do not move.
- Films come from the trend radar (`movie_trends.py`): Wikipedia page views, Netflix Top 10, US box office, trade
  and fan-outlet feeds, trailer view counts. No social networks (Reddit now needs a sign-in, so it is not read). `catalog_fallback` is false: nothing trending = slot skipped.
- Scores: AI = the writer's 0-10; pre-score = velocity 3 + recency 2.5 + buzz 2.5 + hook 2.
- Never repeat a source article or hook, or film + bucket without a new article (`movie.duplicate_of`; history table). Only
  `--film X --remake` overrides, by hand.
- Layout: hook title only while it is spoken (2-4 s), bottom edge y=1385 with no captions under it; captions y=1290; `Source:` bottom-left y=1448; CinemaSpark badge
  top-left; hard cuts; no black frames. Movie clips never take a gaming posting slot by themselves.
- Hooks: 5-9 words, casual-fan curiosity, twist or reaction in the first 2 s; encyclopedia openings are refused (`movie.DRY`).
- Footage: official studio / distributor channels in the movie watchlist, or own recordings in `assets/movies/`. A
  channel merely named like the film never counts. A film sharing its title ("X (2026 film)") needs pictures that
  name its year, studio or people. More footage (user's request, `movie_sources.py`, `movie_media.py`,
  `videosearch.py`): Dailymotion, studio accounts first, then (`dailymotion_any_account`, the user's choice) other
  accounts, ONLY those listed in `dailymotion_accounts` (established film outlets), titled "official" trailer / teaser /
  clip / TV spot under 5 min (never a film, recording or download), one video per account, at most 2 clips each and 4 per
  Short, flagged for review in QA, credited "as posted by" with the studio owning the footage; Internet Archive films with a public-domain / CC BY / CC BY-SA
  licence AND the film's year; Commons clips naming the year. Never IMDb or fan edits.
- Stills (user's request): `web_image_search` is false, so NO general web image search, no news-article pictures and
  no old web cache (`image_cache/movies_free*`): only Wikimedia Commons, TMDB, Flickr CC and frames of the clips.
  Set it true to bring the web search back.
- Extra pictures, only with a key in `.env` (never printed): `TMDB_API_KEY` (trending + film stills; the TMDB notice goes in
  the description), `FLICKR_API_KEY` (CC BY / BY-SA / CC0 / PD-mark photos, each with its own credit, never cached
  without it). Stills still go through the frame check.
- Facts only from RSS articles (news feeds, press wires, Disney press), English Wikipedia (credited, CC BY-SA 4.0),
  Wikidata (CC0) and, for comic_vs_screen, the Marvel / DC Database (Fandom, CC BY-SA 3.0, credited). Article text is
  read with trafilatura. Source check before voiceover.
  critic_consensus needs 10-20 critics named in the source (`min_critics`) and, when the source has an audience
  measure, contrasts it with the critics' score. A slot that cannot meet its rule is skipped, never padded.
- Each slot follows its own pattern from `data/hook_bank.json` (movie patterns are appended, nothing else is changed);
  no two hooks in a batch open the same way.
- `voices/my_voice.wav` (not in git) is cloned only when `[movie] voice_clone_command` is set (`config.toml` points
  it at the RunPod helper); with no engine or no running Pod, edge-tts at once.
- Footage and stills never from another entry of the franchise; no stock-agency previews; letterbox bars cropped.
- RunPod (`pod/README.md`) can make the voiceover and, with `[movie] render_on = "runpod"` (default `"local"`), run the
  final render with NVENC (`config.toml` has it on; the code's default stays local). No fresh worker heartbeat = local at once. Preparation, QA and review stay on this PC.
  The helper never creates, starts or stops a Pod.
- Mature footage (gore / sexual content) is tagged on the dashboard, not skipped. No promo, deals or affiliate links.
  `autopost = false`.
- Beat pacing (`clipper/movie_beats.py`, notes only): voice starts by 0.6 s, the opening cut holds at most 4 s, every cut
  1-4.6 s and most land on a spoken phrase end, no spoken outro (the Follow & Subscribe pill is silent, in the last 6 s),
  and at most 0.25 s of quiet after the last word so the end runs straight back into the start.
- Frame QA (`clipper/movie_qa.py`, part of the movie QA check; notes only): ghosted / overlapping captions (from
  `captions.ass`), a dark opening or dark run, a face under the hook title or a caption, and a fixed third-party logo in a
  free corner (top right, bottom right). Wrong-topic pictures are not judged from pixels (no big models on this 8 GB PC):
  that stays with `screen()` and the human look at the contact sheet.
- Voice pacing (`pacing.MOVIE_GAP`, movie only; news keeps 0.7 s -> 0.3 s): a pause over 0.45 s is cut to 0.24 s, and to
  0.36 s after a sentence end; cuts land only in gaps between words, never inside speech, and never below ~0.18 s.
- Caption lines for movie Shorts (`render._tidy_sizes`, 2-3 words): a line never ends on a filler word (the, of, with ...),
  never splits a name (two capitalised words in a row), and a lone word is a last resort. Other modes keep the even split.
  `movie_qa` warns when more than 2 captions still end on a filler word.
- Shorts playbook numbers the rules above are tested against: a new visual every ~3 s (cuts 2.5-4 s), the hook inside the
  first 1-3 s, completion and loop/replay matter most (a clean loop and no spoken outro), 15-60 s with peaks near 13 s and
  60 s. Frozen or dead stretches: `freezedetect` flags a still middle of 2 s or more.
- Routing order (declared in `clipper/movie_route.py`, logged at the start of every batch), each step with a safe local fallback: local cache (`data/image_cache`, `movie_work`) -> TMDB + Wikidata
  (CC0) entity checks -> web pictures / footage -> RunPod only for the voice clone and the NVENC render (`EU-RO-1`, network
  volume `kvrb8z9iat` mounted at `/workspace`, files under `/workspace/movie-voice`) -> this PC (QSV, edge-tts). Nothing
  heavy runs here: no browser UI and no local model beyond OpenCV's Haar cascade.

## Before committing
```
.venv\Scripts\python.exe -m unittest discover tests
.venv\Scripts\python.exe -m clipper doctor
```
Keep `.venv` to `requirements.txt`; add no tool or framework without being asked.
