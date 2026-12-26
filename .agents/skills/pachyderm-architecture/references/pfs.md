# PFS commits, files and storage

Verified at `e237475e9910a2d6299d7d2c3d6fc3b9a8f28f0b`.

## Trace a commit through the graph

A branch points to a commit. Its parent records history, while direct provenance records the input commits it depends on. The [commit key](../../../../src/internal/pfsdb/pfsdb.go#L79) is `project/repo.type@setID`. Multiple repositories can share a set ID. PostgreSQL also assigns each [commit row](../../../../src/internal/pfsdb/commits.go#L244) an integer ID.

[startCommit](../../../../src/server/pfs/server/server_commit.go#L139) checks permission, creates a user commit, advances the branch head and queues propagation. The parent defaults to the previous head. [linkParent](../../../../src/server/pfs/server/server_commit.go#L241) requires an existing parent to have entered finishing, even if validation is still running.

**Downstream jobs can exist before the first upload.** Inside the [write transaction](../../../../src/internal/transactionenv/env.go#L335), [Finish](../../../../src/internal/transactionenv/txncontext/context.go#L137) runs PFS propagation and repository validation before PPS propagation. [propagateBranches](../../../../src/server/pfs/server/server_branch.go#L43) creates downstream automatic commits in dependency order using the same set ID. It skips edges marked `Never` and spout branches with only spec provenance. [propagateJobs](../../../../src/server/pps/server/api_server.go#L3409) creates eligible jobs. Transform workers [wait for inputs and check errors](../../../../src/server/worker/pipeline/transform/registry.go#L512).

Public [commit set inspection](../../../../src/server/pfs/server/server_commit_set.go#L19) can include older upstream commits through [recursive provenance](../../../../src/internal/pfsdb/commit_provenance.go#L31). Job creation requests only the current set.

## Follow a write

[pachctl put file](../../../../src/server/pfs/cmds/cmds.go#L1605) uses the internal Go client. [NewModifyFileClient](../../../../src/internal/client/pfs_file.go#L122) sends `SetCommit` first. [PutFile](../../../../src/internal/client/pfs_file.go#L177) sends a deletion for the path and datum unless appending, then streams additions. [ModifyFile](../../../../src/server/pfs/server/api_server.go#L604) consumes the stream through an unordered writer.

- **Open commit.** [withCommitUnorderedWriter](../../../../src/server/pfs/server/server_file.go#L177) attaches the closed writer’s fileset and leaves the commit open. [modifyFile](../../../../src/server/pfs/server/server_file.go#L58) rejects a new write targeting an explicit commit ID once finishing starts.
- **Branch target.** An open head receives the changes. For a missing branch or closed head, [oneOffModifyFile](../../../../src/server/pfs/server/server_file.go#L95) prepares the fileset first, then starts a commit, attaches the fileset and requests finishing in one transaction.

The [unordered writer](../../../../src/internal/storage/fileset/unordered_writer.go#L49) flushes bounded buffers into layers with additive and deletion indexes. [Writer.Add](../../../../src/internal/storage/fileset/writer.go#L68) batches small files. Larger inputs use [content-defined chunks](../../../../src/internal/storage/chunk/chunker.go#L33) independent of gRPC message boundaries. [Storage initialization](../../../../src/internal/storage/server.go#L64) wires PostgreSQL metadata to blob storage. The [chunk client](../../../../src/internal/storage/chunk/client.go#L57) reuses live uploaded chunks. [AddFileSetTx](../../../../src/server/pfs/server/commit_store.go#L69) inserts a diff, invalidates the cached total and pins the diff through a non-expiring tracker reference.

## Finish and read

The [FinishCommit RPC](../../../../src/server/pfs/server/api_server.go#L292) calls [finishCommit](../../../../src/server/pfs/server/server_commit.go#L261) to record `finishing_time`. The [PFS master](../../../../src/server/pfs/server/master.go#L303) watches for this change, retries processing and skips compaction for already errored commits. Normally it compacts the diff before the total, [validates paths](../../../../src/internal/storage/fileset/validator.go#L49), records size and errors, then marks completion. [Level-based compaction](../../../../src/internal/storage/fileset/compaction.go#L124) can retain multiple layers. [READY](../../../../src/server/pfs/server/server_commit.go#L388) waits for direct inputs to finish. FINISHED refers to the selected commit itself. After [WaitCommit](../../../../src/internal/client/pfs.go#L201), check `CommitInfo.Error`. Successful completion also evaluates [conditional branch triggers](../../../../src/server/pfs/server/master_trigger.go#L19).

[openCommit](../../../../src/server/pfs/server/server_commit.go#L902) waits during finishing. [getFileset](../../../../src/server/pfs/server/server_file.go#L613) uses the saved total for successful finished commits. Otherwise it combines the nearest error-free ancestor’s finished total with [ordered diffs](../../../../src/server/pfs/server/commit_store.go#L184). An unfinished base raises an error. [Open](../../../../src/internal/storage/fileset/storage.go#L122) merges layers on demand. [GetFile](../../../../src/server/pfs/server/api_server.go#L649) selects one file and streams bytes reconstructed from its [chunk references](../../../../src/internal/storage/fileset/reader.go#L103).

## Check retention and failures

Deleting a path can leave earlier snapshots readable. [Tracker GC](../../../../src/internal/storage/track/postgres_tracker.go#L221) selects expired objects with no incoming references. The [chunk deleter](../../../../src/internal/storage/chunk/client.go#L304) tombstones chunks. [Chunk GC](../../../../src/internal/storage/chunk/gc.go#L51) later removes each generation’s blob and row. Check [both GC periods](../../../../src/server/pfs/server/master.go#L62) and live references before diagnosing a leak.

For missing writes, check stream closure and the resolved head in [TestPutFileAtomic](../../../../src/server/pfs/server/testing/server_test.go#L6061) and [TestPutFileIntoOpenCommit](../../../../src/server/pfs/server/testing/server_test.go#L1164). For stalled work, compare input and output states in [TestWaitCommitSet](../../../../src/server/pfs/server/testing/server_test.go#L3663), then inspect [TestCompaction](../../../../src/server/pfs/server/testing/server_test.go#L6862) and [TestGC](../../../../src/internal/storage/fileset/gc_test.go#L14). Inspect database and Docker fixtures before running these tests.
