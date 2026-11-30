"""The command line the GitHub Action runs: a JSON report of what would be generated, and optionally the missing files written."""
import argparse
import json
from pathlib import Path

from .generate import DJANGO, FASTAPI, GO, NODE, STATIC, detect_framework, entrypoint_for, generate_files
from .safe import write_missing_files


def report_for(directory: str, framework: str | None, write: bool) -> dict:
    """Return the report for one repository folder; a refusal has ok false and a reason and writes nothing."""
    report: dict = {"ok": False, "framework": framework, "entrypoint": None, "files": [], "written": []}
    source = Path(directory)
    try:
        if not source.is_dir():
            raise ValueError(f"The folder {directory} does not exist.")
        report["framework"] = framework = framework or detect_framework(source)
        files = generate_files(source, framework)
        report["entrypoint"] = entrypoint_for(source, report["framework"])
        report["files"] = list(files)
        if write:
            report["written"] = write_missing_files(source, files)
    except ValueError as error:
        report["reason"] = str(error)
        return report
    except OSError:
        report["reason"] = "A file in the repository could not be read or written. Check its permissions, or add your own Dockerfile."
        return report
    report["ok"] = True
    return report


def main(argv: list[str] | None = None) -> int:
    """Run the command line, print the JSON report and return 0, or 2 when the repository was refused."""
    parser = argparse.ArgumentParser(prog="pharos_gen", description="Generate the Dockerfile, Makefile and requirements.txt a repository lacks.")
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("generate", help="Report, and with --write create, the missing files.")
    generate.add_argument("directory")
    generate.add_argument("--write", action="store_true", help="Create the missing files (never overwrites or follows a link).")
    generate.add_argument("--framework", choices=[DJANGO, FASTAPI, GO, NODE, STATIC], help="Skip detection and use this framework.")
    arguments = parser.parse_args(argv)
    report = report_for(arguments.directory, arguments.framework, arguments.write)
    print(json.dumps(report))
    return 0 if report["ok"] else 2
