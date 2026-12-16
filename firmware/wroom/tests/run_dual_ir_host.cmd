@echo off
call "%~dp0run_ir_host.cmd"
if errorlevel 1 exit /b 1
call "%~dp0run_ir_library_host.cmd"
if errorlevel 1 exit /b 1
call "E:\vs2022\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 exit /b 1
cd /d "%~dp0.."
cl /nologo /std:c11 /utf-8 /W4 /O2 /Itests/ir_host /Imain tests/test_dual_ir.c main/ir_frame.c main/ir_codes.c /Fobuild-ir-library-host\ /Febuild-ir-library-host\test_dual_ir.exe
if errorlevel 1 exit /b 1
build-ir-library-host\test_dual_ir.exe
exit /b %errorlevel%
