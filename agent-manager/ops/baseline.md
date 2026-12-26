# B01 · Deployed release and fork baseline

Use the [release lock](stack.lock.json) and [source comparison](../evidence/baseline.json) together. The release engineer owns pilot patch triage. No production support owner or on-call agreement has been assigned.

| Surface | Observed baseline | Implication |
| --- | --- | --- |
| Local cluster | Helm release pam-e237-pilot reported chart pachyderm-2.12.2 and app 2.12.2. The running pachd, etcd, pgbouncer and PostgreSQL digests matched the lock. | Use the cached chart archive and locked hashes. Recheck active image IDs and the separate Dex trust mount after upgrades. |
| Client | The installed darwin-arm64 pachctl matched the binary in the checked release ZIP. Its Go build metadata reported 1.23.1, release commit e46c75a205 and a modified working tree. | The digest pins the distributed bytes. The build flag leaves clean-source reproducibility unverified. |
| Public Go v2 client | The release and checkout e237475e99 have different src/client Git trees. Both declare Go 1.23.1. The root Go module files and protobuf sources agree. | The release passes a 1,000-entry limit to several collection helpers. The checkout removes that argument for repos, branches, projects and pipelines. Keep larger inventories out of qualification until both clients return the full expected set. |
| Source comparison | 21 paths differ. The history has 12 commits unique to the release and five unique to the checkout. Some changes were backported under distinct IDs. | Commit counts do not measure unique fixes. Compare behavior and effective manifests before substituting a fork build. |
| Restore reader | The isolated reader used a separate Go 1.24.2 host build from the release sources. | Its file verification does not qualify the fork's binaries. |

## Repeat the fork server build

Two ordinary clean clones of the [development fork](https://github.com/BOsterbuhr/pachyderm/commit/5a46d3789603f3451b8f50a3bee946eea50a28cb) produced [identical Linux ARM64 binaries](../evidence/fork-build.json) on one Darwin ARM64 host with Go 1.24.2. One compiler cache was empty and one was warm. Both builds used the same downloaded modules. The three pilot nodes run Linux ARM64. Neither binary was executed or deployed. A linked Git worktree omitted the revision in this environment and was rejected. Passing the same binary twice was also rejected.

From the standalone manager directory, use a local fork containing the pinned commit, Go 1.24.2 and Python 3.11 or later. Preload the modules from the pinned go.mod and go.sum before running offline. Keep output outside both source trees.

```sh
set -eu
umask 077
fork=$(cd ../pachyderm && pwd)
build=$(mktemp -d)
rev=5a46d3789603f3451b8f50a3bee946eea50a28cb
export GOOS=linux GOARCH=arm64 GOARM64=v8.0 CGO_ENABLED=0 GOTOOLCHAIN=local GOPROXY=off
for copy in first second
do
  git clone --no-checkout "$fork" "$build/$copy"
  (
    cd "$build/$copy"
    git checkout --detach "$rev"
    test -z "$(git status --porcelain)"
    GOCACHE="$build/cache-$copy" go build -p 5 -mod=readonly -trimpath -buildvcs=true \
      -o "$build/$copy-pachd" ./src/server/cmd/pachd
    test -z "$(git status --porcelain)"
  )
done
python3 -I -B -S ops/check-fork-build.py "$build/first-pachd" "$build/second-pachd" > "$build/report.json"
diff -u evidence/fork-build.json "$build/report.json"
```

The checker verifies Go metadata and the pinned hash. The operator must still establish build provenance. Both local outputs used the default development application version `0.0.0`. They cannot satisfy the live client pin to 2.12.2. Before any pilot replacement, qualify a separately identified fork image, explicit client compatibility policy, issuer trust mount, backup and rollback in isolation. No result here establishes equivalence to the upstream release or grants deployment authority.

## Reproduce the restricted fork image

The [local ARM64 image report](../evidence/fork-image.json) covers the [reviewed fork](https://github.com/BOsterbuhr/pachyderm/commit/23ebd2e584d49fcefac989a76971d35ec025db9b). Two local clones with separate, initially empty compiler caches and a shared module cache produced identical binaries and OCI archives. The binary reports `2.12.2-pam.23ebd2e584d4`. Keep that prerelease separate from the stock 2.12.2 pilot. A different revision needs an explicit review of the build pins and observer checks.

The packager verifies the [observed index](pachd-2.12.2/index.json) against [the stack lock](stack.lock.json). The [ARM64 registry manifest](pachd-2.12.2/linux-arm64.json) and Docker Desktop's uncompressed export share the same image configuration. The configuration binds the ordered, uncompressed filesystem digests. The packager removes the release server layer and adds the pinned fork executable as the sole `/pachd`. It checks the license files, Dex CSS, temporary directory and CA bundle. A local Docker run verifies the non-root entrypoint and exact version without networking. The tool removes its own test container and temporary image tag. The metadata flag is set in the image. Version mode does not start the server or evaluate its access policy.

### Offline build

Use the same Go and Python prerequisites as above. Start from the standalone manager root with a local clone of the fork, a populated module cache and the pinned Linux ARM64 release image cached in the `desktop-linux` Docker context. Use an ordinary clone for each build to preserve VCS stamping. Keep the private build directory outside either checkout.

```sh
set -eu
umask 077
fork=$(cd ../pachyderm && pwd)
build=$(mktemp -d)
rev=23ebd2e584d49fcefac989a76971d35ec025db9b
export GOOS=linux GOARCH=arm64 GOARM64=v8.0 CGO_ENABLED=0 GOTOOLCHAIN=local GOPROXY=off
for copy in first second
do
  git clone --no-checkout "$fork" "$build/$copy"
  (
    cd "$build/$copy"
    git checkout --detach "$rev"
    test -z "$(git status --porcelain)"
    GOCACHE="$build/cache-$copy" go build -p 5 -mod=readonly -trimpath -buildvcs=true \
      -ldflags="-X github.com/pachyderm/pachyderm/v2/src/version.AppVersion=2.12.2 -X github.com/pachyderm/pachyderm/v2/src/version.AdditionalVersion=-pam.23ebd2e584d4" \
      -o "$build/$copy-pam-pachd" ./src/server/cmd/pachd
    test -z "$(git status --porcelain)"
  )
done
python3 -I -B -S -W error ops/fork_image.py "$build/first-pam-pachd" "$build/second-pam-pachd" \
  --archive "$build/pachd-smoke.oci.tar" > "$build/image.json"
diff -u evidence/fork-image.json "$build/image.json"
```

The two public JSON manifests are byte-exact outputs from `docker buildx imagetools inspect --raw` on the locked release index and its Linux ARM64 child. Reformatting the files changes their digests. The test checks distinct files, hashes and build settings. Independent source checkouts and cache history remain operator responsibilities.

### Matching operator client

A prerelease server requires the same prerelease client. Do not suppress compatibility warnings. The observer checks read exact command results. The [client comparison](../evidence/fork-cli.json) used the same two clean clones on Darwin ARM64, a separate shared CLI compiler cache and the pinned Go toolchain. Public CLI dependencies missing from the local cache were fetched using the repository module checksums. The commands below assume a prefilled cache.

Run in the same shell as the image build, before deleting the scratch directory. This produces workstation binaries without touching the installed release client or opening a session.

```sh
for copy in first second
do
  (
    cd "$build/$copy"
    test "$(git rev-parse HEAD)" = "$rev"
    test -z "$(git status --porcelain)"
    GOOS=darwin GOARCH=arm64 CGO_ENABLED=0 GOCACHE="$build/cache-cli" \
      go build -p 4 -mod=readonly -trimpath -buildvcs=true \
        -ldflags="-X github.com/pachyderm/pachyderm/v2/src/version.AppVersion=2.12.2 -X github.com/pachyderm/pachyderm/v2/src/version.AdditionalVersion=-pam.23ebd2e584d4" \
        -o "$build/$copy-pam-pachctl" ./src/server/cmd/pachctl
    test -z "$(git status --porcelain)"
  )
done
python3 -I -B -S -W error ops/fork_cli.py "$build/first-pam-pachctl" "$build/second-pam-pachctl" > "$build/cli.json"
diff -u evidence/fork-cli.json "$build/cli.json"
```

The [CLI verifier](fork_cli.py) compares two distinct files, checks the recorded hash, build revision, toolchain and platform, and runs the client-only version check on a private copy with an empty configuration. It does not contact the pilot.

Only use the matching client as `bin/pachctl` in a separate authorized fork runtime. The [read probe](observer-access.md#qualify-generic-s3-object-denials) compares both build identities before assessing grants. The [write probe](observer-mutation.md#restricted-fork-mode) also requires the read result and its own fixed native helper.

### Release limits

**Do not deploy this archive.** It lacks the PostgreSQL 17 clients required by the [upstream image test](https://github.com/BOsterbuhr/pachyderm/blob/23ebd2e584d49fcefac989a76971d35ec025db9b/oci/pachd_image_test.yaml). The [locked packages](https://github.com/BOsterbuhr/pachyderm/blob/23ebd2e584d49fcefac989a76971d35ec025db9b/private/apt/apt.lock.json) for `postgresql-client-17`, `libpq5` and `postgresql-client-common` were unavailable at the pinned URLs and archive paths. Obtain hash-matching packages or review an updated package lock separately. Verify the full build, database recovery, worker and sidecar compatibility, issuer, restricted role checks and rollback in a dedicated environment. This check authorizes no deployment, licensing, staging or production change.

## Recheck the cached release

Run in the standalone manager directory with Python 3.11+, Git and Go. The comparison reads the two exact Git revisions including tag v2.12.2, the cached archives and local pachctl. It does not rebuild or activate a server. The resulting JSON contains only public identifiers and file digests.

```sh
python3 -I -B -S ops/compare-baseline.py --checkout ../pachyderm --runtime .runtime | diff -u evidence/baseline.json -
```
