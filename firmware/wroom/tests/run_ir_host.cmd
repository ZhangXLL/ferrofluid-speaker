@echo off
call "E:\vs2022\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 exit /b 1
cd /d "%~dp0.."
if not exist build-ir-test\host mkdir build-ir-test\host
cl /nologo /std:c11 /utf-8 /W4 /O2 /Itests/ir_host /Imain tests/test_ir.c main/ir_frame.c main/ir_codes.c /Fobuild-ir-test\host\ /Febuild-ir-test\host\test_ir.exe
if errorlevel 1 exit /b 1
build-ir-test\host\test_ir.exe
if errorlevel 1 exit /b 1
cl /nologo /std:c11 /utf-8 /W4 /O2 /Itests/ir_host /Imain tests/test_ir_remote.c /Fobuild-ir-test\host\ /Febuild-ir-test\host\test_ir_remote.exe
if errorlevel 1 exit /b 1
build-ir-test\host\test_ir_remote.exe
exit /b %errorlevel%
