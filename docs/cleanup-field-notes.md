# Cleanup field notes

Observations from real cleanups that the rule registry alone cannot express. Each note
records what was observed, what it means for the numbers Space Scout reports, and what a
future adapter or UI change should do about it. These notes are advisory input for rule
and policy work; they do not change the safety model.

## Reclaimed bytes can be smaller than measured bytes

Two filesystem features make a subtree look larger than the space it actually occupies:

- hard links, where several directory entries share one inode (pnpm's store and a
  project's `node_modules`, for example);
- copy-on-write clones, where APFS `clonefile` and reflink copies share extents until
  either side is written (uv materialises virtual environments this way).

`st_blocks` is reported per directory entry, so a scanner that sums it over a subtree
counts a shared inode once per link. The same tree measured by a single `du` invocation
reads lower, because `du` de-duplicates by `(device, inode)` within its walk.

Consequences for the product:

- `On disk` is accurate per path but is an upper bound for the sum of several paths that
  share storage.
- Removing 11 GB of virtual environments that were all cloned from a 1.4 GB cache can
  return almost no free space.
- The sum of selected rows must never be presented as a promise of reclaimable bytes.

Possible future work: record `(device, inode)` during a scan, attribute a shared inode to
the first path visited, and surface the sharing instead of silently reporting zero for
later rows.

## Removal from a path is not reclamation

Moving a file into the system trash changes where it lives; it does not return its blocks
to the volume. A cleanup that reports "moved 12 GB" next to "freed 0 B" has done real
work, but the space stays allocated until the trash is emptied.

The same shape appears when a shell or an agent is configured so that `rm` moves items to
the trash instead of unlinking them: the path disappears and a recursive size drops,
while free space does not move. Treat that gap as pending trash first, and only look for
filesystem lag or shared extents after the trash has been emptied and the volume has
been re-measured.

Report the free-space delta next to the moved size, and never present "moved" as if it
were "reclaimed".

## Unlinked files that are still open

A process that keeps a log open continues to hold its blocks after `rm`. Truncating the
file in place (`: > file`) releases the data and keeps the writer working.

Detection: `lsof +L1` lists unlinked files that are still open; a large entry explains
free space that did not appear after a deletion.

## Application containers on macOS

`$HOME/Library/Containers/<bundle id>/Data` holds data for sandboxed applications. Two
shapes recur in practice:

- chat and mail media, such as WeChat's
  `xwechat_files/<account>/msg/attach`, `msg/video`, and `msg/file`;
- a message database under `db_storage` that holds the user's conversation history.

Media is user content: the advice is review plus the application's own storage manager,
never a bulk directory delete. The database is protected: removing it loses history and
can leave the application unable to open existing conversations.

## Container runtimes

Docker Desktop for macOS keeps a sparse disk image under
`$HOME/Library/Containers/com.docker.docker/Data/vms`. The logical size of `Docker.raw`
is far larger than its allocated size, so `ls -lh` overstates it. `docker system df`
reports what the daemon can reclaim; `docker image prune -a` removes unused images only.
The disk image may not shrink immediately after a prune.

Advice implication: treat the VM directory as container data managed by the runtime, not
as a directory to move to the Trash.

## Package manager stores

- pnpm keeps a content-addressable store and hard-links entries into projects.
  `pnpm store prune` removes packages that no registered project references.
- uv caches wheels and clones them into virtual environments. `uv cache prune` is the
  supported command; deleting a `.venv` frees only the blocks unique to it.

Deleting a project's dependency directory without pruning the store can therefore look
successful while freeing almost nothing.

## Runtime version managers

jenv stores an absolute path into the package manager's Cellar directory inside every
shim. A Homebrew upgrade moves that directory, and the shims keep pointing at the old
one; `java` then fails with "No such file or directory" until `jenv rehash --force`
regenerates them.

Version managers install nothing themselves. A JDK is installed by a package manager or
an installer and then registered with `jenv add <home>`. A stale shim is a configuration
problem, not a cleanup target.

## Checklist for a new field report

1. Record `df -h` and `df -k` before changing anything.
2. Total the top-level directories in one traversal so hard links are not counted twice.
3. Re-measure after the filesystem settles.
4. Label each large path as user content, tool-owned cache, or database.
5. Confirm that no process still holds a deleted file (`lsof +L1`) before concluding
   that space is lost.
6. Compare the free-space delta with the moved size; a same-volume trash move shows zero
   until the trash is emptied.
