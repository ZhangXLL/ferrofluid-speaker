@echo off
call "E:\vs2022\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 exit /b 1
cd /d "%~dp0.."
if not exist build-ir-library-host mkdir build-ir-library-host
cl /nologo /std:c11 /utf-8 /W4 /O2 /Imain tests/test_capacity.c main/ir_library.c main/ir_frame.c /Fobuild-ir-library-host\ /Febuild-ir-library-host\test_capacity.exe
if errorlevel 1 exit /b 1
copy /y tests\fixtures\legacy-bank*.bin build-ir-library-host\ >nul
if errorlevel 1 exit /b 1
pushd build-ir-library-host
test_capacity.exe
set "capacity_result=%errorlevel%"
popd
exit /b %capacity_result%
