cmake_minimum_required(VERSION 3.16)

set(EXTRA_COMPONENT_DIRS "managed_components")
if(NOT DEFINED PROJECT_VER)
    set(PROJECT_VER "0.16.43-network-device")
endif()
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
project(ferrofluid_speaker)
