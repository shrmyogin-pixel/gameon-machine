@echo off
rem Movie Shorts. movie.bat = 7 (the next 7 buckets in rotation, see data\movie_rotation_state.json), movie.bat all / full (one per bucket, 26), movie.bat N (1-30), --bucket NAME (no rotation), --dry-run
rem All voiceovers are made first, then rendered one at a time. Nothing is uploaded.
setlocal EnableExtensions DisableDelayedExpansion
cd /d "%~dp0" || exit /b 1
set PYTHONUTF8=1
set PYTHONUNBUFFERED=1

set "PYTHON_EXE=.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" set "PYTHON_EXE=python"
if defined MOVIE_PYTHON set "PYTHON_EXE=%MOVIE_PYTHON%"

set "VOICE_REF=voices\my_voice.wav"
set "HOOK_BANK=data\hook_bank.json"
set "WATCHLIST=config\movie_watchlist.json"
set "COUNT=7"
set "MAX_SECONDS=58"
set "EXTRA_ARGS="
set "DRY_RUN="

rem the first word may be the count; everything after it is passed on to movie-tts and movie-batch
set "FIRST=%~1"
if not defined FIRST goto :parse_args
if "%FIRST:~0,2%"=="--" goto :parse_args
set "COUNT=%FIRST%"
if /I "%FIRST%"=="all" set "COUNT=26"
if /I "%FIRST%"=="full" set "COUNT=26"
shift

:parse_args
if "%~1"=="" goto :args_done
if /I "%~1"=="--dry-run" set "DRY_RUN=1"
set EXTRA_ARGS=%EXTRA_ARGS% %1
shift
goto :parse_args
:args_done

echo %COUNT%| findstr /R /X "[1-9] [12][0-9] 30" >nul
if errorlevel 1 (
    echo [ERROR] The count must be 1-30, all or full.
    exit /b 2
)

echo ========================================================
echo GAMEON-MACHINE // MOVIE SHORTS
echo Batch count : %COUNT% ^(buckets cycled, failed ones refilled, one render at a time^)
echo Video       : 1080x1920, h264_qsv, under %MAX_SECONDS%s, source audio stripped
echo Autopost    : false ^(review at http://127.0.0.1:8765^)
echo ========================================================

if not exist "%WATCHLIST%" (
    echo [ERROR] Missing %WATCHLIST%.
    exit /b 2
)

echo [1/4] Preflight check...
"%PYTHON_EXE%" -m clipper doctor
if errorlevel 1 (
    echo [ERROR] Preflight check failed. Nothing was made.
    exit /b 3
)

if not defined DRY_RUN (
    echo [1b/4] Starting the RunPod worker for voice and render ^(ended automatically; capped in config.toml [runpod]^)...
    "%PYTHON_EXE%" -m clipper runpod up
)

echo [2/4] Scripts, source checks and voiceovers, one at a time...
"%PYTHON_EXE%" -m clipper movie-tts --count %COUNT% --voice-ref "%VOICE_REF%" --max-seconds %MAX_SECONDS% --hook-bank "%HOOK_BANK%" %EXTRA_ARGS%
if errorlevel 1 (
    echo [ERROR] No voiceover was made.
    if not defined DRY_RUN "%PYTHON_EXE%" -m clipper runpod down
    exit /b 4
)
if defined DRY_RUN (
    echo Dry run: nothing was rendered.
    exit /b 0
)

echo [3/4] Rendering at below-normal priority...
start "movie-render" /B /WAIT /BELOWNORMAL "%PYTHON_EXE%" -m clipper movie-batch --count %COUNT% --max-renders 1 --max-seconds %MAX_SECONDS% --mute-source --autopost-false --hook-bank "%HOOK_BANK%" %EXTRA_ARGS%
if errorlevel 1 (
    echo [ERROR] No Short was rendered.
    "%PYTHON_EXE%" -m clipper runpod down
    exit /b 5
)

echo Ending the RunPod worker...
"%PYTHON_EXE%" -m clipper runpod down

echo [4/4] Checking the batch...
"%PYTHON_EXE%" -m clipper movie-qa --latest %COUNT%
if errorlevel 1 echo [WARN] The check flagged something. Look at http://127.0.0.1:8765 before approving.

echo Done. Review with: python -m clipper review  ^(http://127.0.0.1:8765^). Nothing was uploaded.
exit /b 0
