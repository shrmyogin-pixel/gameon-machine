@echo off
rem Kept under its old name: runs the full daily batch, now 10 buckets (same as movie10.bat).
call "%~dp0movie.bat" all %*
exit /b %ERRORLEVEL%
