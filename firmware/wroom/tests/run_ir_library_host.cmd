@echo off
call "E:\vs2022\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 exit /b 1
cd /d "%~dp0.."
if not exist build-ir-library-host mkdir build-ir-library-host
cl /nologo /std:c11 /utf-8 /W4 /O2 /Itests/ir_host /Imain tests/test_ir_library.c main/ir_library.c main/ir_frame.c /Fobuild-ir-library-host\ /Febuild-ir-library-host\test_ir_library.exe
if errorlevel 1 exit /b 1
build-ir-library-host\test_ir_library.exe
if errorlevel 1 exit /b 1
cl /nologo /std:c11 /utf-8 /W4 /O2 /Itests/ir_host /Imain tests/test_ir_library_remote.c /Fobuild-ir-library-host\ /Febuild-ir-library-host\test_ir_library_remote.exe
if errorlevel 1 exit /b 1
build-ir-library-host\test_ir_library_remote.exe
if errorlevel 1 exit /b 1
cl /nologo /std:c11 /utf-8 /W4 /O2 /Itests/library_host /Itests/ir_host /Imain tests/test_ir_library_service.c main/ir_library.c main/ir_frame.c /Fobuild-ir-library-host\ /Febuild-ir-library-host\test_ir_library_service.exe
if errorlevel 1 exit /b 1
build-ir-library-host\test_ir_library_service.exe
if errorlevel 1 exit /b 1
cl /nologo /std:c11 /utf-8 /W4 /O2 /Itests/ir_host /Imain tests/test_ir_worker_library.c main/ir_frame.c main/ir_codes.c /Fobuild-ir-library-host\ /Febuild-ir-library-host\test_ir_worker_library.exe
if errorlevel 1 exit /b 1
build-ir-library-host\test_ir_worker_library.exe
exit /b %errorlevel%
