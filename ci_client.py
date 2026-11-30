"""The Pharos deploy Action: build the image on this runner, push it with short-lived credentials and tell Pharos.

Steps in order: generate a Dockerfile if the repository has none, open a session with Pharos, build, push, report.
Standard library only, so the Action needs no install step. It never decides whether a build goes live; Pharos does.
"""
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ACTION_VERSION = "1.0.0"
COMMIT = re.compile(r"[0-9a-f]{40}")
PUSHED_DIGEST = re.compile(r"digest: (sha256:[0-9a-f]{64})")
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
ATTEMPTS = 3
RETRY_STATUSES = (429, 503)
DEFAULT_WAIT = 5
LONGEST_WAIT = 30
REQUEST_TIMEOUT_SECONDS = 60
MAX_RESPONSE_BYTES = 1_000_000
RUNNER_ARCHS = {"X64": "amd64", "ARM64": "arm64"}
# What the server may hand back for docker login and the image name: plain characters only, never an option dash, quote, space or newline.
SESSION_FIELDS = {
    "registry": re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}(:[0-9]{1,5})?"),
    "username": re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}"),
    "repository": re.compile(r"[a-z0-9][a-z0-9._/-]{0,254}"),
    "tag": re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}"),
}


class StepFailed(Exception):
    """A step failed; `code` and `message` are shown as the workflow error, `stage` is what Pharos is told when a build exists."""

    def __init__(self, code: str, message: str, *, stage: str = "", build_url: str = "") -> None:
        """Keep the pieces the annotation and the failure report need."""
        super().__init__(message)
        self.code, self.message, self.stage, self.build_url = code, message, stage, build_url


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse to follow a redirect so a bearer token never travels to another address."""

    def redirect_request(self, *args, **kwargs):
        """Return no new request, which makes urllib raise the 3xx as an HTTPError."""
        return None


OPENER = urllib.request.build_opener(NoRedirects)


def http_send(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, dict, bytes]:
    """Send one HTTP request and return the status, headers and body; an HTTP error status is an answer, and a network failure is a 503."""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with OPENER.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:  # noqa: S310 - the scheme is checked in Settings
            return response.status, dict(response.headers), response.read(MAX_RESPONSE_BYTES)
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers), error.read(MAX_RESPONSE_BYTES)
    except (urllib.error.URLError, http.client.HTTPException, OSError):
        return 503, {}, b""  # no answer at all (DNS, reset, timeout) is retried like a busy server


def run_command(command: list[str], input_text: str | None = None, environment: dict | None = None) -> tuple[int, str]:
    """Run a command, echo its output live and return the exit code and the output."""
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace", env=environment)  # noqa: S603
    try:
        if input_text is not None:
            process.stdin.write(input_text)
        process.stdin.close()
    except BrokenPipeError:
        pass  # the command exited without reading its input; its exit code says what went wrong
    lines = []
    for line in process.stdout:
        print(line, end="", flush=True)
        lines.append(line)
    return process.wait(), "".join(lines)


def annotation_text(text: str, *, property_value: bool = False) -> str:
    """Escape a message (or, with property_value, a title) for a workflow command so it stays on one line and cannot start another command."""
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if property_value else text


class Settings:
    """What the workflow step gives us, checked before anything is sent."""

    def __init__(self, env: dict) -> None:
        """Read the inputs and the GitHub variables, refusing a server, folder or runner that cannot work."""
        self.env = env
        self.app = env.get("INPUT_APP", "").strip()
        self.server = env.get("INPUT_SERVER", "").strip().rstrip("/")
        if not self.app:
            raise StepFailed("input", "The app input is required.")
        address = urllib.parse.urlsplit(self.server)
        if not (address.hostname and (address.scheme == "https" or (address.scheme == "http" and address.hostname in LOCAL_HOSTS))):
            raise StepFailed("input", "The server input must be an https address.")
        self.bind_code = env.get("INPUT_BIND_CODE", "").strip() or None
        self.sha = env.get("GITHUB_SHA", "")
        workspace = Path(env.get("GITHUB_WORKSPACE", ".")).resolve()
        self.context = (workspace / (env.get("INPUT_CONTEXT") or ".")).resolve()
        if self.context != workspace and workspace not in self.context.parents:
            raise StepFailed("input", "The context must be a folder inside the repository.")
        custom = env.get("INPUT_DOCKERFILE", "").strip()
        wanted = Path(os.path.normpath(self.context / (custom or "Dockerfile")))  # an absolute value replaces the context; .. is folded away here
        parent = wanted.parent.resolve()
        if parent != workspace and workspace not in parent.parents:
            raise StepFailed("input", "The dockerfile must be a file inside the repository.")
        self.dockerfile = parent / wanted.name
        self.custom_dockerfile = bool(custom)
        reference = env.get("ACTION_REF", "")
        self.action_sha = reference if COMMIT.fullmatch(reference) else ""
        self.runner_arch = RUNNER_ARCHS.get(env.get("RUNNER_ARCH", "X64"), "")
        self.token_url = env.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
        self.token_secret = env.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
        self.output_file = env.get("GITHUB_OUTPUT", "")


class Client:
    """Runs the steps in order with injectable HTTP, command running, sleeping and printing so tests need no network or Docker."""

    def __init__(self, settings: Settings, send=http_send, run=run_command, sleep=time.sleep, out=print) -> None:
        """Hold the settings and the four things tests replace."""
        self.settings, self.send, self.run, self.sleep, self.out = settings, send, run, sleep, out
        self.session: dict = {}
        self.platform = ""
        self.framework = "other"  # what the generator detected; "other" when it could not tell (the repository brings its own Dockerfile)
        self.reference = ""

    def mask(self, secret: str) -> None:
        """Tell the runner to hide a value from every later log line."""
        self.out(f"::add-mask::{secret}")

    def oidc_token(self) -> str:
        """Ask GitHub for a fresh OIDC token for our audience; each Pharos call needs its own because every token works once."""
        settings = self.settings
        if not settings.token_url or not settings.token_secret:
            raise StepFailed("oidc", "No GitHub token is available. Add `permissions: id-token: write` to the workflow job.")
        separator = "&" if "?" in settings.token_url else "?"
        url = f"{settings.token_url}{separator}audience={urllib.parse.quote(settings.server, safe='')}"
        status, _headers, body = self.send("GET", url, {"Authorization": f"Bearer {settings.token_secret}"}, None)
        try:
            token = json.loads(body)["value"] if status == 200 else ""
        except (ValueError, KeyError, TypeError):
            token = ""
        if not isinstance(token, str) or not token:
            raise StepFailed("oidc", "GitHub did not give a token. Check the workflow has `permissions: id-token: write`.")
        self.mask(token)
        return token

    def call(self, path: str, payload: dict) -> dict:
        """POST to Pharos with a new token each attempt, retrying 429 and 503 up to three times; any other error stops the step."""
        for attempt in range(1, ATTEMPTS + 1):
            headers = {"Authorization": f"Bearer {self.oidc_token()}", "Content-Type": "application/json"}
            status, response_headers, body = self.send("POST", self.settings.server + path, headers, json.dumps(payload).encode())
            if status == 200:
                try:
                    answer = json.loads(body)
                except ValueError:
                    answer = None
                if not isinstance(answer, dict):
                    raise StepFailed("http_error", "Pharos sent an answer this action could not read. A proxy may be in the way; check the server input.")
                return answer
            error = self.error_from(body)
            if 300 <= status < 400:
                raise StepFailed("redirect", "Pharos answered with a redirect, which is not followed. Check the server input.")
            if status in RETRY_STATUSES and attempt < ATTEMPTS:
                self.sleep(self.wait_for(response_headers))
                continue
            raise StepFailed(error.get("code", "http_error"), error.get("message", f"Pharos answered with status {status}."), build_url=error.get("build_url", ""))
        raise AssertionError("unreachable")

    @staticmethod
    def error_from(body: bytes) -> dict:
        """Return the error object of an error response, or an empty one when the body is not our JSON."""
        try:
            error = json.loads(body)["error"]
        except (ValueError, KeyError, TypeError):
            return {}
        return error if isinstance(error, dict) else {}

    @staticmethod
    def wait_for(headers: dict) -> int:
        """Return the Retry-After seconds, bounded."""
        lowered = {key.lower(): value for key, value in headers.items()}
        try:
            return max(1, min(int(lowered.get("retry-after", DEFAULT_WAIT)), LONGEST_WAIT))
        except ValueError:
            return DEFAULT_WAIT

    def generate(self) -> None:
        """Make sure the build folder has a Dockerfile, writing the missing files with the shared generator; a refusal fails the step before anything is sent."""
        settings = self.settings
        if settings.dockerfile.is_symlink():
            raise StepFailed("generate", f"{settings.dockerfile.name} is a link. Replace it with a real file.")
        if settings.dockerfile.exists():
            self.framework = self._run_generator(write=False).get("framework") or "other"  # detection only: an existing Dockerfile is never touched
            return
        if settings.custom_dockerfile:
            raise StepFailed("generate", f"The dockerfile {settings.env['INPUT_DOCKERFILE']} does not exist.")
        report = self._run_generator()
        if not report.get("ok"):
            raise StepFailed("generate", report.get("reason") or "Could not generate a Dockerfile for this repository. Add your own Dockerfile.")
        self.framework = report.get("framework") or "other"

    def _run_generator(self, write: bool = True) -> dict:
        """Run the shared generator in a separate Python and return its one JSON line; a crash or garbled output gives a report that is not ok."""
        shared = str(Path(__file__).resolve().parent.parent / "shared")
        environment = dict(os.environ, PYTHONPATH=shared + os.pathsep + os.environ.get("PYTHONPATH", ""))
        command = [sys.executable, "-P", "-m", "pharos_gen", "generate", str(self.settings.context), *(["--write"] if write else [])]
        code, output = self.run(command, None, environment)
        lines = [line for line in output.strip().splitlines() if line.startswith("{")]
        try:
            report = json.loads(lines[-1]) if lines else {}
        except ValueError:
            report = {}
        return report if code == 0 else {**report, "ok": False}

    def start_session(self) -> None:
        """Open the build with Pharos and keep the scoped push credentials; plan, binding and limit errors stop here, before build minutes are spent."""
        settings = self.settings
        payload = {"app": settings.app, "sha": settings.sha, "bind_code": settings.bind_code, "action_version": ACTION_VERSION, "action_sha": settings.action_sha, "framework": self.framework}
        self.session = self.call("/api/v1/ci/session", payload)
        password = self.session.get("password")
        if not isinstance(password, str) or not password or any(char in password for char in "\r\n\x00"):
            raise StepFailed("session", "Pharos sent a push credential this action will not use.", stage="push")
        self.mask(password)
        for name, pattern in SESSION_FIELDS.items():
            if not isinstance(self.session.get(name), str) or not pattern.fullmatch(self.session[name]):
                raise StepFailed("session", f"Pharos sent an unusable {name}; the action stops before it runs docker.", stage="push")
        archs = (self.session.get("limits") or {}).get("archs") or ["amd64"]
        # ponytail: one architecture only; multi-arch needs a buildx --push flow, add when the control plane's CI_IMAGE_ARCHS lists two
        if len(archs) != 1:
            raise StepFailed("build", "Pharos asked for several architectures, which this version of the action cannot build.", stage="build")
        if settings.runner_arch != archs[0]:
            raise StepFailed("build", f"This runner builds {settings.runner_arch or 'an unsupported architecture'} but the app needs {archs[0]}. Use runs-on: ubuntu-latest.", stage="build")
        self.platform = f"linux/{archs[0]}"
        self.reference = f"{self.session['registry']}/{self.session['repository']}:{self.session['tag']}"

    def build(self) -> None:
        """Build one image for the platform Pharos asked for, without provenance or SBOM so the registry gets a single manifest."""
        command = ["docker", "buildx", "build", "--platform", self.platform, "--provenance=false", "--sbom=false", "--load",
                   "-t", self.reference, "-f", str(self.settings.dockerfile), str(self.settings.context)]
        if self.run(command, None, None)[0] != 0:
            raise StepFailed("build", "The image build failed. The log above shows why.", stage="build")

    def push(self) -> str:
        """Log in with the scoped credentials (password on stdin), push the tag and return the pushed digest."""
        session = self.session
        login = ["docker", "login", session["registry"], "--username", session["username"], "--password-stdin"]
        try:
            if self.run(login, session["password"], None)[0] != 0:
                raise StepFailed("push", "Registry login failed. Re-run the job.", stage="push")
            code, output = self.run(["docker", "push", self.reference], None, None)
        finally:
            self.run(["docker", "logout", session["registry"]], None, None)  # the scoped credential must not stay in ~/.docker on a self-hosted runner
        found = PUSHED_DIGEST.search(output)
        if code != 0 or not found:
            raise StepFailed("push", "Pushing the image failed. Re-run the job.", stage="push")
        return found.group(1)

    def finish(self, digest: str) -> dict:
        """Report the pushed image with a new token and print what Pharos decided."""
        result = self.call("/api/v1/ci/builds/complete", {"build_id": self.session["build_id"], "outcome": "pushed", "digest": digest, "tag": self.session["tag"]})
        url = result.get("build_url", "")
        if result.get("status") == "released":
            self.out(f"Deploying: {url}")
        else:
            self.out(f"Image verified. Put it live from the build page: {url}")
        return result

    def report_failure(self, stage: str) -> None:
        """Tell Pharos which stage failed so the build page shows it; a problem here is only a warning."""
        try:
            self.call("/api/v1/ci/builds/complete", {"build_id": self.session["build_id"], "outcome": "failed", "stage": stage})
        except StepFailed:
            self.out("::warning title=Pharos::Could not report the failure to Pharos.")

    def write_outputs(self, result: dict, digest: str) -> None:
        """Write the four step outputs."""
        if not self.settings.output_file:
            return
        lines = {"build-id": result.get("build_id", ""), "digest": digest, "status": result.get("status", ""), "build-url": result.get("build_url", "")}
        with open(self.settings.output_file, "a", encoding="utf-8") as handle:
            for key, value in lines.items():
                handle.write(f"{key}={' '.join(str(value).split())}\n")


def main(env: dict | None = None, *, send=http_send, run=run_command, sleep=time.sleep, out=print) -> int:
    """Run all steps; return 0 on success and 1 after printing one workflow error annotation."""
    client = None
    try:
        settings = Settings(os.environ if env is None else env)
        client = Client(settings, send, run, sleep, out)
        client.generate()
        try:
            client.start_session()
            client.build()
            digest = client.push()
        except StepFailed as failure:
            if client.session.get("build_id") and failure.stage:  # the server opened a build, so it must hear that it failed
                client.report_failure(failure.stage)
            raise
        result = client.finish(digest)
        client.write_outputs(result, digest)
        return 0
    except StepFailed as failure:
        details = f" Details: {failure.build_url}" if failure.build_url else ""
        out(f"::error title={annotation_text(f"Pharos {failure.code}", property_value=True)}::{annotation_text(failure.message)}{annotation_text(details)}")
        return 1
    except Exception:  # noqa: BLE001 - a bug must end as one plain line, never a traceback with paths or values
        out("::error title=Pharos internal::The action hit an unexpected problem. Re-run the job, and contact support if it happens again.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
