@echo off
call "E:\vs2022\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 exit /b 1
cd /d "%~dp0.."
if not exist build-tts-test\host mkdir build-tts-test\host
cl /nologo /std:c11 /utf-8 /O2 /Itests/prompt_host /Icomponents/audio_volume /Icomponents/a2dp_sink_int_codec_utils /Icomponents/ferrofluid_tts_common tests/test_tts_audio.c components/ferrofluid_tts_common/tts_stream.c components/audio_volume/audio_volume.c /Fobuild-tts-test\host\ /Febuild-tts-test\host\test_tts_audio.exe
if errorlevel 1 exit /b 1
build-tts-test\host\test_tts_audio.exe
exit /b %errorlevel%
