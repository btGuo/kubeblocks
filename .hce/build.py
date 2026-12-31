#!/usr/bin/env python3
"""Package the frozen KubeBlocks binary on a native HCE Docker runtime (stdlib only)."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid

ROOT = Path(__file__).resolve().parent
DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
ARTIFACTS = ("manager",)


class BuildError(Exception):
    pass


def hash_stream(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def sha256(path):
    with Path(path).open("rb") as stream:
        return hash_stream(stream)


def json_file(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def member_name(name):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts:
        raise BuildError("Unsafe archive path: " + name)
    return path.as_posix()


def image_archive(path, arch, expected=None, version=None):
    """Verify Docker save config and every uncompressed layer without extraction."""
    with tarfile.open(path, "r:*") as archive:
        members = {}
        for member in archive.getmembers():
            name = member_name(member.name)
            if name in members:
                raise BuildError("Duplicate archive path: " + name)
            members[name] = member

        def regular(name):
            member = members.get(member_name(name))
            if member is None or not member.isfile():
                raise BuildError("Missing regular archive file: " + name)
            return archive.extractfile(member)

        with regular("manifest.json") as stream:
            entries = json.load(stream)
        if not isinstance(entries, list) or len(entries) != 1:
            raise BuildError("Docker save archive must contain exactly one image")
        entry = entries[0]
        if not isinstance(entry, dict) or not isinstance(entry.get("Config"), str):
            raise BuildError("Invalid Docker save manifest")
        with regular(entry["Config"]) as stream:
            raw = stream.read()
        config_hash = hashlib.sha256(raw).hexdigest()
        if PurePosixPath(entry["Config"]).name not in (config_hash, config_hash + ".json"):
            raise BuildError("Archive config filename does not match its digest")
        config = json.loads(raw)
        if config.get("os") != "linux" or config.get("architecture") != arch:
            raise BuildError("Archive architecture is not linux/" + arch)
        layers = entry.get("Layers")
        if (not isinstance(layers, list) or not layers
                or any(not isinstance(name, str) for name in layers)
                or len(set(layers)) != len(layers)):
            raise BuildError("Invalid or empty archive layer list")
        diff_ids, artifacts, os_release = [], {}, ""
        # Distroless originals may symlink os-release; only HCE images need this check.
        wanted = set(ARTIFACTS) | ({"etc/os-release"} if version else set())
        for name in layers:
            with regular(name) as stream:
                diff_ids.append("sha256:" + hash_stream(stream))
                stream.seek(0)
                with tarfile.open(fileobj=stream, mode="r|") as layer:
                    for member in layer:
                        relative = member_name(member.name)
                        # Respect whiteouts for the small set of files we inspect.
                        parent = PurePosixPath(relative).parent
                        basename = PurePosixPath(relative).name
                        if basename.startswith(".wh."):
                            if basename == ".wh..wh..opq":
                                removed = {p for p in wanted if parent in PurePosixPath(p).parents}
                            else:
                                target = (parent / basename[4:]).as_posix()
                                removed = {p for p in wanted if p == target or p.startswith(target + "/")}
                            for target in removed:
                                artifacts.pop(target, None)
                                if target == "etc/os-release":
                                    os_release = ""
                        if relative not in wanted:
                            continue
                        if not member.isfile():
                            raise BuildError("Inspected image file is not regular: /" + relative)
                        with layer.extractfile(member) as content:
                            if relative == "etc/os-release":
                                os_release = content.read().decode("utf-8")
                            else:
                                artifacts[relative] = hash_stream(content)
        if config.get("rootfs", {}).get("diff_ids") != diff_ids:
            raise BuildError("Archive layer content does not match config diff_ids")
        result = {
            "archive_sha256": sha256(path),
            "config_digest": "sha256:" + config_hash,
            "diff_ids": diff_ids,
            "architecture": arch,
            "artifacts": artifacts,
        }
        if expected:
            for key in ("archive_sha256", "config_digest", "diff_ids"):
                if key in expected and result[key] != expected[key]:
                    raise BuildError("Archive does not match frozen " + key)
        if version:
            fields = dict(line.split("=", 1) for line in os_release.splitlines() if "=" in line)
            if (fields.get("ID", "").strip("\"'") != "hce"
                    or fields.get("VERSION_ID", "").strip("\"'") != version):
                raise BuildError("Archive is not Huawei Cloud EulerOS " + version)
            result["hce_version"] = version
        runtime = config.get("config") or {}
        result["entrypoint"] = runtime.get("Entrypoint")
        result["user"] = runtime.get("User", "")
        result["working_dir"] = runtime.get("WorkingDir", "")
        return result


def verify_snapshot(root=ROOT):
    entries = {}
    for line in (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, relative = line.split("  ", 1)
        path = (root / relative).resolve()
        if (root.resolve() not in path.parents or relative in entries
                or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or sha256(path) != digest):
            raise BuildError("Recipe checksum failed: " + relative)
        entries[relative] = digest
    files = {p.relative_to(root).as_posix() for p in root.rglob("*")
             if p.is_file() and p.name != "SHA256SUMS"
             and p.relative_to(root).parts[0] != "work" and "__pycache__" not in p.parts}
    if files != set(entries):
        raise BuildError("SHA256SUMS does not cover the recipe file list")
    data = json_file(root / "inputs.json")
    if data.get("schema_version") != 1:
        raise BuildError("Unsupported input manifest schema")
    for arch in ("amd64", "arm64"):
        source = data["original_images"][arch]
        for image in (source, data["bases"]["2.0"][arch], data["bases"]["3.0"][arch]):
            if (not DIGEST.fullmatch(image["config_digest"]) or not image["diff_ids"]
                    or any(not DIGEST.fullmatch(d) for d in image["diff_ids"])):
                raise BuildError("Invalid frozen image digest")
        for version in ("2.0", "3.0"):
            recipe = root / "recipes" / version / arch / "Dockerfile"
            if not recipe.is_file():
                raise BuildError("Missing architecture recipe: " + str(recipe))
    return data


def docker(args, log=None, required=True):
    env = os.environ.copy()
    env.setdefault("DOCKER_BUILDKIT", "0")
    command = ["docker"] + args
    if log:
        with Path(log).open("w", encoding="utf-8") as stream:
            proc = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT, env=env)
        output = Path(log).read_text(encoding="utf-8", errors="replace")
    else:
        proc = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, env=env)
        output = proc.stdout
    if required and proc.returncode:
        raise BuildError("Docker command failed: " + " ".join(command[:3]) + "\n" + output[-3000:])
    return proc.returncode, output


def inspect(reference):
    code, output = docker(["image", "inspect", reference], required=False)
    return None if code else json.loads(output)[0]


def load_base(path, alias, destination):
    """Replace archive tags before loading so existing daemon tags stay intact."""
    with tarfile.open(path, "r:*") as source, tarfile.open(destination, "w") as target:
        for member in source:
            name = member_name(member.name)
            if name == "repositories":
                continue
            stream = source.extractfile(member) if member.isfile() else None
            if name == "manifest.json":
                manifest = json.load(stream)
                stream.close()
                manifest[0]["RepoTags"] = [alias]
                raw = json.dumps(manifest).encode("utf-8")
                member = tarfile.TarInfo("manifest.json")
                member.size = len(raw)
                stream = io.BytesIO(raw)
            try:
                target.addfile(member, stream)
            finally:
                if stream:
                    stream.close()
    docker(["image", "load", "--input", str(destination)])


def verify_manager_help(original, candidate, run):
    """The frozen manager prints usage and exits 2 for --help."""
    outputs = []
    for name, reference in (("original", original), ("candidate", candidate)):
        code, output = docker(["run", "--rm", "--network", "none", reference, "--help"],
                              run / (name + "-help.log"), required=False)
        lines = [line.rstrip() for line in output.strip().splitlines()]
        # Docker multiplexes stdout usage and stderr diagnostics in either order.
        diagnostic = "pflag: help requested"
        normalized = "\n".join(line for line in lines if line != diagnostic)
        if (code != 2 or lines.count(diagnostic) != 1
                or "Usage of /manager:" not in normalized or "--apps" not in normalized):
            raise BuildError(name + " manager --help did not match the frozen CLI contract")
        outputs.append(normalized)
    if outputs[0] != outputs[1]:
        raise BuildError("Built manager --help differs from the original")
    return {"status": "passed", "exit_code": 2,
            "stderr_diagnostic": diagnostic,
            "output_sha256": hashlib.sha256(outputs[0].encode("utf-8")).hexdigest()}


def build(args, data, base):
    # Keep check/dry-run usable on macOS without Docker or fcntl operations.
    import fcntl

    _, server = docker(["info", "--format", "{{.OSType}}/{{.Architecture}}"])
    server = server.strip()
    aliases = {"linux/x86_64": "linux/amd64", "linux/aarch64": "linux/arm64"}
    if aliases.get(server, server) != "linux/" + args.arch:
        raise BuildError("A native linux/" + args.arch + " Docker daemon is required; got " + server)
    work = args.work_dir.resolve()
    if work == ROOT or (ROOT in work.parents and work != ROOT / "work" and ROOT / "work" not in work.parents):
        raise BuildError("Use .hce/work or a work directory outside .hce")
    work.mkdir(parents=True, exist_ok=True)
    with (work / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BuildError("Another build is using this work directory") from error
        if inspect(args.tag):
            raise BuildError("Output tag already exists; choose a new --tag: " + args.tag)
        run = Path(tempfile.mkdtemp(prefix="hce-" + args.hce_version + "-" + args.arch + "-", dir=work))
        print("Build logs and verification: " + str(run), flush=True)
        suffix = uuid.uuid4().hex
        tags = {kind: "kubeblocks-hce/" + kind + ":" + suffix
                for kind in ("base", "original", "runtime", "candidate")}
        source = data["original_images"][args.arch]
        reference = args.original_image or source["config_digest"]
        original = inspect(reference)
        if original is None:
            reference = args.original_image or source["reference"]
            docker(["pull", "--platform", "linux/" + args.arch, reference], run / "pull.log")
            original = inspect(reference)
        if (original is None or original["Id"] != source["config_digest"]
                or original.get("Os") != "linux" or original.get("Architecture") != args.arch
                or original.get("RootFS", {}).get("Layers") != source["diff_ids"]):
            raise BuildError("Original image does not match frozen configuration and layers")
        docker(["image", "save", "--output", str(run / "original.tar"), original["Id"]])
        original_info = image_archive(run / "original.tar", args.arch, source)
        if set(original_info["artifacts"]) != set(ARTIFACTS):
            raise BuildError("Original image is missing /manager")
        docker(["image", "tag", original["Id"], tags["original"]])
        load_base(args.base_archive, tags["base"], run / "base-load.tar")
        if inspect(tags["base"])["Id"] != base["config_digest"]:
            raise BuildError("Loaded base config does not match verified archive")
        context = run / "runtime"
        context.mkdir()
        shutil.copy2(ROOT / "runtime" / "Dockerfile", context / "Dockerfile")
        shutil.copy2(ROOT / "runtime" / ("hce-" + args.hce_version + ".repo"), context / "hce.repo")
        common = ["build", "--pull=false", "--network", "host"]
        for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "no_proxy", "NO_PROXY"):
            common += ["--build-arg", name]
        print("Building HCE runtime...", flush=True)
        docker(common + ["--build-arg", "HCE_BASE=" + tags["base"], "--tag", tags["runtime"],
                         str(context)], run / "runtime.log")
        print("Copying the frozen KubeBlocks artifacts...", flush=True)
        recipe = ROOT / "recipes" / args.hce_version / args.arch
        docker(common + ["--build-arg", "ORIGINAL_IMAGE=" + tags["original"],
                         "--build-arg", "HCE_RUNTIME=" + tags["runtime"],
                         "--tag", tags["candidate"], str(recipe)], run / "image.log")
        docker(["image", "save", "--output", str(run / "candidate.tar"), tags["candidate"]])
        candidate = image_archive(run / "candidate.tar", args.arch, version=args.hce_version)
        if (candidate["artifacts"] != original_info["artifacts"]
                or candidate["entrypoint"] != ["/manager"] or candidate["user"] != "65532:65532"
                or candidate["working_dir"] != "/"
                or candidate["diff_ids"][:len(base["diff_ids"])] != base["diff_ids"]):
            raise BuildError("Built image changed artifacts, runtime contract, or base layers")
        docker(["run", "--rm", "--network", "none", "--entrypoint", "/bin/sh", tags["candidate"],
                "-ec", "test \"$(id -u):$(id -g)\" = 65532:65532; cat /etc/os-release; command -v bash; command -v sh"], run / "shell.log")
        code, loader = docker(["run", "--rm", "--network", "none", "--entrypoint", "/usr/bin/ldd",
                               tags["candidate"], "/manager"], run / "ldd.log", required=False)
        static = "not a dynamic executable" in loader or "statically linked" in loader
        if "not found" in loader or (code and not static):
            raise BuildError("Built binary has unresolved runtime libraries: " + loader)
        help_result = verify_manager_help(tags["original"], tags["candidate"], run)
        if inspect(args.tag):
            raise BuildError("Output tag appeared during build; choose a new --tag")
        docker(["image", "tag", tags["candidate"], args.tag])
        result = {
            "schema_version": 1, "status": "passed", "hce_version": args.hce_version,
            "architecture": args.arch, "image": args.tag, "image_id": candidate["config_digest"],
            "recipe_checksums_sha256": sha256(ROOT / "SHA256SUMS"),
            "base": base, "original": original_info, "built": candidate,
            "verification": {"shell": "passed", "dynamic_libraries": "passed",
                             "manager_help": help_result, "kubernetes_integration": "not run",
                             "source_binary_relationship": "unverified"},
        }
        (run / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        return {"status": "passed", "image": args.tag, "image_id": candidate["config_digest"],
                "result": str(run / "result.json")}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "build"), help="check is read-only; build requires --yes")
    parser.add_argument("--arch", required=True, choices=("amd64", "arm64"))
    parser.add_argument("--hce-version", choices=("2.0", "3.0"), default="3.0")
    parser.add_argument("--base-archive", required=True, type=Path, help="frozen, single-image HCE Docker save tar[.gz]")
    parser.add_argument("--original-image", help="optional local image or registry reference; frozen digests are enforced")
    parser.add_argument("--tag", help="unused local output tag; no push is performed")
    parser.add_argument("--work-dir", type=Path, default=ROOT / "work", help="build logs/archives (default: .hce/work)")
    boundary = parser.add_mutually_exclusive_group()
    boundary.add_argument("--dry-run", action="store_true", help="read-only build plan; no Docker, network, or writes")
    boundary.add_argument("--yes", action="store_true", help="allow image pull/load/build and temporary containers")
    args = parser.parse_args(argv)
    if args.command == "check" and (args.yes or args.dry_run):
        parser.error("check is read-only and does not accept --yes or --dry-run")
    if args.command == "build" and not (args.yes or args.dry_run):
        parser.error("review check/build --dry-run, then use build --yes")
    args.tag = args.tag or "kubeblocks-hce:1.1.0-beta.13-hce" + args.hce_version + "-" + args.arch + "-local"
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*", args.tag)
            or ":" not in args.tag.rsplit("/", 1)[-1]):
        parser.error("--tag must be a Docker image name with an explicit tag")
    try:
        data = verify_snapshot()
        base = image_archive(args.base_archive, args.arch, data["bases"][args.hce_version][args.arch], args.hce_version)
        plan = {
            "status": "local inputs verified", "mode": args.command if not args.dry_run else "dry-run",
            "hce_version": args.hce_version, "architecture": args.arch, "base": base,
            "original": data["original_images"][args.arch], "output_image": args.tag,
            "original_verification": "performed before build; check does not contact Docker or registries",
            "build_effects": ["verify/pull original", "load base under a unique tag", "build runtime and image",
                              "run shell, ldd and manager --help in temporary network-isolated containers",
                              "write logs and result.json"],
        }
        if args.command == "build" and args.yes:
            plan = build(args, data, base)
        print(json.dumps(plan, indent=2))
        return 0
    except (BuildError, OSError, ValueError, KeyError, TypeError, tarfile.TarError) as error:
        print("ERROR: " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
