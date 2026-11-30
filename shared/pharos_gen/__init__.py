"""Works out how to run a Django or FastAPI repository and writes the Dockerfile, Makefile and requirements it lacks."""
from .generate import detect_framework, entrypoint_for, generate_files
from .safe import GENERATED_NAMES, UnsafeSource, write_missing_files, write_new_file

__all__ = ["GENERATED_NAMES", "UnsafeSource", "detect_framework", "entrypoint_for", "generate_files", "write_missing_files", "write_new_file"]
