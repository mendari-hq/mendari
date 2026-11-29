# Recorded answers for release 0.2.0

What PyPI and GitHub Container Registry answered, with no sign-in, for Mendari 0.2.0 on
2026-11-28. `tests/test_verify_release.py` gives them to `scripts/verify_release.py` in place of
the network, so that the script is tested on what the services really send.

| File | The answer to |
|---|---|
| `pypi.json` | `GET https://pypi.org/pypi/mendari/0.2.0/json`, keeping `urls` whole and, of `info`, the name, the version and whether it is yanked. The rest (the README text, the links, the owner's account name) is left out. |
| `provenance-wheel.json`, `provenance-sdist.json` | `GET https://pypi.org/integrity/mendari/0.2.0/<file>/provenance`, as served. |
| `index.json` | `GET https://ghcr.io/v2/mendari-hq/mendari-engine/manifests/v0.2.0`, byte for byte: its sha256 is the image's digest, `8e6168d9…403d`. |
| `index-sources.json` | The same for `v0.2.0-sources`: `259af797…17a8`. |
| `attestation-amd64.json`, `attestation-arm64.json` | The two manifests that index names beside its images, each fetched by its digest: BuildKit's SBOM and provenance of one architecture. |

The registry files have no newline at their end and must keep none: the tests check each
against its digest. 0.2.0 was published before images were signed, so nothing here is a
signature. The tests make a signed release from these same answers, with what `cosign` prints
written after its real output for a signed image.

## What cosign said

`cosign.json` is what cosign 3.1.6 wrote to its standard error, with its exit code, each time it
failed, recorded on 2026-11-29 with no sign-in. Eight are its verdicts, written once it had read
what it checks and that did not verify: 0.2.1's image, which is not signed; images signed or
attested by someone else (cosign's own image, GitHub's runner image), or carrying the other kind
of statement; 0.2.1's wheel with the provenance PyPI serves for it, held to another tag or given
for another file. Five are cosign stopped short of a verdict: the registry not reached, or
Sigstore's TUF repository not reached with no root cached (every connection refused, through a
proxy on a closed port). `scripts/verify_release.py` fails a check at once on a verdict
(`VERDICTS`, the words each one holds) and asks again on anything else.
