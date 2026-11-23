"""Compatibility entry point for OpenCode's Linux stdio transport."""
from app.services.engine_process_bridge import MAX_FRAME, ProcessBridge as EngineProcessBridge


class ProcessBridge(EngineProcessBridge):
    def __init__(self, command, *, callback=lambda *_: None, env=None):
        super().__init__(command, name="OpenCode", callback=callback, env=env)
