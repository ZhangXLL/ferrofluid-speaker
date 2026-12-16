@echo off
call "E:\vs2022\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 exit /b 1
cd /d "%~dp0.."
if not exist build-audio-diag\host mkdir build-audio-diag\host
cl /nologo /std:c11 /utf-8 /O2 /Itests/prompt_host /Icomponents/audio_volume /Icomponents/a2dp_sink_int_codec_utils tests/test_audio_diag.c components/audio_volume/audio_volume.c /Fobuild-audio-diag\host\ /Febuild-audio-diag\host\test_audio_diag.exe
if errorlevel 1 exit /b 1
build-audio-diag\host\test_audio_diag.exe
exit /b %errorlevel%
