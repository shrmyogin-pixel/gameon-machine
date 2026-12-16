$jobs = @(
    @{
        slug = "dune-1-2-recap"
        badge = "TRAILER BREAKDOWN"
        script = "He drank lethal worm poison just to see every possible future. Paul Atreides lost his father, his house, and his homeworld in a single night. Surviving the desert meant becoming Muad'Dib, the prophecy the Bene Gesserit planted centuries ago. Then came the escalation—riding a massive sandworm, dueling Feyd-Rautha to the death, and seizing the Emperor's throne. Now the Great Houses refuse to bend the knee, sparking a holy war across the universe. And it all started the moment"
        sources = @(
            "https://www.youtube.com/watch?v=8g18jFHCLXk",
            "https://www.youtube.com/watch?v=U2Qp5pL3ovA",
            "https://www.themoviedb.org/movie/693134-dune-part-two/images/backdrops"
        )
    },
    @{
        slug = "dune-3-messiah-twist"
        badge = "CINEMA SPARK"
        script = "Dune Part Three turns the franchise's biggest hero into its deadliest villain. Twelve years after seizing the Golden Lion Throne, Paul Atreides' holy war has killed sixty-one billion people across the galaxy. Worse yet, Paul is trapped by his own prescience—every move he makes to stop the bloodshed only accelerates it. Inside his own palace, the Bene Gesserit, the Spacing Guild, and a resurrected Duncan Idaho ghola are closing in to assassinate him. That is the nightmare waiting when"
        sources = @(
            "https://www.youtube.com/watch?v=Way9Dexny3w",
            "https://www.youtube.com/watch?v=U2Qp5pL3ovA",
            "https://www.themoviedb.org/movie/1234821/images/backdrops"
        )
    },
    @{
        slug = "doomsday-rdj-doom-secret"
        badge = "MARVEL BREAKDOWN"
        script = "Doctor Doom isn't invading the Avengers—he's trying to save his universe. In Avengers: Doomsday, Robert Downey Jr.'s Victor von Doom realizes the multiverse is collapsing from incursions caused by Earth-616's heroes. Instead of conquering worlds, Doom hunts down anchor beings to stitch reality together under his iron rule. That puts him on a direct collision course with Sam Wilson's new Avengers, the Fantastic Four, and the X-Men. Nobody walks away unchanged once they realize"
        sources = @(
            "https://www.youtube.com/watch?v=hA6hldpSTF8",
            "https://www.themoviedb.org/movie/1003596-avengers-doomsday/images/backdrops"
        )
    },
    @{
        slug = "doomsday-steve-rogers-return"
        badge = "MARVEL THEORY"
        script = "Captain America caused the multiverse collapse in Avengers: Doomsday. When Steve Rogers stayed in the past at the end of Endgame, he didn't just live a quiet life—he fractured the sacred timeline. Now Doctor Doom is tracking the exact anomaly Steve created, forcing Chris Evans back into the fight against a villain wearing Tony Stark's face. Imagine Steve realizing his happiest ending doomed billions of lives. That is why every timeline breaks the second"
        sources = @(
            "https://www.youtube.com/watch?v=TcMBFSGVi1c",
            "https://www.themoviedb.org/movie/1003596-avengers-doomsday/images/backdrops"
        )
    },
    @{
        slug = "gxk-supernova-timeline"
        badge = "MONSTERVERSE RECAP"
        script = "Five MonsterVerse movies built up to a threat neither Titan can survive alone. It started when Godzilla woke up in 2014 to hunt the MUTOs, while Kong ruled Skull Island in secret. Then came King Ghidorah's alien storm, Mechagodzilla's betrayal in Hong Kong, and Skar King's subterranean ape army in Hollow Earth. Now Godzilla is supercharged with pink radiation and Kong wields the B.E.A.S.T. glove—just as a cosmic threat triggers Godzilla x Kong: Supernova. Everything in the MonsterVerse led straight to this moment because"
        sources = @(
            "https://www.youtube.com/watch?v=lV1OOlGwExM",
            "https://www.youtube.com/watch?v=odM92ap8_c0",
            "https://www.themoviedb.org/movie/823464-godzilla-x-kong-the-new-empire/images/backdrops"
        )
    },
    @{
        slug = "chris-evans-vs-doom-3-times"
        badge = "CINEMA SPARK"
        script = "Chris Evans has fought Doctor Doom in three movies as two completely different heroes. Back in 2005's Fantastic Four, Evans played cocky hothead Johnny Storm, trading fireballs with Julian McMahon's Doom. Two years later in Rise of the Silver Surfer, he absorbed the entire team's powers just to stop Doom from stealing the Surfer's board. Now in Avengers: Doomsday, Evans returns as Steve Rogers—facing Robert Downey Jr.'s Doctor Doom nineteen years later. Few actors in comic book history can claim that"
        sources = @(
            "https://www.youtube.com/watch?v=W8-9l2u8H1o",
            "https://www.youtube.com/watch?v=9d9d2y3z1lM",
            "https://www.themoviedb.org/movie/1003596-avengers-doomsday/images/backdrops"
        )
    }
)

# A job folder that already exists is left exactly as it is (it may hold edits, renders or a review status).
$root = Join-Path $PSScriptRoot "media_jobs"
$created = 0
$skipped = 0
foreach ($job in $jobs) {
    $folder = Join-Path $root $job.slug
    if (Test-Path -LiteralPath $folder) {
        Write-Host "skipped (already exists): $($job.slug)" -ForegroundColor Yellow
        $skipped++
        continue
    }
    New-Item -ItemType Directory -Force -Path (Join-Path $folder "assets") | Out-Null
    $job.script | Out-File -FilePath (Join-Path $folder "script.txt") -Encoding utf8
    $job | ConvertTo-Json -Depth 4 | Out-File -FilePath (Join-Path $folder "job.json") -Encoding utf8
    $created++
}
Write-Host "$created job folder(s) created, $skipped skipped, in $root" -ForegroundColor Green
