"""What a container image says about itself, read from its registry without pulling it.

Used to fill in the new deployment form (ports, start command, health check) and to tell
whether the cluster's nodes can run the image at all. Only images that anyone can pull
can be read; for others the answer is that nothing is known, never that something is wrong.
"""

import hashlib
import json
import logging
import re
import shlex
from urllib.parse import urljoin, urlencode, urlsplit

import requests
from django.core.cache import cache

from . import k3

logger = logging.getLogger(__name__)

TIMEOUT = (3, 6)
MAX_DOCUMENT = 4 * 1024 * 1024  # manifests and configs are JSON of a few KB
MAX_REDIRECTS = 4
CACHE_SECONDS = 600  # registries limit how often manifests can be read
FAILURE_CACHE_SECONDS = 60

INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)

REGISTRY = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]{1,5})?", re.IGNORECASE)
REPOSITORY = re.compile(r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*")
TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")

# What else a node can run besides its own architecture (what containerd accepts).
ALSO_RUNS = {"arm64": {"arm"}, "amd64": {"386"}}


class ImageUnavailable(Exception):
    """The registry didn't say anything about the image; the message says why."""


def parse_reference(image):
    """Split "ghcr.io/me/app:1.0" into (registry host, repository, tag or digest)."""
    name, _, digest = (image or "").strip().partition("@")
    first, slash, rest = name.partition("/")
    if slash and ("." in first or ":" in first or first == "localhost"):
        registry, name = first, rest
    else:
        registry = "docker.io"
    tag = "latest"
    if ":" in name:
        name, tag = name.rsplit(":", 1)
    if registry in ("docker.io", "index.docker.io"):
        registry = "registry-1.docker.io"
        if "/" not in name:
            name = f"library/{name}"
    reference = digest or tag
    if (
        not REGISTRY.fullmatch(registry)
        or not REPOSITORY.fullmatch(name)
        or not (DIGEST if digest else TAG).fullmatch(reference)
    ):
        raise ImageUnavailable("This isn't a valid image name.")
    return registry, name, reference


class _Registry:
    def __init__(self, host, repository):
        self.base = f"https://{host}/v2/{repository}/"
        self.repository = repository
        self.session = requests.Session()
        self.session.trust_env = False  # never send credentials from a .netrc
        self.token = None

    def _get(self, url, headers):
        """GET over HTTPS only, wherever the registry redirects to."""
        origin = urlsplit(url).netloc
        for _ in range(MAX_REDIRECTS):
            if urlsplit(url).scheme != "https":
                raise ImageUnavailable("The registry doesn't use HTTPS.")
            sent = dict(headers)
            if self.token and urlsplit(url).netloc == origin:
                sent["Authorization"] = f"Bearer {self.token}"
            response = self.session.get(
                url, headers=sent, timeout=TIMEOUT, allow_redirects=False, stream=True,
            )
            if response.status_code not in (301, 302, 303, 307, 308):
                return response
            url = urljoin(url, response.headers.get("Location", ""))
            response.close()
        raise ImageUnavailable("The registry redirected too often.")

    def _read(self, response):
        with response:
            body = response.raw.read(MAX_DOCUMENT + 1, decode_content=True)
        if len(body) > MAX_DOCUMENT:
            raise ImageUnavailable("The registry's answer is too large.")
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise ImageUnavailable("The registry's answer couldn't be read.")
        return body, data

    def _authorize(self, response):
        """Get the token that registries give to anyone, for reading public images."""
        challenge = response.headers.get("WWW-Authenticate", "")
        response.close()
        if not challenge.lower().startswith("bearer "):
            raise ImageUnavailable("The image is private or doesn't exist.")
        fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        if not fields.get("realm"):
            raise ImageUnavailable("The registry's answer couldn't be read.")
        query = {"scope": f"repository:{self.repository}:pull"}
        if fields.get("service"):
            query["service"] = fields["service"]
        answer = self._get(f"{fields['realm']}?{urlencode(query)}", {})
        if answer.status_code != 200:
            answer.close()
            raise ImageUnavailable("The image is private or doesn't exist.")
        _, data = self._read(answer)
        self.token = data.get("token") or data.get("access_token")
        if not self.token:
            raise ImageUnavailable("The image is private or doesn't exist.")

    def fetch(self, path, accept=()):
        headers = {"Accept": ", ".join(accept)} if accept else {}
        response = self._get(self.base + path, headers)
        if response.status_code == 401 and not self.token:
            self._authorize(response)
            response = self._get(self.base + path, headers)
        if response.status_code == 429:
            response.close()
            raise ImageUnavailable("The registry is limiting requests right now.")
        if response.status_code in (401, 403, 404):
            response.close()
            raise ImageUnavailable("The image is private or doesn't exist.")
        if response.status_code != 200:
            response.close()
            raise ImageUnavailable(f"The registry answered with HTTP {response.status_code}.")
        return self._read(response)

    def document(self, kind, reference, accept=()):
        body, data = self.fetch(f"{kind}/{reference}", accept)
        if reference.startswith("sha256:") and hashlib.sha256(body).hexdigest() != reference[7:]:
            raise ImageUnavailable("The registry's answer doesn't match the image's digest.")
        return data


def _strings(value):
    return [str(item) for item in value] if isinstance(value, list) else []


def _seconds(nanoseconds, default):
    try:
        return max(1, round(int(nanoseconds) / 1e9)) if nanoseconds else default
    except (TypeError, ValueError):
        return default


def _health_check(value):
    """A Dockerfile's HEALTHCHECK in the shape deployments take (see parse_health_check)."""
    if not isinstance(value, dict):
        return None
    test = _strings(value.get("Test"))
    if len(test) < 2 or test[0] not in ("CMD", "CMD-SHELL"):
        return None  # not set, or NONE
    try:
        retries = max(1, int(value.get("Retries") or 3))
    except (TypeError, ValueError):
        retries = 3
    command = test[1:] if test[0] == "CMD" else ["/bin/sh", "-c", test[1]]
    return {
        "type": "command",
        "command": command,
        "command_text": shlex.join(command),
        "interval_seconds": _seconds(value.get("Interval"), 30),
        "timeout_seconds": _seconds(value.get("Timeout"), 30),
        "retries": retries,
        "start_period_seconds": _seconds(value.get("StartPeriod"), 0),
        "restart": False,  # Docker only reports it, too
    }


def _ports(value):
    ports = []
    for item in value if isinstance(value, dict) else ():
        number, _, protocol = str(item).partition("/")
        if number.isdigit() and 1 <= int(number) <= 65535 and (protocol or "tcp") == "tcp":
            ports.append(int(number))
    return sorted(set(ports))


def _read_image(image, prefer):
    host, repository, reference = parse_reference(image)
    registry = _Registry(host, repository)
    manifest = registry.document("manifests", reference, INDEX_TYPES + MANIFEST_TYPES)

    architectures = None
    if isinstance(manifest.get("manifests"), list):
        by_architecture = {}
        for entry in manifest["manifests"]:
            platform = entry.get("platform") or {}
            # attestations are listed as unknown/unknown
            if platform.get("os") == "linux" and platform.get("architecture") not in (None, "", "unknown"):
                by_architecture.setdefault(platform["architecture"], entry.get("digest"))
        architectures = sorted(by_architecture)
        digest = next(
            (by_architecture[name] for name in (*prefer, "amd64") if name in by_architecture),
            next(iter(by_architecture.values()), None),
        )
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise ImageUnavailable("The image has no version for Linux.")
        manifest = registry.document("manifests", digest, MANIFEST_TYPES)

    digest = (manifest.get("config") or {}).get("digest")
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ImageUnavailable("The image is in an old format that can't be read.")
    document = registry.document("blobs", digest)
    if architectures is None:
        architectures = [document["architecture"]] if document.get("architecture") else []

    config = document.get("config") or {}
    command, args = _strings(config.get("Entrypoint")), _strings(config.get("Cmd"))
    return {
        "architectures": architectures,
        "ports": _ports(config.get("ExposedPorts")),
        "command": command,
        "command_text": shlex.join(command),
        "args": args,
        "args_text": shlex.join(args),
        "health_check": _health_check(config.get("Healthcheck")),
    }


def read_image(image, prefer=()):
    """Read an image's architectures and defaults. Raises ImageUnavailable.

    ``prefer`` lists the architectures whose defaults are wanted, if they differ.
    """
    image = (image or "").strip()
    key = "image:" + hashlib.sha256(json.dumps([image, list(prefer)]).encode()).hexdigest()
    known = cache.get(key)
    if known is None:
        try:
            known = {"image": _read_image(image, prefer)}
        except ImageUnavailable as error:
            known = {"error": str(error)}
        except (requests.RequestException, OSError, ValueError, TypeError, AttributeError, KeyError) as error:
            logger.info("could not read image %s: %s", image, error)
            known = {"error": "The registry couldn't be reached."}
        cache.set(key, known, CACHE_SECONDS if "image" in known else FAILURE_CACHE_SECONDS)
    if "error" in known:
        raise ImageUnavailable(known["error"])
    return known["image"]


# --- the cluster's side ---------------------------------------------------------

def architectures_of(nodes):
    """Node names by architecture, for the nodes that new pods can go to."""
    usable, every = {}, {}
    for node in nodes:
        info = getattr(node.status, "node_info", None)
        name = getattr(info, "architecture", None)
        if not isinstance(name, str) or not name:
            continue
        every.setdefault(name, []).append(node.metadata.name)
        taints = getattr(node.spec, "taints", None) or []
        if not getattr(node.spec, "unschedulable", None) and not any(
            taint.effect in ("NoSchedule", "NoExecute") for taint in taints
        ):
            usable.setdefault(name, []).append(node.metadata.name)
    return usable or every


def node_architectures():
    """Like architectures_of, for the cluster. Empty if the nodes can't be read."""
    try:
        k3.configure()
        return architectures_of(k3.kube_core_api.list_node(_request_timeout=5).items)
    except Exception as error:
        logger.info("could not read the nodes' architectures: %s", error)
        return {}


def _listing(items):
    items = list(items)
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def compatibility(image, architectures, nodes):
    """Compare an image's architectures with the nodes'.

    ``status`` is "incompatible" if no node can run it, "partial" if only some can,
    "compatible", or "unknown". ``message`` explains the first two.
    """
    result = {"image": image, "architectures": architectures, "node_architectures": sorted(nodes), "message": ""}
    if not architectures or not nodes:
        return {**result, "status": "unknown"}
    built = set(architectures)
    able = [name for name in sorted(nodes) if built & ({name} | ALSO_RUNS.get(name, set()))]
    unable = [name for name in sorted(nodes) if name not in able]
    if not unable:
        return {**result, "status": "compatible"}

    def describe(names):
        return _listing(f"{name} ({', '.join(sorted(nodes[name]))})" for name in names)

    if able:
        return {**result, "status": "partial", "message": (
            f"{image} is only built for {_listing(architectures)}. Pods that land on "
            f"{describe(unable)} nodes won't start."
        )}
    return {**result, "status": "incompatible", "message": (
        f"{image} is only built for {_listing(architectures)}, but this cluster only has "
        f"{describe(unable)} nodes. Its pods won't start. Use an image that is also built for {_listing(unable)}."
    )}


def inspect_image(image):
    """Everything the new deployment form wants to know about an image, as plain data."""
    nodes = node_architectures()
    try:
        details = read_image(image, prefer=sorted(nodes))
    except ImageUnavailable as error:
        return {"found": False, "error": str(error), "compatibility": compatibility(image, [], nodes)}
    return {"found": True, "error": "", **details, "compatibility": compatibility(image, details["architectures"], nodes)}


def image_problems(images, nodes):
    """The images that some or all of the nodes can't run, for a deployment that isn't ready."""
    problems = []
    for image in dict.fromkeys(images) if nodes else ():
        try:
            result = compatibility(image, read_image(image, prefer=sorted(nodes))["architectures"], nodes)
        except ImageUnavailable:
            continue
        if result["message"]:
            problems.append(result)
    return problems
