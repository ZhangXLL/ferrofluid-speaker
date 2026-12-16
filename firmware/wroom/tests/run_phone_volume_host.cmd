@echo off
call "E:\vs2022\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 exit /b 1
cd /d "%~dp0.."
if not exist build-phone-volume\host mkdir build-phone-volume\host
cl /nologo /std:c11 /utf-8 /O2 /Itests/prompt_host /Icomponents/audio_volume tests/test_phone_volume.c components/audio_volume/audio_volume.c /Fobuild-phone-volume\host\ /Febuild-phone-volume\host\test_phone_volume.exe
if errorlevel 1 exit /b 1
build-phone-volume\host\test_phone_volume.exe
exit /b %errorlevel%
