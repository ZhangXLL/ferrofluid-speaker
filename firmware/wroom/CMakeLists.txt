# The following lines of boilerplate have to be in your project's
# CMakeLists in this exact order for cmake to work correctly
cmake_minimum_required(VERSION 3.22)

# This project lives on D: while ESP-IDF is installed on C:. Register the
# example helper components directly so the component manager does not need
# to create a cross-drive relative path in dependencies.lock.
list(APPEND EXTRA_COMPONENT_DIRS
    "$ENV{IDF_PATH}/examples/bluetooth/bluedroid/classic_bt/common/bt_app_core_utils"
    "$ENV{IDF_PATH}/examples/bluetooth/bluedroid/classic_bt/common/bredr_app_common_utils"
    "$ENV{IDF_PATH}/examples/bluetooth/bluedroid/classic_bt/common/a2dp_utils/a2dp_sink_common_utils"
    "$ENV{IDF_PATH}/examples/bluetooth/bluedroid/classic_bt/common/a2dp_utils/a2dp_sink_ext_codec_utils"
)

if(NOT DEFINED PROJECT_VER)
    set(PROJECT_VER "0.13.3-ir16-dual-ready")
endif()
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
# "Trim" the build. Include the minimal set of components, main, and anything it depends on.
idf_build_set_property(MINIMAL_BUILD ON)
project(a2dp_sink_stream)
