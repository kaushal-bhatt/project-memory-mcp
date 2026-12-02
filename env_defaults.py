"""
Portable defaults for PROJECT_ROOT and MEMORY_DATA_DIR.

Import this module BEFORE any other project module (they read these
environment variables at import time). Explicit environment variables always
win, so Docker and hand-written configs keep working unchanged.

Defaults:
  PROJECT_ROOT     -> current working directory (the project the MCP client
                      launched the server from)
  MEMORY_DATA_DIR  -> <PROJECT_ROOT>/.project-memory/data  (one index per project)
"""

import os

os.environ.setdefault("PROJECT_ROOT", os.getcwd())
os.environ.setdefault(
    "MEMORY_DATA_DIR",
    os.path.join(os.environ["PROJECT_ROOT"], ".project-memory", "data"),
)
