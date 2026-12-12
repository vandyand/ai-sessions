"""Native clients that need provider-specific preparation and an owning launcher."""


def for_tool(tool):
    if tool == "opencode":
        from . import opencode_client

        return opencode_client
    return None
