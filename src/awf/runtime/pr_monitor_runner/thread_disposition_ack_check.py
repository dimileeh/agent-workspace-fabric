"""Runner step: the one-time check of a bot reply after AWF's marker (#1138, D1; #1238).

The disposition gate flags a thread whose opening bot replied after AWF's
disposition (:mod:`~.thread_disposition_ack`) and re-polls. This step runs on the
next poll, before ``decide()``, where no merge lock is held. For each flagged
thread it re-reads that one thread, and judges each of the bot's comments with no
judgment yet: a reply that plainly concurs
(:func:`~.thread_disposition_ack.is_bot_concurrence`) is ``ACKNOWLEDGES`` without
the agent; any other runs a judgment-only agent check. The judgment (``ACKNOWLEDGES``,
``NEW_POINT``, or ``UNJUDGED`` when the adapter is hosted, the reply is too long to
quote whole, or the agent failed, answered unusably or changed the worktree) is
persisted at once, so a restart cannot re-run it, and gets one reason-coded log
line and one audit event without any comment body. A hosted adapter is never
asked: its run publishes to the PR head, which a local rollback cannot undo. The
check runs only on a clean worktree, and anything the agent changed there is
rolled back at once, so the fallback's repair can start. A
check is recorded ``UNJUDGED`` before the agent starts, so even a crash mid-run
cannot repeat it; only a provider failure, which goes to the monitor's provider
recovery like every other agent run, leaves it pending for a later poll. A
thread whose re-read keeps failing gives up after
:data:`~.thread_disposition_ack.MAX_ACK_REFETCH_FAILURES` polls.
AWF posts no reply and reopens nothing here: the gate's next audit certifies an
acknowledgement, and anything else takes the bounded fallback reopen.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

from awf.adapters.base import AgentRunError
from awf.common.commands import AsyncCommandRunner, CommandResult
from awf.common.compose_exec import ComposeExecCleanupError
from awf.common.forge_errors import ForgeClientError
from awf.common.forge_thread_audit import AuditedThreadComment
from awf.common.github_client import RepoRef
from awf.common.work_slot import hold_work_slot
from awf.node.git_manager import git_env_without_object_lookup_overrides
from awf.runtime.git_index_hide_flags import clear_index_hide_flags_via_run_git
from awf.runtime.logs import WorkspaceLogSink
from awf.runtime.monitor_state_keys import _disposition_ack_key, _disposition_ack_pending_key
from awf.runtime.pr_monitor import MonitorState
from awf.runtime.pr_monitor_runner.comment_verdict_residue import (
    _residue_fingerprint_nested_scan_budget,
)
from awf.runtime.pr_monitor_runner.comment_verdict_residue_fingerprint import (
    _hash_ignored_residue_identity,
    _ignored_paths_from_status_stdout,
)
from awf.runtime.pr_monitor_runner.comment_verdict_residue_fingerprint_git_config import (
    _gitfile_target_path_without_follow,
    _open_snapshotted_git_dir_for_restore,
    _restore_worktree_git_linkage,
    _snapshot_outer_gitfile_text,
    _write_local_git_config_file_at,
)
from awf.runtime.pr_monitor_runner.comment_verdict_residue_io import (
    _open_worktree_regular_file_under_root,
    _read_opened_regular_file_snapshot,
    _read_worktree_regular_text_at,
    _residue_regular_hash_budget,
)
from awf.runtime.pr_monitor_runner.constants import _AUDIT_COMMENT_RESOLUTION_EVENT
from awf.runtime.pr_monitor_runner.git_utils import (
    git_pinned_worktree_command,
    git_worktree_command,
)
from awf.runtime.pr_monitor_runner.helpers import _redact_and_truncate_forge_error
from awf.runtime.pr_monitor_runner.logging import _log
from awf.runtime.pr_monitor_runner.path_parsing import _untracked_paths_from_porcelain_z
from awf.runtime.pr_monitor_runner.thread_disposition import (
    REVIEW_THREAD_DISPOSITION_ACK_CHECK_FAILED,
    REVIEW_THREAD_DISPOSITION_ACK_NEW_POINT,
    REVIEW_THREAD_DISPOSITION_ACKNOWLEDGED,
    DispositionClass,
    disposition_marker_class,
)
from awf.runtime.pr_monitor_runner.thread_disposition_ack import (
    ACKNOWLEDGES,
    MAX_ACK_REFETCH_FAILURES,
    NEW_POINT,
    UNJUDGED,
    AckJudgment,
    ack_check_prompt,
    ack_refetch_failures,
    ack_reply_fits,
    acknowledgement_view,
    comment_identity,
    is_bot_concurrence,
    parse_ack_answer,
    read_ack_judgment,
    record_ack_judgment,
)
from awf.runtime.pr_monitor_runner.types import (
    ProviderRecoveryAuthError,
    ProviderRecoveryFallbackError,
    ProviderRecoveryRetryError,
    _MonitorAgentRuntimeOwnershipRepairFailedError,
    _MonitorAgentServiceRecoveryFailedError,
    _MonitorAgentServiceRecoverySupersededError,
    _MonitorHeadObjectMissingError,
    _MonitorMirrorHooksPathRepairFailedError,
)
from awf.runtime.validation_worktree import is_under_agent_runtime_root
from awf.runtime.worktree_writer_lock import hold_exclusive_worktree_writer_lock

_AUDIT_ACTION = "review_thread_disposition_ack_check"
_LOG_SOURCE = "disposition_ack"
_PROBE_TIMEOUT_SECONDS = 60.0
# Provider recovery owns these: not a judgment of the reply, so nothing is recorded.
_PROVIDER_RECOVERY_ERRORS = (
    ProviderRecoveryRetryError,
    ProviderRecoveryFallbackError,
    ProviderRecoveryAuthError,
)
# The agent run failed for an infrastructure reason: a failed check (``UNJUDGED``).
_AGENT_INFRASTRUCTURE_ERRORS = (
    ComposeExecCleanupError,
    _MonitorHeadObjectMissingError,
    _MonitorMirrorHooksPathRepairFailedError,
    _MonitorAgentRuntimeOwnershipRepairFailedError,
    TimeoutError,
)
_DIR_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_TMP_OPEN_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
# A pre-run ignored file: its bytes, permission bits, owner and group.
_IgnoredFile = tuple[bytes, int, int, int]
_OUTCOMES: dict[str, tuple[str, str]] = {
    ACKNOWLEDGES: ("acknowledged", REVIEW_THREAD_DISPOSITION_ACKNOWLEDGED),
    NEW_POINT: ("new_point", REVIEW_THREAD_DISPOSITION_ACK_NEW_POINT),
    UNJUDGED: ("check_failed", REVIEW_THREAD_DISPOSITION_ACK_CHECK_FAILED),
}


async def judge_pending_disposition_acks(
    self: Any,
    *,
    workspace_id: str,
    repo: RepoRef,
    pr_number: int,
    state: MonitorState,
    compose_project: str,
    compose_file: Path,
    base_branch: str,
    remote_branch: str,
    monitor_log: WorkspaceLogSink | None,
) -> None:
    """Judge every bot reply the last gate flagged; a no-op when it flagged none."""
    prefix = _disposition_ack_pending_key("")
    flagged = sorted(k[len(prefix) :] for k in state.threads_addressed_ids if k.startswith(prefix))
    for thread_id in flagged:
        try:
            audit = await self._deps.gh.fetch_review_thread_audit(
                repo=repo, pr_number=pr_number, thread_id=thread_id
            )
        except ForgeClientError as exc:
            # Not a judgment: the check stays pending for the next poll, up to the
            # cap; the gate then records it failed and the fallback re-triages.
            failures = ack_refetch_failures(state, thread_id) + 1
            state.mark_addressed(_disposition_ack_pending_key(thread_id), str(failures))
            _log.warning(
                "monitor.review_thread_disposition_ack_refetch_failed",
                workspace_id=workspace_id,
                pr_number=pr_number,
                thread_id=thread_id,
                refetch_failures=failures,
                reason_code=REVIEW_THREAD_DISPOSITION_ACK_CHECK_FAILED,
                forge_reason_code=exc.reason_code,
                detail=_redact_and_truncate_forge_error(str(exc)),
            )
            if failures >= MAX_ACK_REFETCH_FAILURES:
                await self._record_pr_monitor_audit_event(
                    workspace_id=workspace_id,
                    event_type=_AUDIT_COMMENT_RESOLUTION_EVENT,
                    action=_AUDIT_ACTION,
                    outcome=_OUTCOMES[UNJUDGED][0],
                    reason_code=REVIEW_THREAD_DISPOSITION_ACK_CHECK_FAILED,
                    pr_number=pr_number,
                    status=None,
                    base_branch=base_branch,
                    remote_branch=remote_branch,
                    monitor_log=monitor_log,
                    evidence={"thread_id": thread_id, "detail": "refetch_failed"},
                )
            continue
        viewer = (audit.viewer_login or "").strip().casefold()
        thread = next((t for t in audit.threads if t.thread_id == thread_id), None)
        view = acknowledgement_view(thread, viewer=viewer) if thread and viewer else None
        if thread is not None and view is not None:
            # The marker the view certified: a concurrence must agree with its class.
            disposition_class = disposition_marker_class(
                view.current_viewer_comment_bodies[-1:], thread_id=thread_id
            )
            for comment in thread.trailing_comments:
                if read_ack_judgment(state, thread_id, comment) is not None:
                    continue
                # Recorded failed before the agent starts: at most one check, crash or not.
                record_ack_judgment(state, thread_id, comment, UNJUDGED)
                await self._persist_state(workspace_id, state)
                try:
                    judgment, detail = await _judge(
                        self,
                        workspace_id=workspace_id,
                        compose_project=compose_project,
                        compose_file=compose_file,
                        state=state,
                        reply=comment.body,
                        disposition_class=disposition_class,
                        prompt=ack_check_prompt(
                            thread.opener.body if thread.opener else "",
                            view.viewer_comment_bodies[-1],
                            comment.body,
                        ),
                    )
                except _PROVIDER_RECOVERY_ERRORS:
                    ack_key = _disposition_ack_key(thread_id, comment_identity(comment))
                    state.threads_addressed_ids.pop(ack_key, None)
                    await self._persist_state(workspace_id, state)
                    raise
                record_ack_judgment(state, thread_id, comment, judgment)
                # Saved before any further forge call or audit write: at most one check.
                await self._persist_state(workspace_id, state)
                await _record_judgment(
                    self,
                    thread_id=thread_id,
                    comment=comment,
                    judgment=judgment,
                    detail=detail,
                    workspace_id=workspace_id,
                    pr_number=pr_number,
                    base_branch=base_branch,
                    remote_branch=remote_branch,
                    monitor_log=monitor_log,
                )
                if judgment != ACKNOWLEDGES:
                    break  # the thread takes the fallback whatever its later comments say
        # Judged, or no longer eligible: the gate's next audit decides.
        state.threads_addressed_ids.pop(_disposition_ack_pending_key(thread_id), None)


async def _judge(
    self: Any,
    *,
    workspace_id: str,
    compose_project: str,
    compose_file: Path,
    state: MonitorState,
    reply: str,
    disposition_class: DispositionClass | None,
    prompt: str,
) -> tuple[AckJudgment, str]:
    """Judge the reply, deterministically when it plainly concurs, else by the agent.

    Returns the judgment and why.
    """
    if disposition_class is not None and is_bot_concurrence(
        reply, disposition_class=disposition_class
    ):
        # #1238: no agent run, so no hosted, length or worktree limit applies.
        return ACKNOWLEDGES, "concurrence"
    if self._deps.adapter.is_hosted:
        # A hosted run publishes to the PR head: never asked, the fallback re-triages.
        return UNJUDGED, "hosted_adapter"
    if not ack_reply_fits(reply):
        # The prompt would cut the reply off: a new point past the cap would go unseen.
        return UNJUDGED, "reply_truncated"
    worktree = self._worktrees_root / workspace_id
    # One writer-lock section from the snapshot through the rollback: another
    # writer's commit in between would otherwise read as the agent's and be undone.
    # The work slot is taken first, so the run never queues for one under the lock.
    async with (
        hold_work_slot(getattr(self, "_work_slot", None), "agent"),
        hold_exclusive_worktree_writer_lock(worktree),
    ):
        before = await _worktree_fingerprint(self, worktree)
        ignored = await _snapshot_ignored_files(self, worktree) if before is not None else None
        if before is None or ignored is None:
            return UNJUDGED, "worktree_probe_failed"
        if before[1]:
            # A rollback could not keep these apart from the agent's edits: a staged or
            # edited untracked file would be lost or go unseen. Do not run it.
            return UNJUDGED, "worktree_dirty"
        # The rollback's pin admits the linked mirror through this gitfile.
        _, gitfile = _snapshot_outer_gitfile_text(worktree)
        with _held_linked_commondir(worktree, gitfile) as commondir:
            linkage = (gitfile, commondir)
            try:
                result = await self._run_monitor_agent_with_service_recovery(
                    workspace_id=workspace_id,
                    compose_project=compose_project,
                    compose_file=compose_file,
                    prompt=prompt,
                    log_source=_LOG_SOURCE,
                    state=state,
                )
            except AgentRunError as exc:
                await _restore_worktree(self, workspace_id, worktree, before, linkage, ignored)
                # Provider recovery first, as for every monitor agent run: it raises a
                # ProviderRecovery* error for a 429 / quota / auth failure.
                await self._handle_provider_agent_run_error(workspace_id, exc)
                return UNJUDGED, f"agent_failed:{exc.reason_code}"
            except _AGENT_INFRASTRUCTURE_ERRORS as exc:
                await _restore_worktree(self, workspace_id, worktree, before, linkage, ignored)
                return UNJUDGED, f"agent_failed:{type(exc).__name__}"
            except (
                asyncio.CancelledError,
                _MonitorAgentServiceRecoveryFailedError,
                _MonitorAgentServiceRecoverySupersededError,
            ):
                # ``UNJUDGED`` is already saved, so a restart takes the fallback, whose
                # repair would refuse the agent's edits: roll back under the lock first.
                await _restore_worktree(self, workspace_id, worktree, before, linkage, ignored)
                raise
            if await _restore_worktree(self, workspace_id, worktree, before, linkage, ignored):
                # A judgment-only run must not touch the branch; its answer is not trusted.
                return UNJUDGED, "worktree_changed"
    answer = parse_ack_answer(result.stdout)
    if answer is None:
        return UNJUDGED, "unparseable_answer"
    return answer, "judged"


async def _worktree_fingerprint(
    self: Any,
    worktree: Path,
    pin: tuple[Path, Path] | None = None,
    *,
    clear_hide_flags: bool = True,
) -> tuple[str, str, str, str, str] | None:
    """HEAD, ``git status --porcelain -z``, git dirs, HEAD's ref and ignored content.

    Index hide flags (``assume-unchanged`` / ``skip-worktree``) are cleared
    first unless ``clear_hide_flags`` is false: a tracked file the agent flagged
    and overwrote would otherwise stay out of the status. ``None`` if a probe failed.
    """
    if clear_hide_flags and not await _clear_hide_flags(self, worktree, pin):
        return None
    outputs: list[str] = []
    for args in (
        ("rev-parse", "HEAD"),
        # Every untracked leaf, so a file added under an untracked directory shows.
        ("status", "--porcelain", "-z", "--untracked-files=all"),
        # A retargeted gitfile or ``commondir`` reads as a change, and the rollback
        # pins these pre-run directories.
        ("rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir"),
        # The branch HEAD is attached to (``HEAD`` when detached): a checkout of
        # another branch at the same commit reads as a change.
        ("rev-parse", "--symbolic-full-name", "HEAD"),
        # Ignored paths, which the status above omits: an overwritten ``.env``
        # would otherwise leave the fingerprint unchanged.
        ("status", "--porcelain", "-z", "--untracked-files=all", "--ignored=matching"),
    ):
        try:
            result = await _run_git(self, worktree, pin, *args)
        except OSError:
            return None
        if result.returncode != 0:
            return None
        outputs.append(result.stdout)
    ignored = await _ignored_content_identity(worktree, outputs[4])
    if ignored is None:
        return None
    return outputs[0], outputs[1], outputs[2], outputs[3], ignored


async def _post_run_fingerprint(
    self: Any, worktree: Path, pin: tuple[Path, Path] | None
) -> tuple[str, str, str, str, str] | None:
    """The live fingerprint after the run, its hide flags cleared only through ``pin``.

    The live ``.git`` may still name another repository, whose index the clear
    would otherwise rewrite.
    """
    if pin is not None and not await _clear_hide_flags(self, worktree, pin):
        return None
    return await _worktree_fingerprint(self, worktree, clear_hide_flags=False)


async def _clear_hide_flags(self: Any, worktree: Path, pin: tuple[Path, Path] | None) -> bool:
    """Clear the index hide flags, through ``pin`` if given; whether that succeeded."""

    async def run_git(args: list[str]) -> CommandResult:
        return await _run_git(self, worktree, pin, *args)

    try:
        return bool(await clear_index_hide_flags_via_run_git(run_git))
    except OSError:
        return False


async def _ignored_content_identity(worktree: Path, status: str) -> str | None:
    """Content identity of the ignored paths in ``status``; ``None`` if unreadable."""
    paths = sorted(
        path
        for path in _ignored_paths_from_status_stdout(status, is_z=True)
        if not is_under_agent_runtime_root(path)
    )
    try:
        with _residue_fingerprint_nested_scan_budget():
            return await asyncio.to_thread(
                _hash_ignored_residue_identity,
                worktree_path=worktree,
                ignored_paths=paths,
                git_env=git_env_without_object_lookup_overrides(),
            )
    except OSError:
        return None


async def _snapshot_ignored_files(self: Any, worktree: Path) -> dict[str, _IgnoredFile] | None:
    """Pre-run copies of the ignored files the rollback can write back; ``None`` if unprobed.

    Ignored directories and files past the regular-hash byte budgets are not
    copied: a change to them fails the check closed.
    """
    try:
        result = await _run_git(
            self, worktree, None, "status", "--porcelain", "-z", "--ignored=matching"
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    paths = [
        path
        for path in _ignored_paths_from_status_stdout(result.stdout, is_z=True)
        if not path.endswith("/") and not is_under_agent_runtime_root(path)
    ]

    def snapshot() -> dict[str, _IgnoredFile]:
        files: dict[str, _IgnoredFile] = {}
        with _residue_regular_hash_budget():
            for path in paths:
                saved = _read_ignored_file(worktree, path)
                if saved is not None:
                    files[path] = saved
        return files

    return await asyncio.to_thread(snapshot)


def _read_ignored_file(worktree: Path, path: str) -> _IgnoredFile | None:
    """An ignored regular file's bytes, mode and owner, read without following links."""
    try:
        with _open_worktree_regular_file_under_root(worktree, path) as fh:
            st = os.fstat(fh.fileno())
            data = _read_opened_regular_file_snapshot(fh)
    except OSError:
        return None
    if data is None:
        return None
    return data, stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid


def _restore_ignored_files(worktree: Path, ignored: dict[str, _IgnoredFile]) -> None:
    """Write back each pre-run ignored file the agent changed or deleted.

    Each is replaced through a fresh inode under parents opened without following
    links, so a symlink the agent left in its place is replaced, never followed.
    One that cannot be written stays changed, and the final probe fails closed.
    """
    for path, saved in ignored.items():
        if _read_ignored_file(worktree, path) == saved:
            continue
        with contextlib.suppress(OSError):
            _write_ignored_file(worktree, path, saved)


def _write_ignored_file(worktree: Path, path: str, saved: _IgnoredFile) -> None:
    data, mode, uid, gid = saved
    *parents, name = Path(path).parts
    dir_fd = os.open(worktree, _DIR_OPEN_FLAGS)
    try:
        for part in parents:
            child_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = child_fd
        tmp_name = f".{name}.{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp_name, _TMP_OPEN_FLAGS, 0o600, dir_fd=dir_fd)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                os.fchown(fh.fileno(), uid, gid)
                os.fchmod(fh.fileno(), mode)
            os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
            raise
    finally:
        os.close(dir_fd)


async def _restore_worktree(
    self: Any,
    workspace_id: str,
    worktree: Path,
    before: tuple[str, str, str, str, str],
    linkage: tuple[str | None, tuple[int, str] | None],
    ignored: dict[str, _IgnoredFile],
) -> bool:
    """Roll back whatever the check's agent changed; return whether it changed anything.

    ``before`` is clean, so resetting to its HEAD discards only the agent's
    commits and edits, and every untracked path left is one the agent added.
    The index is reset first: a hard reset deletes every index entry missing
    from HEAD, and an ignored file the agent force-added predates the run.
    The rollback runs through the pre-run git dirs, never the live ``.git``: the
    agent may have retargeted it at another repository. A gitfile the agent
    deleted, broke or retargeted is first rewritten from its pre-run text: the
    pin admits the linked mirror only through it, and a retarget to another valid
    worktree would otherwise survive the rollback. A retargeted ``commondir`` is
    rewritten too, through the git dir held open since before the run: a mirror
    holding the same branch and tree would read as clean and steer the fallback's
    repair there. HEAD is re-attached to its pre-run ref
    before the resets, which would otherwise move a branch the agent checked out.
    An ignored file the agent changed or deleted is written back from its pre-run
    copy in ``ignored``; one that was not copied (an ignored directory or an
    oversized file) cannot be restored, so the check fails closed. The live probes clear index hide flags only through the pinned pre-run git dirs.
    """
    gitfile, commondir = linkage
    relinked = False
    if gitfile is not None and _snapshot_outer_gitfile_text(worktree) != (True, gitfile):
        _restore_worktree_git_linkage(worktree, gitfile)
        relinked = True
    if commondir is not None:
        git_dir_fd, text = commondir
        if _read_worktree_regular_text_at(git_dir_fd, "commondir") != text:
            _write_local_git_config_file_at(git_dir_fd, "commondir", f"{text}\n")
            relinked = True
    head = before[0].strip()
    ref = before[3].strip()
    attach = (
        ("update-ref", "--no-deref", "HEAD", head)
        if ref == "HEAD"
        else ("symbolic-ref", "HEAD", ref)
    )
    with _pinned_git_dirs(worktree, before[2]) as pin:
        after = await _post_run_fingerprint(self, worktree, pin)
        if not relinked and after == before:
            return False
        restored = (
            pin is not None
            and await _git_ok(self, worktree, pin, *attach)
            and await _git_ok(self, worktree, pin, "reset", "-q", "--mixed", head)
            and await _git_ok(self, worktree, pin, "reset", "--hard", head)
        )
        reset = await _worktree_fingerprint(self, worktree, pin) if restored else None
        added = sorted(_untracked_paths_from_porcelain_z(reset[1])) if reset is not None else []
        if pin is not None and added:
            restored = await _git_ok(
                self, worktree, pin, "--literal-pathspecs", "clean", "-ffd", "--", *added
            )
        await asyncio.to_thread(_restore_ignored_files, worktree, ignored)
        # The live probe also fails while the gitfile still points elsewhere.
        restored = restored and await _post_run_fingerprint(self, worktree, pin) == before
    if not restored:
        # Fail closed: the fallback's repair then refuses the dirty worktree.
        _log.warning(
            "monitor.review_thread_disposition_ack_worktree_restore_failed",
            workspace_id=workspace_id,
            reason_code=REVIEW_THREAD_DISPOSITION_ACK_CHECK_FAILED,
        )
    return True


@contextlib.contextmanager
def _held_linked_commondir(worktree: Path, gitfile: str | None) -> Iterator[tuple[int, str] | None]:
    """Hold a no-follow open of the pre-run linked git dir, with its ``commondir`` text.

    Opened before the run: once ``commondir`` is retargeted, the approved roots no
    longer admit this worktree's mirror, so the git dir could not be reopened to
    restore it. ``None`` for a checkout with no gitfile or no ``commondir``.
    """
    git_dir = _gitfile_target_path_without_follow(worktree, gitfile) if gitfile else None
    if git_dir is None:
        yield None
        return
    with _open_snapshotted_git_dir_for_restore(git_dir, outer_worktree_path=worktree) as fd:
        text = _read_worktree_regular_text_at(fd, "commondir") if fd is not None else None
        yield (fd, text) if fd is not None and text else None


@contextlib.contextmanager
def _pinned_git_dirs(worktree: Path, git_dirs: str) -> Iterator[tuple[Path, Path] | None]:
    """Hold no-follow opens of the pre-run git dir and common dir.

    Yields their ``/proc/<pid>/fd/<n>`` paths, so no path swap after the open
    steers the rollback; ``None`` when either is missing or outside the
    worktree's approved roots.
    """
    paths = git_dirs.splitlines()
    if len(paths) != 2:
        yield None
        return
    with contextlib.ExitStack() as stack:
        fds = [
            stack.enter_context(
                _open_snapshotted_git_dir_for_restore(Path(path), outer_worktree_path=worktree)
            )
            for path in paths
        ]
        if fds[0] is None or fds[1] is None:
            yield None
            return
        pid = os.getpid()
        yield Path(f"/proc/{pid}/fd/{fds[0]}"), Path(f"/proc/{pid}/fd/{fds[1]}")


async def _git_ok(self: Any, worktree: Path, pin: tuple[Path, Path], *args: str) -> bool:
    """Run one pinned git command in the worktree; whether it succeeded."""
    try:
        result = await _run_git(self, worktree, pin, *args)
    except OSError:
        return False
    return bool(result.returncode == 0)


async def _run_git(
    self: Any, worktree: Path, pin: tuple[Path, Path] | None, *args: str
) -> CommandResult:
    """Run git in the worktree, through the pinned git dir and common dir if given."""
    runner = cast(AsyncCommandRunner, self._deps.runner)
    result: CommandResult
    if pin is None:
        result = await runner.run(
            git_worktree_command(worktree, *args), timeout_seconds=_PROBE_TIMEOUT_SECONDS
        )
    else:
        git_dir, common_dir = pin
        result = await runner.run(
            git_pinned_worktree_command(git_dir, worktree, *args),
            cwd=str(worktree),
            env={**os.environ, "GIT_COMMON_DIR": str(common_dir)},
            timeout_seconds=_PROBE_TIMEOUT_SECONDS,
        )
    return result


async def _record_judgment(
    self: Any,
    *,
    thread_id: str,
    comment: AuditedThreadComment,
    judgment: AckJudgment,
    detail: str,
    workspace_id: str,
    pr_number: int,
    base_branch: str,
    remote_branch: str,
    monitor_log: WorkspaceLogSink | None,
) -> None:
    """One log line and one audit event per judgment; never a comment body."""
    outcome, reason_code = _OUTCOMES[judgment]
    evidence = {
        "thread_id": thread_id,
        "comment_id": comment.comment_id,
        "comment_identity": comment_identity(comment),
        "detail": detail,
    }
    log = _log.info if judgment == ACKNOWLEDGES else _log.warning
    log(
        "monitor.review_thread_disposition_ack_check",
        workspace_id=workspace_id,
        pr_number=pr_number,
        outcome=outcome,
        reason_code=reason_code,
        **evidence,
    )
    await self._record_pr_monitor_audit_event(
        workspace_id=workspace_id,
        event_type=_AUDIT_COMMENT_RESOLUTION_EVENT,
        action=_AUDIT_ACTION,
        outcome=outcome,
        reason_code=reason_code,
        pr_number=pr_number,
        status=None,
        base_branch=base_branch,
        remote_branch=remote_branch,
        monitor_log=monitor_log,
        evidence=evidence,
    )
