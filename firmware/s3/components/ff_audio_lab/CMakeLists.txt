set(lab_sources)
if(CONFIG_FERROFLUID_AUDIO_LAB_OUTPUT)
    list(APPEND lab_sources "s3_output.cc" "core/pcm_pipeline.cc" "core/legacy_segment_output.cc")
endif()
idf_component_register(
    SRCS ${lab_sources}
    INCLUDE_DIRS "include"
    PRIV_REQUIRES esp_system heap freertos esp_timer ferrofluid_tts_common
)
if(CONFIG_FERROFLUID_AUDIO_LAB_OUTPUT)
    target_include_directories(${COMPONENT_LIB} PRIVATE "core" "../../main")
    target_compile_features(${COMPONENT_LIB} PRIVATE cxx_std_17)
    target_compile_options(${COMPONENT_LIB} PRIVATE -fstack-usage)
endif()
