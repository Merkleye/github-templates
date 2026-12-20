#!/usr/bin/env python3
"""Build, push and tag every container image a release ships.

Run by semantic-release's @semantic-release/exec prepareCmd, through the path
the release-images action puts in the environment:

    "prepareCmd": "python3 \"$MERKLEYE_RELEASE_IMAGES\" ${nextRelease.version}"

Invoked through the interpreter rather than by path, on purpose. A script run
by path depends on its committed mode bit, and that bit is easy to lose:
`git update-index --chmod=+x` writes the index but not the working tree, so the
next commit touching the file records whatever mode is on disk and silently
reverts it. `python3 <file>` cannot fail that way.

Inside prepareCmd rather than as a later workflow step, also on purpose: a
build that fails here aborts the release before semantic-release tags the
commit or creates the GitHub Release. Moving it after would leave a published
release pointing at an image that was never pushed.

An SPDX SBOM per image per platform comes with it, and is not optional. A
published image without one is the gap, and a release that publishes images is
the only moment the information exists; making it a per-repo switch would have
meant every repo deciding the same thing again, and one of them getting it
wrong.

BuildKit produces it, through `--sbom=true`, rather than a separate scan of the
pushed image. That is one fewer tool to pin, install and remember -- syft used
to be pinned per repo in a mise.release.toml, and forgetting that file failed
the release. It is also more faithful: BuildKit scans each platform as it is
built, from inside the build, where a post-hoc scan of a multi-arch manifest
list resolves to whichever platform the runner happens to be and silently
describes half of what was published.

The SBOM ships as an attestation attached to the image, and is also written
back out per platform into MERKLEYE_SBOM_DIR so the repo's
@semantic-release/github `assets` glob uploads it to the Release. Both, not
either: the attestation travels with the image wherever it is pulled, and the
file is what someone auditing a release downloads without a registry client.

The file is read back off the pushed image rather than produced separately, so
the two cannot describe different things. prepare runs before publish, so the
files exist by the time that plugin looks.

With native runners (semantic-release.yml's `container-runners`), the build
leaves prepare and the work splits in two, without moving the point of no
return. Each platform builds on a runner of its own architecture, in a job
that runs before the release job, and pushes by digest only -- no tag, so
nothing is published:

    release-images.py --build-platform linux/arm64 <version>

Then prepare, in the release job, joins those digests into the multi-arch
image and tags it. A failed platform build fails its job, the release job never
starts, and no tag or Release exists -- the same guarantee as building inside
prepare, which was only ever about the build finishing before the tag. What
changes is that no platform is emulated: QEMU ran a whole release build of the
non-native half, which for a Rust image took longer than the rest of the
release put together.

prepare assembles rather than builds whenever MERKLEYE_DIGESTS_DIR is set, and
refuses if the version it is asked for is not the one the digests were built
as (MERKLEYE_BUILT_VERSION): the build jobs learn the version from a dry run,
and a tag landing between the two would otherwise publish an image labelled
with the wrong release.

Environment, all set by the release-images action or semantic-release.yml
except MERKLEYE_SBOM_DIR:
  MERKLEYE_IMAGES       required. JSON array of {image, context, file}, the
                        same shape container-ci.yml and the preview workflow
                        take, so a repo declares its image set once.
  MERKLEYE_REGISTRY     registry and namespace. Defaults to
                        ghcr.io/<owner of GITHUB_REPOSITORY>.
  CONTAINER_PLATFORMS   defaults to linux/amd64,linux/arm64.
  MERKLEYE_SBOM_DIR     where the SBOM files are written. Defaults to sbom/,
                        which is what the repos' assets glob names.
  MERKLEYE_DIGESTS_DIR  native-runner mode only. --build-platform writes
                        <dir>/<image>/<arch> holding the pushed digest;
                        prepare reads every platform's back from it.
  MERKLEYE_BUILT_VERSION
                        native-runner mode only. The version the digests
                        were built as; prepare refuses any other.
  MERKLEYE_OCI_CREATED  native-runner mode only. One creation time for every
                        platform of a release, instead of one per runner.
"""

from __future__ import annotations

import json
import os
import pathlib
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from typing import NoReturn

DEFAULT_PLATFORMS = "linux/amd64,linux/arm64"
DEFAULT_SBOM_DIR = "sbom"
REQUIRED_KEYS = ("image", "context", "file")


def fail(message: str) -> NoReturn:
    print(f"release-images: {message}", file=sys.stderr)
    raise SystemExit(1)


def load_images() -> list[dict]:
    raw = os.environ.get("MERKLEYE_IMAGES", "").strip()
    if not raw:
        fail(
            "MERKLEYE_IMAGES is empty. It is set by the release-images action, "
            "from semantic-release.yml's `images` input — a container release "
            "needs that input."
        )
    try:
        images = json.loads(raw)
    except json.JSONDecodeError as err:
        fail(f"MERKLEYE_IMAGES is not valid JSON: {err}")
    if not isinstance(images, list) or not images:
        fail("MERKLEYE_IMAGES must be a non-empty JSON array.")
    for entry in images:
        if not isinstance(entry, dict):
            fail(f"image entry {entry!r} is not an object.")
        missing = [key for key in REQUIRED_KEYS if not entry.get(key)]
        if missing:
            fail(f"image entry {entry!r} is missing: {', '.join(missing)}")
    return images


def registry() -> str:
    explicit = os.environ.get("MERKLEYE_REGISTRY", "").strip()
    if explicit:
        return explicit.rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if "/" not in repo:
        fail("MERKLEYE_REGISTRY is unset and GITHUB_REPOSITORY is not owner/repo.")
    # GHCR namespaces are lowercase; the org name in GITHUB_REPOSITORY is not.
    return f"ghcr.io/{repo.split('/')[0].lower()}"


def run(argv: list[str], *, dry_run: bool = False, capture: bool = False) -> str:
    printable = " ".join(shlex.quote(arg) for arg in argv)
    print(f"+ {printable}", flush=True)
    if dry_run:
        return ""
    # A list, never a shell string: image names and paths come from repo config
    # and never become shell words.
    result = subprocess.run(
        argv, check=False, text=True, stdout=subprocess.PIPE if capture else None
    )
    if result.returncode != 0:
        fail(f"command failed ({result.returncode}): {printable}")
    return result.stdout or ""


def build_argv(
    ref: str,
    version: str,
    major: str,
    platforms: str,
    entry: dict,
    oci: dict[str, str],
) -> list[str]:
    """Assemble the buildx invocation, including the three published tags.

    v1.2.3 pins an exact build, v1 tracks the newest 1.x, latest tracks the
    newest release. semantic-release only moves forward on a release branch, so
    overwriting the two moving tags is always correct.
    """
    argv = [
        "docker", "buildx", "build",
        "--push",
        # BuildKit scans each platform from inside the build and attaches the
        # result as an attestation. Not optional, and not a separate tool.
        "--sbom=true",
        "--platform", platforms,
        "--tag", f"{ref}:v{version}",
        "--tag", f"{ref}:v{major}",
        "--tag", f"{ref}:latest",
    ]
    for key, value in oci.items():
        argv += ["--build-arg", f"{key}={value}"]
    argv += ["--file", entry["file"], entry["context"]]
    return argv


def oci_build_args(version: str, dry_run: bool) -> dict[str, str]:
    revision = (
        "0" * 40
        if dry_run
        else run(["git", "rev-parse", "HEAD"], capture=True).strip()
    )
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com").rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    return {
        "OCI_VERSION": version,
        "OCI_REVISION": revision,
        "OCI_CREATED": os.environ.get("MERKLEYE_OCI_CREATED", "").strip()
        or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "OCI_REF_NAME": f"v{version}",
        "OCI_SOURCE": f"{server}/{repo}",
    }


def arch_of(platform: str) -> str:
    """linux/arm64 -> arm64, linux/arm/v7 -> arm-v7: a file name, not a path."""
    parts = platform.split("/")
    if len(parts) < 2 or not all(parts):
        fail(f"{platform!r} is not an os/arch[/variant] platform")
    return "-".join(parts[1:])


def digests_dir() -> pathlib.Path:
    raw = os.environ.get("MERKLEYE_DIGESTS_DIR", "").strip()
    if not raw:
        fail("MERKLEYE_DIGESTS_DIR is unset; semantic-release.yml sets it "
             "whenever `container-runners` is.")
    return pathlib.Path(raw)


def build_by_digest_argv(ref: str, platform: str, entry: dict,
                         oci: dict[str, str], metadata: pathlib.Path) -> list[str]:
    """One platform, pushed by digest: in the registry, but under no tag.

    Untagged is what keeps a build of a release that then never happens from
    being pullable as one. name-canonical keeps the pushed name identical to
    the one prepare assembles from.
    """
    argv = [
        "docker", "buildx", "build",
        "--sbom=true",
        "--platform", platform,
        "--output",
        f"type=image,name={ref},push-by-digest=true,name-canonical=true,push=true",
        "--metadata-file", str(metadata),
    ]
    for key, value in oci.items():
        argv += ["--build-arg", f"{key}={value}"]
    argv += ["--file", entry["file"], entry["context"]]
    return argv


def build_platform(platform: str, version: str, dry_run: bool) -> int:
    """--build-platform: build every image for one platform, push by digest."""
    images = load_images()
    reg = registry()
    oci = oci_build_args(version, dry_run)
    arch = arch_of(platform)
    out_root = digests_dir()

    for entry in images:
        image = entry["image"]
        ref = f"{reg}/{image}"
        out = out_root / image
        metadata = out / f"{arch}.metadata.json"
        if not dry_run:
            out.mkdir(parents=True, exist_ok=True)

        print(f"::group::Build {image} for {platform} (by digest, with SBOM)")
        run(build_by_digest_argv(ref, platform, entry, oci, metadata),
            dry_run=dry_run)
        print("::endgroup::")
        if dry_run:
            continue

        digest = json.loads(metadata.read_text()).get("containerimage.digest", "")
        if not digest.startswith("sha256:"):
            fail(f"buildx reported no digest for {image} on {platform}; "
                 f"metadata had: {metadata.read_text()[:400]}")
        (out / arch).write_text(digest + "\n")
        metadata.unlink()
        print(f"{ref}@{digest} ({platform})")
    return 0


def assemble_argv(ref: str, version: str, major: str,
                  digests: list[str]) -> list[str]:
    """Join per-platform digests into one index under the three release tags.

    The per-platform pushes are indexes of their own, image plus SBOM and
    provenance attestations; imagetools carries every manifest across, so the
    assembled image holds each platform's attestations exactly as the
    single-job build attached them.
    """
    argv = [
        "docker", "buildx", "imagetools", "create",
        "--tag", f"{ref}:v{version}",
        "--tag", f"{ref}:v{major}",
        "--tag", f"{ref}:latest",
    ]
    return argv + [f"{ref}@{digest}" for digest in digests]


def platform_digests(image: str, platforms: str) -> list[str]:
    """Every platform's digest for one image, or a failure naming the gap."""
    root = digests_dir() / image
    digests, missing = [], []
    for platform in [p.strip() for p in platforms.split(",") if p.strip()]:
        path = root / arch_of(platform)
        if path.is_file() and path.read_text().strip().startswith("sha256:"):
            digests.append(path.read_text().strip())
        else:
            missing.append(platform)
    if missing:
        fail(f"no built digest for {image} on {', '.join(missing)} under "
             f"{root}; every platform in CONTAINER_PLATFORMS needs one, or the "
             "release would publish a narrower image than it declares.")
    return digests


def spdx_documents(payload: dict) -> dict:
    """Map platform -> SPDX document, from either shape imagetools returns.

    A single-platform image reports the SBOM struct directly; a multi-platform
    one reports a map keyed by platform. Both are handled rather than one
    assumed, because the shape belongs to buildx and a release is a bad place
    to find out it changed. An unrecognised shape fails loudly, naming the keys
    that were actually there.
    """
    if "SPDX" in payload:
        return {"": payload["SPDX"]}
    docs = {
        platform: value["SPDX"]
        for platform, value in payload.items()
        if isinstance(value, dict) and "SPDX" in value
    }
    if not docs:
        fail(
            "no SPDX document in the image's SBOM attestation. imagetools "
            f"reported: {sorted(payload)}"
        )
    return docs


def write_sboms(ref: str, version: str, image: str, sbom_dir: pathlib.Path,
                dry_run: bool) -> None:
    """Read the SPDX attestations back off the pushed image, one file each."""
    raw = run(
        ["docker", "buildx", "imagetools", "inspect", f"{ref}:v{version}",
         "--format", "{{ json .SBOM }}"],
        dry_run=dry_run,
        capture=True,
    )
    if dry_run:
        print(f"+ (would write {sbom_dir}/{image}-<arch>.spdx.json per platform)")
        return

    for platform, document in spdx_documents(json.loads(raw)).items():
        arch = platform.rsplit("/", 1)[-1]
        name = f"{image}-{arch}.spdx.json" if arch else f"{image}.spdx.json"
        out = sbom_dir / name
        out.write_text(json.dumps(document, indent=2) + "\n")
        print(f"wrote {out} ({out.stat().st_size} bytes)")


def main() -> int:
    argv = sys.argv[1:]

    # `--check` is what the release-images action runs at job setup: it reports
    # a malformed `images` input while the job is still assembling, instead of
    # halfway through a release that has already analyzed commits.
    if "--check" in argv:
        images = load_images()
        names = ", ".join(entry["image"] for entry in images)
        print(f"release-images: {len(images)} image(s) to publish: {names}")
        return 0

    dry_run = "--dry-run" in argv
    build_for = ""
    if "--build-platform" in argv:
        at = argv.index("--build-platform")
        if at + 1 >= len(argv):
            fail("--build-platform needs a platform, e.g. linux/arm64")
        build_for = argv[at + 1]
        argv = argv[:at] + argv[at + 2:]
    positional = [
        arg for arg in argv
        if arg not in ("--dry-run", "--check")
    ]
    if len(positional) != 1:
        fail("usage: release-images.py <version> [--dry-run] "
             "| --build-platform <platform> <version> [--dry-run] | --check")

    version = positional[0].lstrip("v")
    major = version.split(".")[0]
    if not major.isdigit():
        fail(f"cannot read a major version from {positional[0]!r}")

    if build_for:
        return build_platform(build_for, version, dry_run)

    images = load_images()
    reg = registry()
    platforms = (
        os.environ.get("CONTAINER_PLATFORMS", "").strip() or DEFAULT_PLATFORMS
    )
    assemble = bool(os.environ.get("MERKLEYE_DIGESTS_DIR", "").strip())
    if assemble:
        built = os.environ.get("MERKLEYE_BUILT_VERSION", "").strip().lstrip("v")
        if built != version:
            fail(f"asked to release {version}, but the images were built as "
                 f"{built or '(unknown)'}. A tag landed between the dry run "
                 "that planned the build and this release; nothing was "
                 "tagged or published. Dispatch the release again.")
    oci = oci_build_args(version, dry_run)

    sbom_dir = pathlib.Path(
        os.environ.get("MERKLEYE_SBOM_DIR", "").strip() or DEFAULT_SBOM_DIR
    )
    if not dry_run:
        sbom_dir.mkdir(parents=True, exist_ok=True)

    for entry in images:
        image = entry["image"]
        ref = f"{reg}/{image}"

        if assemble:
            print(f"::group::Assemble {image} from per-platform digests")
            digests = (
                [f"sha256:<{arch_of(p.strip())}>" for p in platforms.split(",") if p.strip()]
                if dry_run else platform_digests(image, platforms)
            )
            run(assemble_argv(ref, version, major, digests), dry_run=dry_run)
        else:
            print(f"::group::Build + push {image} (with SBOM attestation)")
            run(build_argv(ref, version, major, platforms, entry, oci),
                dry_run=dry_run)
        print("::endgroup::")

        print(f"::group::SBOM files for {image}")
        write_sboms(ref, version, image, sbom_dir, dry_run)
        print("::endgroup::")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
