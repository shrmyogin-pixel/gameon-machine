@echo off
rem The full daily batch: one Short from each of the 18 movie buckets. Same options as movie.bat.
call "%~dp0movie.bat" all %*
exit /b %ERRORLEVEL%
