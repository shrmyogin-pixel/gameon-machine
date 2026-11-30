@echo off
rem The full daily batch: one Short from each of the 9 movie buckets. Same options as movie.bat.
call "%~dp0movie.bat" 9 %*
exit /b %ERRORLEVEL%
