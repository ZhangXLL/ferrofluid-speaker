# Include this explicit fragment from the isolated candidate Kconfig.projbuild.
config FERROFLUID_PLAYBACK_GROUP_ENABLED
    bool "I3 bounded media-only playback group candidate"
    depends on FERROFLUID_AI_DIALOG_ENABLED && FERROFLUID_TTS_ENABLED
    default n
