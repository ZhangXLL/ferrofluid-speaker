@echo off
call "E:\vs2022\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 exit /b 1
cd /d "%~dp0.."
if not exist build-prompt-test\host mkdir build-prompt-test\host
cl /nologo /std:c11 /utf-8 /O2 /Icomponents/a2dp_sink_int_codec_utils tests/test_prompt_pcm.c /Fobuild-prompt-test\host\ /Febuild-prompt-test\host\test_prompt_pcm.exe
if errorlevel 1 exit /b 1
build-prompt-test\host\test_prompt_pcm.exe
if errorlevel 1 exit /b 1
cl /nologo /std:c11 /utf-8 /O2 /Itests/prompt_host /Icomponents/audio_volume /Icomponents/a2dp_sink_int_codec_utils tests/test_prompt_audio.c components/audio_volume/audio_volume.c /Fobuild-prompt-test\host\ /Febuild-prompt-test\host\test_prompt_audio.exe
if errorlevel 1 exit /b 1
build-prompt-test\host\test_prompt_audio.exe
exit /b %errorlevel%
