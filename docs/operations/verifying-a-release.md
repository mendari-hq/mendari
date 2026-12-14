# Verifying a release

Before you run a release of Mendari, you can check that what you downloaded is what the
project published, where it was built from, and what is in it. Nothing here needs an account
or a sign-in: the package, the image and everything attached to them are public.

A release publishes two things, from one run of the project's release workflow
([`release.yml`](https://github.com/mendari-hq/mendari/blob/main/.github/workflows/release.yml))
on the release's tag:

- **the Python package** `mendari` on PyPI, as a wheel and a source distribution;
- **the image** `ghcr.io/mendari-hq/mendari-engine:v<version>` on GitHub Container Registry,
  for linux/amd64 and linux/arm64, with the image of its corresponding source beside it
  (`v<version>-sources`).

## What each release carries

| | Where it is kept | Releases |
|---|---|---|
| Provenance for each file of the package: which repository, workflow and environment published it, signed | PyPI | every release |
| A package that anyone rebuilds from the tag to the same bytes | the tag itself | every release |
| An SBOM of each architecture's image, and BuildKit's record of what the image was built from | inside the image's index | every release |
| A signature on the image, and on the image of its source | the registry, beside the image, and Sigstore's public log | after 0.2.1 |
| Signed build provenance for each: which workflow, tag, commit and run published it | the registry, beside the image, Sigstore's log, and the repository's attestations on GitHub | after 0.2.1 |

Releases up to 0.2.1 were published before images were signed. Their images are checked by
their digest and by what is inside them, and their package in full.

## One command

The release workflow ends by checking what it published, with no credential at all. The same
script checks any release, from a clone:

```bash
git clone https://github.com/mendari-hq/mendari.git
cd mendari
python3 scripts/verify_release.py --version 0.2.0
```

It needs Python 3.11 or later (it uses the standard library only),
[cosign](https://docs.sigstore.dev/cosign/system_config/installation/) 3.1.6 or later, and
Docker. For 0.2.0 it prints:

```text
mendari 0.2.0, checked with no sign-in
PyPI: https://pypi.org/project/mendari/0.2.0/
  ok        mendari-0.2.0-py3-none-any.whl  sha256:94fd097f251716df5f3369ef821e0e3d6835500735ef660afb76ae996d6ebd72  as PyPI lists it
  ok        mendari-0.2.0.tar.gz  sha256:3b3cf522cbc47f0855b2f1aec96e193cba06a914f03a480686e9a920771d103d  as PyPI lists it
  ok        mendari-0.2.0-py3-none-any.whl  provenance: published by mendari-hq/mendari, release.yml, environment pypi; signed for release.yml at refs/tags/v0.2.0
  ok        mendari-0.2.0.tar.gz  provenance: published by mendari-hq/mendari, release.yml, environment pypi; signed for release.yml at refs/tags/v0.2.0
  ok        a clean install from PyPI is that wheel; it reports 0.2.0 and passes `mendari test mendari/portal-message-agent`
ghcr.io/mendari-hq/mendari-engine:v0.2.0
  ok        index sha256:8e6168d9d982fc367f549dbf549fabd50a5356eb1a214ce1f0b84aca00fb403d, read with no sign-in: linux/amd64 and linux/arm64
  ok        an SBOM (SPDX) beside each image, inside the index: linux/amd64 and linux/arm64
  unsigned  no signature on sha256:8e6168d9d982fc367f549dbf549fabd50a5356eb1a214ce1f0b84aca00fb403d
  unsigned  no signed provenance on sha256:8e6168d9d982fc367f549dbf549fabd50a5356eb1a214ce1f0b84aca00fb403d
  ok        pulled with no sign-in (linux/arm64); the image reports 0.2.0
ghcr.io/mendari-hq/mendari-engine:v0.2.0-sources
  ok        index sha256:259af7978fb8de18b5bddc1ef784538493356238bee0393f9ef578502a9717a8, read with no sign-in: linux/amd64 and linux/arm64
  unsigned  no signature on sha256:259af7978fb8de18b5bddc1ef784538493356238bee0393f9ef578502a9717a8
  unsigned  no signed provenance on sha256:259af7978fb8de18b5bddc1ef784538493356238bee0393f9ef578502a9717a8
0.2.0 is what was released: 9 checks passed; 4 unsigned, as every release up to 0.2.1 (--require-signatures fails on them)
```

What it checks:

| Check | What passes |
|---|---|
| The package's files | PyPI lists the wheel and the source distribution and nothing else, neither is yanked, and each file PyPI serves has the sha256 PyPI lists. |
| The package's provenance | PyPI serves an attestation for each file that names it by its sha256, published by `mendari-hq/mendari`, workflow `release.yml`, environment `pypi`. cosign verifies its signature: the certificate was issued to `release.yml` run from the release's tag, for a GitHub Actions token. |
| A clean install | In a new virtual environment, `pip install mendari==<version>` from PyPI installs that very wheel; it reports the version and passes the bundled agent's behaviour tests. |
| The image's index | The registry gives it to anyone, and it holds both architectures. Its digest is the sha256 of what was served. |
| The SBOM | Each architecture's image has an SPDX document beside it in the index. |
| The signature and the provenance | For a release after 0.2.1: each is attached to the index's digest and verifies for `release.yml` at the release's tag; the provenance names that workflow, the tag and this digest. A release after 0.2.1 without them fails. A release up to 0.2.1 is reported `unsigned`. |
| The pull | `docker pull` by digest works with a Docker configuration that holds no credential, and the image reports the version. |

It exits 0 when every check passes and 1 when one fails. Its options:

| Option | For |
|---|---|
| `--dist <folder>` | The files a release run built (`gh run download <run> -n dist`): what PyPI serves must be them, byte for byte. The release workflow uses it. |
| `--require-signatures` | Fail on an unsigned image, also for a release up to 0.2.1. |
| `--expected-commit <sha>` | Require the signed provenance for the engine and corresponding source images to identify the same full Git commit. Use the independently reviewed release commit. The release workflow passes its build commit. |
| `--skip install`, `--skip pull` | Leave out the clean install (it downloads Mendari's dependencies) or the pull (it needs Docker). The output says what was left out. |
| `--attempts <n> --wait <seconds>` | Right after a release, ask again for what is not served yet, or was not reached. The run waits at most `n` - 1 times in all. A wrong answer, or cosign's verdict, is never waited for. |

## By hand: the package

**The files.** PyPI lists each file's sha256. Compare it with what you downloaded:

```bash
curl -sS https://pypi.org/pypi/mendari/0.2.0/json \
  | python3 -c 'import json, sys; [print(f["digests"]["sha256"], f["filename"]) for f in json.load(sys.stdin)["urls"]]'
```

```text
94fd097f251716df5f3369ef821e0e3d6835500735ef660afb76ae996d6ebd72 mendari-0.2.0-py3-none-any.whl
3b3cf522cbc47f0855b2f1aec96e193cba06a914f03a480686e9a920771d103d mendari-0.2.0.tar.gz
```

With Python 3.11 or later (pip finds no Mendari for an older Python):

```bash
python3 -m pip download mendari==0.2.0 --no-deps --dest downloaded                      # the wheel
python3 -m pip download mendari==0.2.0 --no-deps --no-binary mendari --dest downloaded  # the source
shasum -a 256 downloaded/*                                                              # Linux: sha256sum
```

**The provenance.** The release workflow publishes through PyPI's trusted publishing: it holds
no API token, PyPI takes the upload from that workflow's own identity, and keeps a signed
attestation of each file. The file's page on PyPI shows it under "Provenance". To verify it
yourself, with PyPI's own tool:

```bash
uvx --from pypi-attestations pypi-attestations verify pypi \
  --repository https://github.com/mendari-hq/mendari pypi:mendari-0.2.0-py3-none-any.whl
```

```text
OK: mendari-0.2.0-py3-none-any.whl
```

That checks the signature and the repository. The script above also holds the attestation to
the workflow, `release.yml`, to the environment, `pypi`, and to the release's own tag.

**Rebuild it.** The package is built from the tag and from nothing else, so you can build it
again and compare. For 0.2.0:

```bash
git clone --branch v0.2.0 --depth 1 https://github.com/mendari-hq/mendari.git mendari-0.2.0
cd mendari-0.2.0
env -u SOURCE_DATE_EPOCH uv build
shasum -a 256 dist/mendari-0.2.0*
```

```text
94fd097f251716df5f3369ef821e0e3d6835500735ef660afb76ae996d6ebd72  dist/mendari-0.2.0-py3-none-any.whl
3b3cf522cbc47f0855b2f1aec96e193cba06a914f03a480686e9a920771d103d  dist/mendari-0.2.0.tar.gz
```

These are the digests PyPI lists. Every release up to 0.2.1 (0.1.0, 0.1.1, 0.1.2, 0.2.0 and 0.2.1)
rebuilds this way to the files PyPI serves, on another machine and operating system than the one
that built them. Use uv, which builds with the Python the repository names (3.12): another Python
may compress the same files differently.

A release after 0.2.1 stamps every file in the package with the time of the tagged commit. Build
it with that time, as the release does:

```bash
SOURCE_DATE_EPOCH="$(git log -1 --format=%ct)" uv build
```

The project checks this on every change: CI builds each commit twice, once as a release does
and once in another folder, time zone, locale and umask, and fails if a byte differs
(`scripts/check_rebuild.py`). A release compares the files it is about to publish with such a
rebuild.

## By hand: the image

**The digest.** A tag can be moved; a digest names one image for good. Everything below is
about the digest of the image's index, which covers both architectures and what is attached
inside it:

```bash
VERSION=0.2.0
IMAGE=ghcr.io/mendari-hq/mendari-engine
DIGEST="$(docker buildx imagetools inspect "$IMAGE:v$VERSION" --format '{{ .Manifest.Digest }}')"
echo "$IMAGE@$DIGEST"
```

```text
ghcr.io/mendari-hq/mendari-engine@sha256:8e6168d9d982fc367f549dbf549fabd50a5356eb1a214ce1f0b84aca00fb403d
```

Run the image by that name (`./mendari-site install --image`, `MENDARI_IMAGE`, a Kubernetes
`image:` field): what you verified is then what runs.

**The signature**, for a release after 0.2.1. The release workflow signs the digest with a
certificate that Sigstore issues to that one run, for a few minutes: no signing key exists to
be stolen. The certificate names who it was issued to, and that is what you check: this
repository's `release.yml`, run from the release's tag, on a token GitHub issued.

```bash
cosign verify "$IMAGE@$DIGEST" \
  --certificate-identity "https://github.com/mendari-hq/mendari/.github/workflows/release.yml@refs/tags/v$VERSION" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

cosign prints what it verified and exits 0, or says why not. For 0.2.0, which is not signed,
it answers:

```text
Error: no signatures found
```

Use cosign 3.1.6 or later: an earlier one accepts any signed statement about the image in
place of its signature.

**The provenance**, for a release after 0.2.1. It is a signed statement, in the
[SLSA](https://slsa.dev/spec/v1.0/provenance) format, that this digest was published by a run
of `release.yml` at this tag: it names the workflow, the tag, the commit and the run. cosign
verifies it and prints it:

```bash
cosign verify-attestation "$IMAGE@$DIGEST" --type slsaprovenance1 \
  --certificate-identity "https://github.com/mendari-hq/mendari/.github/workflows/release.yml@refs/tags/v$VERSION" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

If you are signed in to GitHub with its command line, it verifies the same attestation:

```bash
gh attestation verify "oci://$IMAGE@$DIGEST" --repo mendari-hq/mendari \
  --signer-workflow mendari-hq/mendari/.github/workflows/release.yml \
  --source-ref "refs/tags/v$VERSION"
```

**The SBOM.** BuildKit scans each architecture's finished image and attaches the list of what
it found, as an SPDX document, inside the index. Since it is inside, the index's digest covers
it: a signature on the digest is a signature on the SBOM too.

```bash
docker buildx imagetools inspect "$IMAGE:v$VERSION" \
  --format '{{ json (index .SBOM "linux/amd64").SPDX }}' > sbom-amd64.spdx.json
```

For 0.2.0 that is an SPDX 2.3 document of 327 entries: the Debian and Python software in the
image, each with its version and licence. Use `linux/arm64` for the other architecture. The
source image (`v0.2.0-sources`) holds the same documents with each entry's source location,
and the source of everything in the image that a licence requires to be offered:
[`licenses/image/SOURCE.md`](https://github.com/mendari-hq/mendari/blob/main/licenses/image/SOURCE.md).

**What it was built from.** BuildKit also records, in the same place, the base images by
digest and the commit:

```bash
docker buildx imagetools inspect "$IMAGE:v$VERSION" \
  --format '{{ json (index .Provenance "linux/amd64").SLSA }}'
```

The image of the source is checked the same way: use the tag `v$VERSION-sources`.

## What this shows, and what it does not

- **Who published it, and from what.** A verified signature and provenance show that the image
  was published by the project's release workflow, run from the release's tag, at a commit you
  can read. They do not show that the code is correct or safe: that is what the review, the
  tests and the [threat model](../security/threat-model.md) are for.
- **The provenance is the publishing run's statement.** The image is built and tested in one
  job of the release run and pushed, signed and attested in another, which first checks that
  what it pushed is the archive that was tested. The provenance names the run, not each step
  of the build. In SLSA's terms this is build level 2: the statement is made and signed on
  GitHub's runners from the run's own identity, by a job whose steps could each have asked for
  the same certificate.
- **A release up to 0.2.1 has no signature.** Pin its digest from the registry over https, and
  check the package, which has had provenance since 0.1.0.
- **The signer is public.** Sigstore's log records each signature with the workflow and the
  repository it was issued to. Anyone can see that a release was signed, and when.
- **A release that fails here.** A check that could not reach PyPI, the registry or Sigstore
  says so (`was not reached`, `did not answer in full`, `cosign did not finish`): that says
  nothing about the release, so run the script again later. If a check fails for a release you
  were about to run for any other reason, do not run it, and report it as
  [SECURITY.md](https://github.com/mendari-hq/mendari/blob/main/SECURITY.md) describes.
