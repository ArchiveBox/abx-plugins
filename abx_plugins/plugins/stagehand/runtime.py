"""Official Stagehand module environment for browser clients."""


def browser_environment(binary):
    return {"ARCHIVEBOX_STAGEHAND_MODULE": str(binary.loaded_abspath)}
