@echo off
call "E:\vs2022\VC\Auxiliary\Build\vcvars64.bat" >nul
if errorlevel 1 exit /b 1
cd /d "%~dp0.."
if not exist build-provisioning-test\host mkdir build-provisioning-test\host
cl /nologo /std:c11 /O2 /Itests/provision_host /Imain tests/test_wifi_credentials.c main/wifi_credentials.c /Fobuild-provisioning-test\host\ /Febuild-provisioning-test\host\test_wifi_credentials.exe
if errorlevel 1 exit /b 1
build-provisioning-test\host\test_wifi_credentials.exe
if errorlevel 1 exit /b 1
cl /nologo /std:c11 /O2 /Itests/provision_host /Imain tests/test_wifi_provision.c /Fobuild-provisioning-test\host\ /Febuild-provisioning-test\host\test_wifi_provision.exe
if errorlevel 1 exit /b 1
build-provisioning-test\host\test_wifi_provision.exe
if errorlevel 1 exit /b 1
cl /nologo /std:c11 /utf-8 /O2 /Imain tests/test_http_address.c /Fobuild-provisioning-test\host\ /Febuild-provisioning-test\host\test_http_address.exe
if errorlevel 1 exit /b 1
build-provisioning-test\host\test_http_address.exe
exit /b %errorlevel%
