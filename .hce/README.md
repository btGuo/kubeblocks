# KubeBlocks on Huawei Cloud EulerOS

These recipes package **KubeBlocks 1.1.0-beta.13** on HCE **2.0** and **3.0**
for native Linux **amd64** and **arm64** Docker daemons. They preserve
`/manager` byte-for-byte, entrypoint `/manager`, working directory `/`,
and user `65532:65532`. The HCE runtime provides `sh`, `bash`, CA
certificates and common diagnostic tools. This snapshot covers the controller
image only. The upstream Dockerfile and Go source are unchanged.

## Inputs and provenance

`inputs.json` freezes both original image configurations and all uncompressed
rootfs layers, plus four single-image HCE Docker save archives. Supply the
matching archive locally; the script does not download OS archives. SHA256,
configuration, architecture, layer contents and `/etc/os-release` are checked
before loading. HCE RPM repositories in `runtime/hce-*.repo` enable GPG checks.
Base archives and original images are not included in Git.

An original image cached under its frozen configuration digest is used first.
Otherwise the script pulls `docker.io/apecloud/kubeblocks:1.1.0-beta.13` for
the selected platform and rejects different configurations or layers.
`--original-image` selects an existing local image or a registry mirror without
bypassing verification. No registry credentials are stored here.

The branch starts at upstream tag `v1.1.0-beta.13`, commit
`a1cdcfe59c34060775bf269eada250ed469acecc`. This is a candidate source reference:
**the relationship between this source commit and the original binary has
not been verified**. Packaging copies the existing binary rather than compiling
it. The root `LICENSE` continues to apply to the source; this snapshot does
not establish complete corresponding source for every binary or OS package.

`historical_images` records earlier HCE configuration and manifest/index digests
for comparison. These are historical evidence, not expected new-build digests:
RPM repositories can change. Exact RPM snapshotting is outside this recipe.

## Check and build

Run from the repository root. Python 3.9+ and its standard library suffice for
help, checks and dry runs; these require no Docker, network or filesystem writes.

```bash
./.hce/build.sh --help
./.hce/build.sh check --arch amd64 --hce-version 3.0 \
  --base-archive /path/to/hce-3.0-amd64.tar.gz
./.hce/build.sh build --arch amd64 --hce-version 3.0 \
  --base-archive /path/to/hce-3.0-amd64.tar.gz --dry-run
```

After reviewing those outputs, build on a native Linux Docker daemon:

```bash
./.hce/build.sh build --arch amd64 --hce-version 3.0 \
  --base-archive /path/to/hce-3.0-amd64.tar.gz --yes
```

HCE 3.0 is the default. Use `--hce-version 2.0` with its matching archive for
HCE 2.0, or `--arch arm64` with an ARM64 daemon/archive. A build requires
`--yes` and may pull the original, load the base, install RPMs over the
network, build images and run temporary containers. It does not deploy into
Kubernetes or push images. Standard proxy environment variables pass to Docker
without recording their values in `result.json`.

The default output tag is
`kubeblocks-hce:1.1.0-beta.13-hce<version>-<arch>-local`. Existing output tags
are rejected; use a new `--tag` to build again. Base archive tags are replaced
with unique local aliases before loading, preserving existing tags. Original,
runtime and candidate aliases are also unique and remain on the daemon.
Each run retains logs, saved archives and `result.json` in `.hce/work/`;
`--work-dir` may place them outside `.hce`. Only one build at a time may use
a given work directory. Failed runs retain evidence.

Verification checks layer hashes, copied binary hash, HCE version,
architecture, entrypoint, user, working directory, shell availability and
dynamic-library resolution. It compares original and rebuilt `/manager --help`
output in network-isolated containers. This original version prints usage and
exits **2**; that documented exit is accepted only with matching usage output.
The single expected stderr line `pflag: help requested` may appear before or
after stdout usage when Docker combines streams; its position is ignored.
These checks do not establish Kubernetes reconciliation or upgrade correctness.
`verification.json` records checks actually completed for this snapshot,
including any architecture limitations.

## Recipe checks

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s .hce/tests -v
bash -n .hce/build.sh
(cd .hce && shasum -a 256 -c SHA256SUMS)
```

`SHA256SUMS` covers tracked `.hce` files except itself. Regenerate after changing
recipes, manifests, scripts, tests or documentation. Contract tests use small
archives and mocked Docker calls. This packaging-only change does not require
Go compilation or the upstream controller integration suite.
