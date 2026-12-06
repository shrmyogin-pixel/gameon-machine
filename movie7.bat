@echo off
rem The everyday batch: 7 Shorts from the next 7 buckets in the rotation (it continues where the last run stopped;
rem the pointer is data\movie_rotation_state.json). Same options as movie.bat, e.g. movie7.bat --dry-run or --bucket NAME.
call "%~dp0movie.bat" 7 %*
exit /b %ERRORLEVEL%
