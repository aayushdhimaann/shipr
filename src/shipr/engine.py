"""Deploy orchestration: workspace (git + build) → lock → plan → confirm → execute → record.

Each step lives in its own module; this file only sequences them and owns the
success/failure bookkeeping.
"""

from __future__ import annotations

import posixpath
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from . import gitops, providers
from .config import Config, Environment
from .errors import Aborted, DeployError, LockedError, ProviderError, StateError, UnsafePath
from .executor import PlanExecutor
from .hooks import _accepts, remote_exec_available, run_local, run_remote_phase
from .models import DeployRecord, FileEntry, InProgress, Kind, Manifest
from .planner import UNVERIFIED, Op, Plan, make_plan, safe_join
from .providers import Provider, RemoteStat
from .providers.base import leftover_of
from .state import RemoteState, new_deploy_id, now_iso, whoami
from .ui import UI, plural, show_plan, show_result
from .workspace import Workspace, prepare


@dataclass(frozen=True)
class DeployOptions:
    dry_run: bool = False
    yes: bool = False  # confirm the deploy and deletions without asking
    no_delete: bool = False
    trust_new_host: bool = False
    kind: Kind = "deploy"

    def as_rollback(self) -> DeployOptions:
        return DeployOptions(**{**vars(self), "kind": "rollback"})


HASH_PROGRESS_EVERY = 50  # files per progress line while comparing with server copies


def open_provider(env: Environment, trust_new_host: bool = False,
                  confirm_host_key: Callable[[str, str], bool] | None = None) -> Provider:
    """`trust_new_host` (--trust) only allows *asking* `confirm_host_key` about an unknown
    server key; without a confirmation the key is never trusted."""
    provider = providers.get(env.provider)(env.provider_settings, trust_new_host=trust_new_host)
    provider.confirm_host_key = confirm_host_key
    provider.exec_allowed = env.ssh_exec is not False
    provider.roots = (env.remote_path, env.effective_state_path)
    return provider


def state_for(env: Environment, provider: Provider) -> RemoteState:
    """The environment's records: `state_path`, else the default beside remote_path. Records
    already at shipr 0.1's default (inside the web root) keep being used until moved."""
    root, legacy = env.effective_state_path, False
    if env.state_path is None \
            and provider.stat(posixpath.join(env.legacy_state_path, "manifest.json")):
        if provider.stat(posixpath.join(root, "manifest.json")):
            # e.g. a migration that copied the records but hasn't removed the old ones yet
            raise StateError(
                f"deploy records exist in both {root} and {env.legacy_state_path} (shipr "
                "0.1's location, inside the web root); shipr won't guess which is current. "
                f"If you moved them to {root}, delete {env.legacy_state_path}. Otherwise set "
                "`state_path` to the one to keep using.")
        root, legacy = env.legacy_state_path, True
    return RemoteState(provider, root, env.remote_path, legacy, env_name=env.name)


def default_location_warning(env: Environment, state: RemoteState) -> str | None:
    """The default sits beside remote_path, which is outside the site only when remote_path
    is the web root itself. shipr can't know the web server's document root, so it says so."""
    if env.state_path is not None or state.legacy:
        return None
    return (f"deploy records go to {state.root}, the default location beside remote_path. "
            "That is private only if your web server doesn't serve it: when remote_path is a "
            "folder inside a site (e.g. public_html/staging), the default is inside that site "
            "too. If it may be served, set `state_path` to a folder outside the web root.")


def state_warnings(env: Environment, state: RemoteState) -> list[str]:
    if state.legacy:
        return [f"deploy records are in {state.root}, inside the web root (shipr 0.1's "
                "default): anyone who can reach it over HTTP can read the manifest, history "
                "and backups, and backed-up scripts may still run. Move that folder to "
                f"{env.effective_state_path} (shipr then finds it there), or set "
                f"`state_path: {state.root}` to keep it where it is."]
    if state.inside_webroot:
        return [f"state_path {state.root} is inside the web root: deploy records and backups "
                "(including old scripts) are reachable over HTTP unless your web server denies "
                "that path. .htaccess only helps on Apache with AllowOverride; see "
                "docs/security.md."]
    return []


def parent_dirs(paths: Iterable[str]) -> set[str]:
    """Every folder above these relative paths: "a/b/c.txt" -> {"a", "a/b"}."""
    dirs: set[str] = set()
    for path in paths:
        parts = path.split("/")[:-1]
        dirs.update("/".join(parts[:i]) for i in range(1, len(parts) + 1))
    return dirs


def scan_remote(env: Environment, provider: Provider, state: RemoteState,
                managed: Iterable[str] | None = None,
                ui: UI | None = None) -> dict[str, RemoteStat]:
    """Files currently under remote_path, excluding shipr's own state dir. With `managed`
    (deploy-relative paths shipr deploys or tracks), only folders on the way to them are listed:
    a server's vendor/, uploads/, sessions or .git can hold far more entries than the site,
    and nothing in them is shipr's. A symlink or unreadable folder on the way to a managed path
    is still seen, in its parent's listing, and leftovers of an upload sit next to its file."""
    kwargs: dict[str, Any] = {}
    if managed is not None and _accepts(provider.walk, "descend"):
        needed = parent_dirs(managed)
        total, listed = len(needed) + 1, 1  # + remote_path itself

        def descend(rel: str) -> bool:
            nonlocal listed
            if rel not in needed:
                return False
            listed += 1
            if ui and listed % 25 == 0:  # one request round trip per folder: can take a while
                ui.echo(f"  listed {listed}/{total} folders")
            return True
        kwargs["descend"] = descend
        if ui:
            ui.echo(f"reading the server's file list ({total} folders)...")
    t0 = time.monotonic()
    remote = provider.walk(env.remote_path, skip=state.root if state.inside_webroot else None,
                           **kwargs)
    if ui and kwargs:
        ui.echo(f"read {total} folders in {time.monotonic() - t0:.0f}s")
    return remote


def deploy(cfg: Config, env: Environment, ref: str | None = None,
           options: DeployOptions | None = None, ui: UI | None = None) -> DeployRecord:
    options = options or DeployOptions()
    ui = ui or UI()
    with prepare(cfg, env, ref, ui) as ws:
        with open_provider(env, options.trust_new_host, ui.trust_host) as provider:
            record = Deployment(cfg, env, provider, ws, options, ui).run()
        if record.status == "success" and record.changed:
            run_local(env.hooks.local_after, ws.project_dir, ws.hook_env, ui,
                      timeout=env.hooks.timeout)
    return record


class Deployment:
    """One run against one environment. Holds the remote lock for the whole run."""

    def __init__(self, cfg: Config, env: Environment, provider: Provider, ws: Workspace,
                 options: DeployOptions, ui: UI):
        self.env, self.provider, self.ws, self.options, self.ui = env, provider, ws, options, ui
        self.project = cfg.project_name
        self.state = state_for(env, provider)
        self._save_error: str | None = None
        self._can_exec = False
        self.record = DeployRecord(
            id=new_deploy_id(ws.sha), kind=options.kind, project=cfg.project_name,
            environment=env.name, commit=ws.sha, branch=ws.branch, subject=ws.subject,
            by=whoami(), target=provider.describe(), started=now_iso())
        self._leftovers: list[str] = []  # shipr's own leftovers, safe to remove after the run

    def run(self) -> DeployRecord:
        for w in state_warnings(self.env, self.state):
            self.ui.warn(w)
        if self.options.dry_run:  # read-only: no lock, no writes
            _, remote, plan = self._load_and_plan()
            self.record.preview = {
                "added": [o.path for o in plan.uploads if o.path not in remote],
                "replaced": [o.path for o in plan.uploads if o.path in remote],
                "deleted": [] if self.options.no_delete else [o.path for o in plan.deletes]}
            self.record.status = "dry-run"
            self.ui.echo("dry run: nothing was changed")
            return self.record

        self._lock()
        try:
            manifest, remote, plan = self._load_and_plan()
            # deletions only count once approved: kept files are no reason to run hooks
            other_work = bool(plan.uploads or plan.adopt or plan.assumed or plan.forget
                              or manifest.deployed_commit != self.ws.sha
                              or manifest.in_progress or manifest.hooks_pending)
            if not other_work and (not plan.deletes or self.options.no_delete):
                return self._up_to_date(plan)
            # before any prompt or change: a shell check that fails stops here, untouched
            env = self.env
            self._can_exec = bool(env.hooks.remote_before or env.hooks.remote_after) \
                and remote_exec_available(env, self.provider)
            deletes = self._confirm(plan)
            if not other_work and not deletes:
                return self._up_to_date(plan)
            if not self.state.lock_owned():  # a prompt can wait long enough for an unlock
                raise LockedError(
                    "this deploy's lock was removed or taken over while it waited (did someone "
                    "run `shipr unlock`?), so another deploy may be running; nothing was "
                    "changed. Check `shipr status`, then deploy again.")
            self._apply(manifest, remote, plan, deletes)
            show_result(self.ui, self.record)
            if self._save_error:
                raise StateError(self._save_error)
            return self.record
        finally:
            self._unlock()

    def _unlock(self) -> None:
        """Release this deploy's own lock; never another deploy's, and never mask the deploy's
        own outcome."""
        try:
            outcome = self.state.release_lock()
        except Exception as e:
            self.ui.warn(f"could not release the deploy lock ({e}). Once no deploy is running, "
                         f"remove it with `shipr unlock -e {self.env.name} --id "
                         f"{self.record.id}`")
            return
        check = ("another deploy may have run at the same time: check `shipr status` and "
                 "`shipr history`")
        if outcome == "changed":
            self.ui.warn("the deploy lock is now held by another deploy, so shipr left it in "
                         "place. If this deploy's lock was removed while it ran (`shipr "
                         f"unlock`), {check}.")
        elif outcome == "missing":
            self.ui.warn("this deploy's lock was removed while it ran (`shipr unlock`?); "
                         f"{check}.")

    # steps -------------------------------------------------------------------
    def _up_to_date(self, plan: Plan) -> DeployRecord:
        """Nothing to do: no hooks run and no records are written. Files removed from the repo
        but kept on the server stay listed in the plan, and are offered again next time."""
        self.record.status = "up-to-date"
        self.record.kept = [o.path for o in plan.deletes]
        kept = len(self.record.kept)
        note = ""
        if kept:
            note = (f"; {kept} removed {plural(kept, 'file')} kept on the server "
                    "(deploy without --no-delete and confirm to remove them)")
        self.ui.echo("already up to date" + note)
        return self.record

    def _lock(self) -> None:
        """Take the deploy lock; creating it also creates the state dir, so a state dir the
        deploy user can't create is reported here, before anything changes."""
        try:
            self.state.acquire_lock(self.record.id)
        except (OSError, ProviderError) as e:
            env = self.env
            fix = (f"By default shipr keeps them beside remote_path. Set `state_path` in "
                   "shipr.yml to a directory the deploy user can write outside the web root "
                   f"(e.g. /home/<user>/.shipr/{posixpath.basename(env.remote_path)}), or to "
                   f"{env.legacy_state_path} to keep them inside the web root (shipr warns on "
                   "every deploy)." if env.state_path is None
                   else "Check that the deploy user can create and write it.")
            raise StateError(f"cannot create shipr's deploy records in {self.state.root} "
                             f"({e}). {fix}") from None

    def _load_and_plan(self) -> tuple[Manifest, dict[str, RemoteStat], Plan]:
        manifest = self.state.load_manifest()
        for w in self.state.check_owner(manifest, self.project):
            self.ui.warn(w)
        first = default_location_warning(self.env, self.state)
        if first and not manifest.deployed_commit and not manifest.files:
            self.ui.warn(first)  # once: when the records are first created there
        self._warn_about(manifest)
        trusted = self._trusted_unchanged(manifest)
        skip = trusted or set()
        local = {rel: f for rel, f in self.ws.files.items() if rel not in skip}
        tracked = {rel: e for rel, e in manifest.files.items() if rel not in skip}
        remote = scan_remote(self.env, self.provider, self.state,
                             managed=set(local) | set(tracked), ui=self.ui)
        self._leftovers = self._own_leftovers(manifest, remote)
        plan = make_plan(local, tracked, remote, self.ws.rules,
                         self._remote_hashes, reserved=self.state.rel,
                         recovering=manifest.in_progress is not None,
                         replace=trusted is not None)
        if not self.env.backup_replaced:
            for op in plan.uploads:
                op.backup = False
        plan.unchanged += len(skip)
        plan.assumed = {rel: FileEntry(sha256=self.ws.files[rel].sha256,
                                       size=self.ws.files[rel].size, mtime=UNVERIFIED)
                        for rel in skip if rel not in manifest.files}
        show_plan(self.ui, plan, self.ws.renames_since(manifest.deployed_commit))
        if plan.blocked:
            self.record.blocked = [rel for rel, _ in plan.blocked]
            self.ui.warn(f"{len(plan.blocked)} paths left untouched: the server has a symlink, "
                         "special file or unreadable directory there (see `skip` above)")
        return manifest, remote, plan

    def _trusted_unchanged(self, manifest: Manifest) -> set[str] | None:
        """server_check: changed. The files the server is trusted to hold already: identical
        in git (and after the build) since the commit it holds, and, once shipr has records,
        recorded as deployed with that content (so a file that failed to upload is retried).
        None: look at every file, as with server_check: full."""
        env = self.env
        if env.server_check != "changed":
            return None
        if manifest.in_progress:
            self.ui.warn("server_check: changed: the last deploy was interrupted, so this one "
                         "checks every file on the server")
            return None
        base = manifest.deployed_commit or (None if manifest.files else env.server_commit)
        if not base:
            self.ui.echo("server_check: changed: no deployed commit known yet, so this first "
                         "deploy checks every file (set server_commit to skip that)")
            return None
        same = self.ws.unchanged_since(base)
        if same is None:
            if base == env.server_commit and not manifest.deployed_commit:
                raise DeployError(f"server_commit {base!r} is not a commit in your local repo; "
                                  "run git fetch, or check the value")
            self.ui.warn(f"server_check: changed: the deployed commit {base[:7]} is not in your "
                         "local repo (git fetch?), so this deploy checks every file")
            return None
        if manifest.files:
            same = {rel for rel in same if (e := manifest.files.get(rel))
                    and e.sha256 == self.ws.files[rel].sha256}
        self._show_commits_since(base)
        self.ui.echo(f"server_check: changed: {len(same)} files unchanged since {base[:9]} are "
                     "trusted to be on the server and not checked")
        return same

    def _show_commits_since(self, base: str, limit: int = 20) -> None:
        """All commits since `base` are deployed, whatever their number: they are compared as
        one change. Lists the first `limit`."""
        commits = gitops.git("log", "--format=%h %s", f"{base}..{self.ws.sha}",
                             cwd=self.ws.repo, check=False).splitlines()
        if not commits:
            return
        lines = [f"  {c}" for c in commits[:limit]]
        if len(commits) > limit:
            lines.append(f"  ... and {len(commits) - limit} more")
        self.ui.echo(f"{len(commits)} {plural(len(commits), 'commit')} since {base[:9]}:\n"
                     + "\n".join(lines))

    def _own_leftovers(self, manifest: Manifest, remote: dict[str, RemoteStat]) -> list[str]:
        """Temp and park files from interrupted uploads of files shipr manages. They are taken
        out of `remote` (not site files) and returned for removal after the run. A park holds
        the server's previous copy of a file: unless it provably matches the deployed version
        or a backup, it may be the only copy, so stop before changing anything. Look-alikes
        of files shipr doesn't manage are ordinary server files and stay untouched."""
        managed = set(manifest.files) | set(self.ws.files)
        tmps, parks = [], []
        for rel, r in remote.items():
            own = leftover_of(rel)
            if own and r.kind == "file" and own[1] in managed:
                (tmps if own[0] == "tmp" else parks).append((rel, own[1]))
        for rel, _ in tmps + parks:
            del remote[rel]
        unproven = self._unproven_parks(parks, manifest)
        if unproven:
            raise DeployError(
                "refusing to deploy: shipr cannot prove these files are recoverable. Each holds "
                "the previous server copy of a file, parked by an upload that was interrupted, "
                "and matches neither the deployed version nor a backup, so it may be the only "
                "copy of changes made on the server:\n"
                + "\n".join(f"  {safe_join(self.env.remote_path, p)}  (previous copy of {b})"
                            for p, b in unproven)
                + "\nInspect each one, move it out of the deploy folder (or delete it if it "
                "isn't needed), then deploy again.")
        return [rel for rel, _ in tmps + parks]

    def _unproven_parks(self, parks: list[tuple[str, str]],
                        manifest: Manifest) -> list[tuple[str, str]]:
        if not parks:
            return []
        copies = self.state.backup_copies({base for _, base in parks})
        abs_park = {rel: safe_join(self.env.remote_path, rel) for rel, _ in parks}
        paths = list(abs_park.values()) + [p for ps in copies.values() for p in ps]
        # hash by downloading: the most direct proof for a rare, safety-critical check
        digest = Provider.sha256(self.provider, paths)
        unproven = []
        for rel, base in parks:
            h = digest.get(abs_park[rel])
            entry = manifest.files.get(base)
            known = {digest.get(c) for c in copies.get(base, [])}
            if entry:
                known.add(entry.sha256)
            if not h or h not in known:
                unproven.append((rel, base))
        return unproven

    def _warn_about(self, manifest: Manifest) -> None:
        if manifest.in_progress:
            ip = manifest.in_progress
            self.ui.warn(f"deploy {ip.deploy_id} by {ip.by} was interrupted; "
                         "this run will finish the job")
        prev = manifest.deployed_commit
        if prev and prev != self.ws.sha and not self.ws.contains(prev):
            self.ui.warn(f"{self.ws.sha[:7]} does not contain the deployed commit "
                         f"{prev[:7]} (rollback, branch switch or force-push)")

    def _remote_hashes(self, rels: list[str]) -> dict[str, str]:
        abs_of = {r: safe_join(self.env.remote_path, r) for r in rels}
        paths = list(abs_of.values())
        by_abs: dict[str, str] = {}
        if len(paths) > HASH_PROGRESS_EVERY:
            how = ("the server hashes them" if self.provider.can_exec()
                   else "each is downloaded once: the server has no shell")
            self.ui.echo(f"comparing {len(paths)} files with their server copies ({how})...")
        for i in range(0, len(paths), HASH_PROGRESS_EVERY):
            by_abs.update(self.provider.sha256(paths[i:i + HASH_PROGRESS_EVERY]))
            done = min(i + HASH_PROGRESS_EVERY, len(paths))
            if len(paths) > HASH_PROGRESS_EVERY and done < len(paths):
                self.ui.echo(f"  compared {done}/{len(paths)} files")
        return {r: by_abs.get(a, "") for r, a in abs_of.items()}

    def _confirm(self, plan: Plan) -> list[Op]:
        """Ask what needs asking; return the deletions that were approved."""
        env, opts, ui = self.env, self.options, self.ui
        if env.confirm and not opts.yes and not ui.confirm(
                f"Deploy {self.ws.sha[:7]} to {env.name.upper()} "
                f"({self.provider.describe()}{env.remote_path})?"):
            raise Aborted("deploy cancelled")
        if not plan.deletes:
            return []
        approved = not opts.no_delete and (opts.yes or ui.confirm(
            f"Delete these {len(plan.deletes)} files from the server (they are backed up "
            "first)?\n" + "\n".join(f"  {o.path}" for o in plan.deletes) + "\n"))
        if approved:
            return plan.deletes
        self.record.kept = [o.path for o in plan.deletes]  # asked again next deploy
        ui.echo(f"keeping {len(self.record.kept)} removed files on the server")
        return []

    def _apply(self, manifest: Manifest, remote: dict[str, RemoteStat], plan: Plan,
               deletes: list[Op]) -> None:
        """Hooks, file operations and records, each stage noted on the record. Everything
        from the first remote hook on is recorded in history, whatever happens."""
        env, record = self.env, self.record
        manifest.project, manifest.remote_path = self.project, env.remote_path
        manifest.environment = env.name
        has_remote_hooks = bool(env.hooks.remote_before or env.hooks.remote_after)
        t0 = time.monotonic()
        failed = True
        try:
            can_exec = self._can_exec  # checked in run(), before any change
            if has_remote_hooks:
                record.hooks = "not-run" if can_exec else "skipped"
            self._hooks(env.hooks.remote_before, "remote_before", can_exec)
            self._write_files(manifest, remote, plan, deletes)
            if record.failed and env.hooks.remote_after:
                self.ui.warn("some files failed; remote_after hooks skipped (they run on the "
                             "next deploy)")
            else:
                self._hooks(env.hooks.remote_after, "remote_after", can_exec)
                if can_exec:
                    record.hooks = "ok"
            failed = False
        except BaseException as e:
            record.status = "interrupted" if isinstance(e, KeyboardInterrupt) else "failed"
            record.error = str(e) or type(e).__name__
            raise
        finally:
            record.finished = now_iso()
            record.duration_s = round(time.monotonic() - t0, 2)
            self._save_error = self._save(manifest)
            if self._save_error and failed:  # don't hide the original error
                self.ui.warn(self._save_error)

    def _write_files(self, manifest: Manifest, remote: dict[str, RemoteStat], plan: Plan,
                     deletes: list[Op]) -> None:
        """Mark the deploy as in progress in the manifest, then change the files."""
        record = self.record
        manifest.in_progress = InProgress(deploy_id=record.id, by=record.by,
                                          started=record.started)
        try:
            self.state.ensure_private()
            self.state.save_manifest(manifest)  # before any file changes
        except (OSError, ProviderError) as e:
            raise StateError(f"cannot write deploy records to {self.state.root} ({e}); "
                             "nothing on the server was changed") from None
        PlanExecutor(self.provider, self.state, manifest, record, self.ws.files, remote,
                     self.env.remote_path, self.ui).run(plan, deletes)
        record.files_done = True
        self._remove_leftovers()
        record.status = "partial" if record.failed else "success"

    def _hooks(self, commands: list[str], phase: str, can_exec: bool) -> None:
        try:
            run_remote_phase(self.provider, self.env, commands, phase, can_exec, self.ui)
        except BaseException:
            self.record.hooks = "failed"
            raise

    def _remove_leftovers(self) -> None:
        for rel in self._leftovers:
            try:
                self.provider.delete(safe_join(self.env.remote_path, rel))
                self.record.cleaned.append(rel)
            except (OSError, ProviderError, UnsafePath):
                pass  # verified leftovers; retried next deploy

    def _save(self, manifest: Manifest) -> str | None:
        """Persist the manifest, then the history record, whatever happened. The manifest
        names the deployed commit as soon as its files are on the server, even if a hook then
        failed; an interrupted run keeps `in_progress`. Returns a message if anything could
        not be saved: such a deploy never exits 0."""
        record = self.record
        if record.files_done:
            manifest.in_progress = None
            manifest.deployed_commit = record.commit
            manifest.branch = record.branch
            manifest.deploy_id = record.id
            manifest.deployed_at = record.finished
            manifest.hooks_pending = record.hooks in ("not-run", "failed")
        problems = []
        try:
            self.state.save_manifest(manifest)
            record.manifest_saved = True
        except Exception as e:
            problems.append(f"manifest: {e}")
            if record.status in ("success", "partial"):
                record.status = "failed"
                record.error = f"the manifest could not be saved: {e}"
        try:
            self.state.save_history(record)
        except Exception as e:
            problems.append(f"history: {e}")
        if not problems:
            return None
        return (f"deploy records could not be saved ({'; '.join(problems)}). The server may "
                "not match shipr's records: check `shipr status`, then deploy again once "
                f"{self.state.root} accepts writes.")


def rollback(cfg: Config, env: Environment, to: str | None = None,
             options: DeployOptions | None = None, ui: UI | None = None) -> DeployRecord:
    """Redeploy an earlier commit; the normal diff then reverts exactly the changed files.
    The target comes from history (deploys whose files reached the server), cross-checked
    against the manifest; when they disagree, the user picks explicitly."""
    ui = ui or UI()
    with open_provider(env) as provider:
        state = state_for(env, provider)
        manifest = state.load_manifest()
        for w in state.check_owner(manifest, cfg.project_name):
            ui.warn(w)
        records = [r for r in state.list_history() if r.completed]
    current = manifest.deployed_commit
    if not to and records and current and records[-1].commit != current:
        last = records[-1]
        raise DeployError(
            "shipr's history and manifest disagree about what is deployed: the last deploy "
            f"that reached the server ({last.id}) put {last.commit[:7]} there, but the manifest "
            f"records {current[:7]}. Choose the version to restore with --to <deploy id> "
            "(see `shipr history`).")
    interrupted = manifest.in_progress is not None
    target = rollback_target(records, current, to, interrupted=interrupted)
    ui.echo(f"rolling back {env.name} from {(current or '?')[:7]} to {target.commit[:7]} "
            f"(deploy {target.id})"
            + ("; the last deploy was interrupted, so this restores the last one that "
               "completed" if interrupted and not to else ""))
    if not gitops.has_commit(target.commit, gitops.repo_root(cfg.dir)):
        raise DeployError(f"commit {target.commit[:7]} is not in your local repo; "
                          "run git fetch first")
    return deploy(cfg, env, target.commit, (options or DeployOptions()).as_rollback(), ui)


def _pick(records: list[DeployRecord], to: str) -> DeployRecord:
    """`--to`: an exact deploy id, else a commit prefix of at least 4 hex digits that matches
    exactly one deployed commit. Never a guess between several."""
    exact = [r for r in records if r.id == to]
    if exact:
        return exact[-1]
    prefix = to.lower()
    if len(prefix) < 4 or any(c not in "0123456789abcdef" for c in prefix):
        raise DeployError(f"no completed deploy has the id {to!r}, and a commit prefix needs at "
                          "least 4 hex digits (see `shipr history`)")
    hits = [r for r in records if r.commit.startswith(prefix)]
    commits = list(dict.fromkeys(r.commit for r in hits))
    if not commits:
        raise DeployError(f"no completed deploy matches {to!r} (see `shipr history`)")
    if len(commits) > 1:
        listed = "\n".join(f"  {c[:12]}  (deploy {next(r.id for r in hits if r.commit == c)})"
                            for c in commits)
        raise DeployError(f"{to!r} matches {len(commits)} deployed commits:\n{listed}\nGive "
                          "more of the commit, or a deploy id.")
    return hits[-1]


def rollback_target(records: list[DeployRecord], current: str | None,
                    to: str | None, interrupted: bool = False) -> DeployRecord:
    if interrupted and not to:
        # the server holds a mix: undo the interrupted deploy, back to the last completed one
        same = [r for r in records if r.commit == current]
        if not same:
            raise DeployError("the last deploy was interrupted and no completed deploy is "
                              "recorded; choose one with --to (see `shipr history`)")
        return same[-1]
    if to:
        return _pick(records, to)
    # Step back past the deploy that *introduced* the current commit, not a later rollback
    # to it, so repeated rollbacks keep going back instead of toggling.
    idx = max((i for i, r in enumerate(records)
               if r.commit == current and r.kind != "rollback"), default=len(records))
    older = [r for r in records[:idx] if r.commit != current]
    if not older:
        raise DeployError("no earlier deployed commit to roll back to")
    return older[-1]
