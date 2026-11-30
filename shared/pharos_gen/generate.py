"""Works out how to run a Django, FastAPI, Go, Node or static-site repository and writes the Dockerfile, Makefile and requirements it lacks.

Reads the repository only through safe.py, which refuses links and special files. Never overwrites a file the
repository already has. Used unchanged by the GitHub Action.
"""
import json
import re
import tomllib
from pathlib import Path

from .safe import present, read_if_present

DJANGO = "django"
FASTAPI = "fastapi"
GO = "go"
NODE = "node"
STATIC = "static"
PYTHON_FRAMEWORKS = (DJANGO, FASTAPI)
SETTINGS_HINT = re.compile(r"""DJANGO_SETTINGS_MODULE["']\s*,\s*["']([\w.]+)["']""")
FASTAPI_OBJECT = re.compile(r"^(\w+)\s*(?::\s*[\w.\[\]]+\s*)?=\s*FastAPI\(", re.MULTILINE)
NAMES = {DJANGO: "Django", FASTAPI: "FastAPI", GO: "Go", NODE: "Node", STATIC: "static site"}
FASTAPI_FILES = ["main.py", "app.py", "app/main.py", "src/main.py", "api.py", "server.py"]
# module:variable, the only form that is safe to put inside the generated start command.
ENTRY_FORM = re.compile(r"[A-Za-z0-9_.]+:[A-Za-z0-9_]+")
GO_ENTRY_FORM = re.compile(r"\.(/[A-Za-z0-9_-]+)*")  # "." or ./cmd/name, the only forms that are safe inside the generated build command
ENTRY_FORMS = {DJANGO: ENTRY_FORM, FASTAPI: ENTRY_FORM, GO: GO_ENTRY_FORM}  # the entrypoints read from file names; Node and static ones are fixed words
GO_MAIN = re.compile(r"^package main\b", re.MULTILINE)

DOCKERFILE = """ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp DATABASE_PATH=/data/db.sqlite3
WORKDIR /app
COPY . .
RUN __PIP__
__COLLECTSTATIC__RUN useradd --system --uid 10001 --no-create-home app && mkdir -p /data && chown app /data
USER 10001
EXPOSE 8000
CMD ["sh", "-c", "exec __SERVER__"]
"""
GO_DOCKERFILE = """ARG GO_IMAGE=golang:1.24-alpine
ARG RUN_IMAGE=alpine:3.21
FROM ${GO_IMAGE} AS build
WORKDIR /src
COPY . .
RUN CGO_ENABLED=0 go build -trimpath -o /out/app __ENTRYPOINT__
FROM ${RUN_IMAGE}
ENV HOME=/tmp DATABASE_PATH=/data/db.sqlite3
COPY --from=build /out/app /app
RUN mkdir -p /data && chown 10001 /data
USER 10001
EXPOSE 8000
CMD ["/app"]
"""
NODE_DOCKERFILE = """ARG NODE_IMAGE=node:22-slim
FROM ${NODE_IMAGE}
ENV HOME=/tmp DATABASE_PATH=/data/db.sqlite3 NPM_CONFIG_UPDATE_NOTIFIER=false
WORKDIR /app
COPY . .
RUN npm ci || npm install
RUN npm run build --if-present
RUN npm prune --omit=dev && mkdir -p /data && chown 10001 /data
ENV NODE_ENV=production
USER 10001
EXPOSE 8000
CMD ["npm", "start"]
"""
# ponytail: serves the repository root as it is; a site that needs a build step brings its own Dockerfile.
STATIC_DOCKERFILE = """ARG STATIC_IMAGE=busybox:1.37
FROM ${STATIC_IMAGE}
COPY . /www
USER 10001
EXPOSE 8000
CMD ["httpd", "-f", "-p", "8000", "-h", "/www"]
"""
PIP = "pip install --no-cache-dir -r requirements.txt __SERVER_PACKAGE__"
COLLECTSTATIC = "RUN SECRET_KEY=build-only python manage.py collectstatic --noinput || echo 'collectstatic failed: set STATIC_ROOT if your CSS is missing'\n"
MAKEFILES = {
    DJANGO: ".PHONY: run test migrate shell\nrun:\n\tpython manage.py runserver 0.0.0.0:8000\ntest:\n\tpython manage.py test\nmigrate:\n\tpython manage.py migrate\nshell:\n\tpython manage.py shell\n",
    FASTAPI: ".PHONY: run test\nrun:\n\tuvicorn __ENTRYPOINT__ --reload --port 8000\ntest:\n\tpython -m pytest\n",
    GO: ".PHONY: run test\nrun:\n\tgo run __ENTRYPOINT__\ntest:\n\tgo test ./...\n",
    NODE: ".PHONY: run test\nrun:\n\tnpm start\ntest:\n\tnpm test\n",
}


def pyproject_dependencies(source: Path) -> list[str]:
    """Return the [project] dependencies of pyproject.toml, or an empty list when there are none or the file is unreadable."""
    text = read_if_present(source, source / "pyproject.toml")
    if text is None:
        return []
    try:
        return [str(item) for item in tomllib.loads(text).get("project", {}).get("dependencies", [])]
    except (tomllib.TOMLDecodeError, RecursionError):
        return []


def requirement_names(source: Path) -> str:
    """Return the requirements text of the repository in lower case, from requirements.txt or pyproject.toml."""
    text = read_if_present(source, source / "requirements.txt")
    return (text if text is not None else "\n".join(pyproject_dependencies(source))).lower()


def django_entry(source: Path) -> str | None:
    """Return the wsgi entrypoint of a Django project, using the settings hint in manage.py first, or None when there is none."""
    manage = read_if_present(source, source / "manage.py")
    if manage is None:
        return None
    hint = SETTINGS_HINT.search(manage)
    packages = [hint.group(1).split(".")[0]] if hint else []
    packages += sorted(path.parent.name for path in source.glob("*/wsgi.py"))
    for package in packages:
        if read_if_present(source, source / package / "wsgi.py") is not None:
            return f"{package}.wsgi:application"
    return None


def fastapi_entry(source: Path) -> str | None:
    """Return module:variable of a FastAPI app found in the usual files, or in any top-level Python file, or None."""
    candidates = [source / name for name in FASTAPI_FILES] + sorted(source.glob("*.py"))
    for path in candidates:
        text = read_if_present(source, path)
        if text is not None and (match := FASTAPI_OBJECT.search(text)):
            return f"{path.relative_to(source).with_suffix('').as_posix().replace('/', '.')}:{match.group(1)}"
    return None


def go_entry(source: Path) -> str | None:
    """Return "." when the repository root is a Go main package, else ./cmd/name when exactly one folder below cmd is, else None."""
    if read_if_present(source, source / "go.mod") is None:
        return None

    def has_main(folder: Path) -> bool:
        return any(GO_MAIN.search(read_if_present(source, path) or "") for path in sorted(folder.glob("*.go")) if not path.name.endswith("_test.go"))

    if has_main(source):
        return "."
    mains = [path.name for path in sorted((source / "cmd").glob("*")) if path.is_dir() and has_main(path)]
    return f"./cmd/{mains[0]}" if len(mains) == 1 else None


def node_entry(source: Path) -> str | None:
    """Return "start" when package.json defines a start script, else None."""
    try:
        scripts = json.loads(read_if_present(source, source / "package.json") or "{}").get("scripts")
    except (json.JSONDecodeError, AttributeError, RecursionError):  # a deeply nested file in an untrusted repo
        return None
    return "start" if isinstance(scripts, dict) and scripts.get("start") else None


def static_entry(source: Path) -> str | None:
    """Return "." for a plain site: an index.html at the root and no package.json that would mean it needs a build."""
    if read_if_present(source, source / "index.html") is None or present(source / "package.json"):
        return None
    return "."


ENTRIES = {GO: go_entry, NODE: node_entry, STATIC: static_entry}
PROBLEMS = {
    GO: "Could not find go.mod and a main package (in the root, or in exactly one folder below cmd/), so the app could not be started.",
    NODE: 'Could not find a package.json with a "start" script, so the app could not be started.',
    STATIC: "Could not find an index.html at the root (and no package.json), so there is no site to serve.",
}


def detect_framework(source: Path) -> str | None:
    """Return the framework the files point to (django, fastapi, go, node or static), otherwise None."""
    if django_entry(source):
        return DJANGO
    if "fastapi" in requirement_names(source) or fastapi_entry(source):
        return FASTAPI
    return next((name for name, entry in ENTRIES.items() if entry(source)), None)


def entrypoint_for(source: Path, framework: str) -> str:
    """Return the server entrypoint for the framework or raise ValueError saying what could not be found."""
    if framework == DJANGO:
        entry = django_entry(source)
        problem = "Could not find manage.py and a package with wsgi.py, so the app could not be started."
    elif framework == FASTAPI:
        entry = fastapi_entry(source)
        problem = "Could not find a FastAPI app (a line like app = FastAPI()) in main.py, app.py or app/main.py, so the app could not be started."
    elif framework in ENTRIES:
        entry, problem = ENTRIES[framework](source), PROBLEMS[framework]
    else:
        raise ValueError("No Dockerfile can be generated for this kind of app. Add a Dockerfile to your repository.")
    if entry is None:
        found = detect_framework(source)
        if found and found != framework:
            raise ValueError(f"This looks like a {NAMES[found]} project, but the app was created as {NAMES[framework]}. Create the app again with the right framework.")
        raise ValueError(problem)
    if framework in ENTRY_FORMS and not ENTRY_FORMS[framework].fullmatch(entry):
        raise ValueError("A folder or file name in the repository has characters that cannot be used in a start command. Rename it using letters, digits and underscores, or add your own Dockerfile.")
    return entry


def generate_files(source: Path, framework: str | None = None) -> dict[str, str]:
    """Return the Dockerfile, Makefile and requirements.txt the repository lacks, raising ValueError when it cannot be run.

    The framework is detected from the files when it is not given.
    """
    if present(source / "Dockerfile"):
        read_if_present(source, source / "Dockerfile")  # refuses a link or special file
        return files_around_own_dockerfile(source, framework)
    if framework is None:
        framework = detect_framework(source)
        if framework is None:
            raise ValueError(
                "Could not work out how to run this repository. A Django project needs manage.py and a package with wsgi.py; "
                "a FastAPI project needs a file with a line like app = FastAPI(); Go needs go.mod and a main package; Node needs a package.json with a start script; "
                "a static site needs an index.html. Add a Dockerfile to run anything else."
            )
    entry = entrypoint_for(source, framework)
    files: dict[str, str] = {}
    requirements = requirements_file(source) if framework in PYTHON_FRAMEWORKS else None
    if requirements is not None:
        files["requirements.txt"] = requirements
    files["Dockerfile"] = dockerfile_text(framework, entry)
    add_optional_files(source, files, framework, entry)
    return files


def files_around_own_dockerfile(source: Path, framework: str | None) -> dict[str, str]:
    """Return only the optional files for a repository that brings its own Dockerfile, which needs no detectable framework or requirements."""
    files: dict[str, str] = {}
    try:
        framework = framework or detect_framework(source)
        entry = entrypoint_for(source, framework) if framework else None
    except ValueError:
        framework = entry = None
    add_optional_files(source, files, framework, entry)
    return files


def add_optional_files(source: Path, files: dict[str, str], framework: str | None, entry: str | None) -> None:
    """Add .dockerignore and, when the entrypoint is known, a Makefile, unless the repository has them."""
    if not present(source / ".dockerignore"):
        files[".dockerignore"] = ".git\n.github\n.env\n.env.*\n" + ("Dockerfile\n.dockerignore\n" if framework == STATIC else "")  # a site is served from its root, so the build files stay out of it
    if entry and framework in MAKEFILES and not present(source / "Makefile"):
        files["Makefile"] = MAKEFILES[framework].replace("__ENTRYPOINT__", entry)


def requirements_file(source: Path) -> str | None:
    """Return a requirements.txt built from pyproject.toml when the repository has none, or None when it already has one."""
    if present(source / "requirements.txt"):
        read_if_present(source, source / "requirements.txt")  # refuses a link or special file even when the text is not needed
        return None
    dependencies = pyproject_dependencies(source)
    if not dependencies:
        raise ValueError("Could not find requirements.txt, or a dependencies list in pyproject.toml, so the app's packages are unknown.")
    return "\n".join(dependencies) + "\n"


def dockerfile_text(framework: str, entry: str) -> str:
    """Fill the Dockerfile template for the framework: for Python its server, its pip line and, for Django, collectstatic."""
    if framework not in PYTHON_FRAMEWORKS:
        return {GO: GO_DOCKERFILE, NODE: NODE_DOCKERFILE, STATIC: STATIC_DOCKERFILE}[framework].replace("__ENTRYPOINT__", entry)
    django = framework == DJANGO
    server = "gunicorn __ENTRYPOINT__ --bind 0.0.0.0:${PORT:-8000} --workers ${WEB_CONCURRENCY:-2}" if django else "uvicorn __ENTRYPOINT__ --host 0.0.0.0 --port ${PORT:-8000}"
    return (
        DOCKERFILE.replace("__PIP__", PIP)
        .replace("__SERVER_PACKAGE__", "gunicorn" if django else "uvicorn")
        .replace("__COLLECTSTATIC__", COLLECTSTATIC if django else "")
        .replace("__SERVER__", server)
        .replace("__ENTRYPOINT__", entry)
    )
