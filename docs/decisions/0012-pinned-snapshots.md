# ADR: pin one published snapshot for each read

Proposed on 2 January 2027 for [#201](https://github.com/jtouley/covenant/issues/201) and [#202](https://github.com/jtouley/covenant/issues/202).
Builds on the [decision on typed operations](https://github.com/jtouley/covenant/blob/d97b63bc5f7b4335f5fddd3b11caa20bfa9bfd9e/docs/decisions/0007-typed-operations.md).

## The fault it prevents

A reader can open orders before a switch and lines afterwards. Both files are valid and the result belongs to neither build.

## Decision

Publish an immutable set of tables identified by one build ID. External consumers can use the
[existing Parquet copies](../copies.md) without taking on the job of running dbt. Keep DuckDB as
the execution engine for this work. A reader pins one publication for the whole query or import.

1. Resolve the served pointer once. Identify the build, its manifest, table identities, contract
   versions and permitted files. Check that the manifest belongs to that build. If the store cannot
   establish a complete, authorised publication, refuse the read.
2. Bind every input to that snapshot. Check the required files against their recorded integrity
   information. A directory listing can include drafts, earlier releases and withdrawn files.
   A build ID by itself grants no access.
3. Hold the inputs for the read where the store permits it. If a required file disappears or
   verification fails, fail the read. A retry starts with a fresh pin. An importing database stages
   all tables and exposes them together only after verification.

Finish writing and verifying the snapshot before moving the served pointer. Serialize publication
per lake. Under the publication lock, check that the baseline used for the decision is still current.
A stale writer must revalidate or stop. Where the storage cannot coordinate writers, require a single
publisher. A concurrent build may prepare its own files in isolation. The switch and its log must
agree on recovery before another publication proceeds.

## Example

Build A has order 1 and a line worth 7.50. B adds order 2 and a line worth 2.50. Switch after the
reader opens orders. Its lines must still come from A. The next read sees both orders. A rollback
moves the pointer for subsequent reads. Access restrictions and required removals take precedence
over a pin. Stop a read if it can no longer legally use its inputs.

## Consequences and migration

Resolving the newest file separately for each table would allow mixed builds. Pinning costs retention
space or failed reads during cleanup. Document that trade-off for each supported store.
Test interrupted uploads, cleanup, rollback, private tables and two writers against a synthetic lake.
Verify decimals, timestamps and keys in an external consumer before claiming support for that path.
The capacity experiment in #202 determines safe operating guidance.
