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

## Recheck the cached release

Run in the standalone manager directory with Python 3.11+, Git and Go. The comparison reads the two exact Git revisions including tag v2.12.2, the cached archives and local pachctl. It does not rebuild or activate a server. The resulting JSON contains only public identifiers and file digests.

```sh
python3 -I -B -S ops/compare-baseline.py --checkout ../pachyderm --runtime .runtime | diff -u evidence/baseline.json -
```
