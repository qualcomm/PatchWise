# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

import argparse
import contextlib
import logging
import sys
from pathlib import Path
from typing import Dict

from git import Repo
from git.objects.commit import Commit
from rich_argparse import RichHelpFormatter

from patchwise import OUTPUT_PATH, __version__
from .stats.dashboard import add_dashboard_arguments, run_dashboard_mode
from .docker import DockerError, check_docker_available
from .logger_setup import add_logging_arguments, setup_logger
from .mail_handler.cli import add_mail_arguments, run_mail_mode
from .patch_review.ai_review.root_cause_analysis import add_rca_arguments, run_rca_mode
from .ui import events
from .patch_review import (
    _cleanup_all_containers,
    add_review_arguments,
    fix_reported_issues,
    get_selected_reviews_from_args,
    register_containers_cleanup,
    review_commit,
)
from patchwise.patch_review.ai_agent import add_ai_arguments, apply_ai_args
from .utils.config import (
    is_default_config,
    parse_config,
    update_user_config,
    validate_config,
)
from .utils.tui import display_prompt_with_options

logger = logging.getLogger(__name__)


def parse_args(config: Dict) -> argparse.Namespace:
    parser = argparse.ArgumentParser(formatter_class=RichHelpFormatter)

    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--mail",
        action="store_true",
        help="Run the mail-handler loop instead of reviewing local commits.",
    )
    parser.add_argument(
        "--rca",
        action="store_true",
        help="Root-cause a kernel crashdump folder instead of reviewing commits.",
    )
    parser.add_argument(
        "--plain",
        action="store_true",
        help="Disable the live dashboard and use plain log output.",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="Serve the observability web dashboard instead of running a review.",
    )
    parser.add_argument(
        "--config",
        action="store_true",
        help="Launch an interactive TUI to view and edit the user config instead of running a review.",
    )

    review_group = parser.add_argument_group("Patch Review Options")

    review_group.add_argument(
        "--commits",
        nargs="*",
        default=None,
        help="Space separated list of commit SHAs/refs, or a single commit range in start..end format. (default: HEAD)",
    )
    review_group.add_argument(
        "--repo-path",
        default=None,
        help="Path to the kernel workspace containing the patch(es) to review. Uses CWD if not specified. (default: CWD)",
    )
    review_group.add_argument(
        "--commit-dir",
        default="",
        metavar="<path>",
        help=(
            "Git subtree (has .git) holding the commit under review when --repo-path "
            "is a broader workspace, e.g. --repo-path .../kp6.0 --commit-dir "
            "kernel_platform/soc-repo. Relative to --repo-path or absolute, and "
            "inside it. The agent navigates the whole --repo-path while the diff and "
            "the reviewed commit use this subtree. Defaults to --repo-path."
        ),
    )

    add_review_arguments(review_group)

    mail_group = parser.add_argument_group("Mail Options (require --mail)")
    add_mail_arguments(mail_group)

    rca_group = parser.add_argument_group("Crashdump RCA Options (require --rca)")
    add_rca_arguments(rca_group)

    dashboard_group = parser.add_argument_group("Dashboard Options (require --stats)")
    add_dashboard_arguments(dashboard_group)

    ai_group = parser.add_argument_group("AI Review Options")
    add_ai_arguments(ai_group, config)

    logging_group = parser.add_argument_group("Logging Options")
    add_logging_arguments(logging_group, config)

    output_group = parser.add_argument_group("Output Options")
    output_group.add_argument(
        "--output-dir",
        default=str(OUTPUT_PATH),
        help="Directory to save the review results. (default: %(default)s)",
    )

    args = parser.parse_args()

    used_mail_args = [
        action.option_strings[0]
        for action in mail_group._group_actions
        if getattr(args, action.dest) != action.default
    ]
    used_rca_args = [
        action.option_strings[0]
        for action in rca_group._group_actions
        if getattr(args, action.dest) != action.default
    ]
    used_dashboard_args = [
        action.option_strings[0]
        for action in dashboard_group._group_actions
        if getattr(args, action.dest) != action.default
    ]
    used_review_args = [
        action.option_strings[0]
        for action in review_group._group_actions
        if getattr(args, action.dest) != action.default
    ]

    if args.mail and args.rca:
        parser.error("--mail and --rca are mutually exclusive")
    if args.stats and (args.mail or args.rca):
        parser.error("--stats cannot be combined with --mail or --rca")
    if args.config and (args.mail or args.rca or args.stats):
        parser.error("--config cannot be combined with --mail, --rca, or --stats")
    if args.config and used_review_args:
        parser.error(f"{', '.join(used_review_args)} may not be used with --config")
    if not args.stats and used_dashboard_args:
        parser.error(f"{', '.join(used_dashboard_args)} may only be used with --stats")
    if not args.mail and used_mail_args:
        parser.error(f"{', '.join(used_mail_args)} may only be used with --mail")
    if args.mail and args.repo_path is not None:
        parser.error("--repo-path is not used in --mail mode")
    if not args.rca and used_rca_args:
        parser.error(f"{', '.join(used_rca_args)} may only be used with --rca")
    if (args.mail or args.rca) and args.commits is not None:
        mode = "--mail" if args.mail else "--rca"
        parser.error(f"--commits is not used in {mode} mode")
    if args.rca:
        if not args.dump:
            parser.error("--rca requires --dump <path>")
        used_review_args = [
            action.option_strings[0]
            for action in review_group._group_actions
            if action.dest in ("reviews", "short_reviews", "fix")
            and getattr(args, action.dest) != action.default
        ]
        if used_review_args:
            parser.error(f"{', '.join(used_review_args)} may not be used with --rca")

    if args.commits is None:
        args.commits = ["HEAD"]
    if args.repo_path is None:
        args.repo_path = str(Path.cwd())

    return args


def get_commits(repo: Repo, commits: list[str]) -> list[Commit]:
    """
    Given a repo and a list of commit refs or a commit range, return a list of Commit objects.
    - If commits is a list of refs (e.g., ["HEAD", "abc123"]) return those commits.
    - If commits is a single string in range format (e.g., "sha1..sha2"), return all commits in that range (inclusive of sha1, exclusive of sha2, like git log).
    """
    if isinstance(commits, str):
        commits = [commits]
    if len(commits) == 1 and ".." in commits[0]:
        # Range mode
        commit_range = commits[0]
        # Split the range into start and end
        start, end = commit_range.split("..", 1)
        # Get all commits reachable from start (inclusive) up to end (inclusive)
        # Use git rev-list --reverse start^..end to get chronological order
        inclusive_range = f"{start}^..{end}"
        commit_shas = list(repo.git.rev_list("--reverse", inclusive_range).splitlines())
        return [repo.commit(sha) for sha in commit_shas]
    else:
        # List of refs/SHAs
        return [repo.commit(ref) for ref in commits]


def _local_series_context(repo: Repo, commit: Commit) -> str:
    """When reviewing an ancestor of the pre-reset HEAD, report HEAD as the
    final commit in the series so later patches can be inspected with git."""
    head = repo.head.commit
    if commit.hexsha == head.hexsha or not repo.is_ancestor(commit, head):
        return ""
    return (
        "## Patch Series\n\n"
        f"The final commit in this series (HEAD before resetting to the commit "
        f"under review) is `{head.hexsha}` ({head.summary})."
    )


def run_local_mode(args: argparse.Namespace) -> None:
    reviews = get_selected_reviews_from_args(args)

    # With --commit-dir, --repo-path is a broader workspace and the commit lives
    # in a subtree; resolve it so commit lookup uses the right repo.
    from patchwise.utils.repo_workspace import is_repo_managed, resolve_git_tree

    _, git_tree, _ = resolve_git_tree(args.repo_path, args.commit_dir)
    repo = Repo(str(git_tree))
    commits = get_commits(repo, args.commits)
    repo_managed = is_repo_managed(args.repo_path)

    for commit in commits:
        logger.info(f"Reviewing commit {commit.hexsha}...")

        series_context = (
            "" if repo_managed else _local_series_context(repo, commit)
        )
        additional_context = "\n\n".join(
            part for part in (args.additional_context, series_context) if part
        )

        results = review_commit(
            reviews,
            commit,
            args.repo_path,
            additional_context=additional_context,
            commit_dir=args.commit_dir,
        )

        fix_results = fix_reported_issues(results) if args.fix else {}

        output_dir = Path(args.output_dir) / commit.hexsha
        output_dir.mkdir(parents=True, exist_ok=True)
        for review, result_text in results.results.items():
            review_name = type(review).__name__
            output_file = output_dir / f"{review_name.lower()}.{review.output_suffix}"
            if not result_text:
                # A rerun can suppress every previously reported finding.
                # Remove only this selected review's stale output.
                output_file.unlink(missing_ok=True)
                continue
            if not result_text.endswith("\n"):
                result_text += "\n"
            with open(output_file, "w", encoding="utf-8") as f:
                f.write(result_text)
            logger.info(f"Saved {review_name} results to {output_file}")
            if review_name == "AiCodeReview":
                events.emit(events.REPORT_SAVED, path=str(output_file))

        for fix_name, fix_text in fix_results.items():
            output_file = output_dir / f"{fix_name.lower()}.patch"
            if not fix_text:
                output_file.unlink(missing_ok=True)
                continue
            with open(output_file, "w", encoding="utf-8") as f:
                f.write(fix_text)
            logger.info(f"Saved {fix_name} results to {output_file}")


def _in_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def run_config_mode() -> None:
    """Entry point for `patchwise --config`."""
    from patchwise.utils.config_tui import run_config_editor

    if not _in_terminal():
        raise SystemExit(
            "The configuration editor requires an interactive terminal. "
            "Run patchwise --config in a terminal, or edit "
            "~/.config/patchwise_config.yaml directly."
        )
    run_config_editor()


def main():
    wants_help_or_version = bool(
        {"-h", "--help", "-v", "--version"} & set(sys.argv[1:])
    )
    wants_dashboard = "--stats" in sys.argv[1:]
    wants_config_editor = "--config" in sys.argv[1:]
    wants_review_or_rca = not (
        wants_help_or_version or wants_dashboard or wants_config_editor
    )

    # Before anything reads the config, so that a broken option stops patchwise
    # here rather than part-way through a run. --config opens anyway, to fix it.
    if not wants_config_editor:
        try:
            validate_config()
        except ValueError as e:
            errors = "".join(f"\n  - {error}" for error in str(e).splitlines())
            raise SystemExit(f"Invalid configuration:{errors}")

    if wants_review_or_rca and is_default_config():
        if not _in_terminal():
            raise SystemExit("Configuration needed: run patchwise --config first.")
        run_config_mode()
        return

    config = parse_config()
    api_key_conf = config["api_key_disclaimer"]

    if wants_review_or_rca and not api_key_conf["no_reprompt"]:
        selected_option = display_prompt_with_options(
            api_key_conf["message"], api_key_conf["options"]
        )
        if selected_option == "Yes. Don't show again":
            update_user_config(("api_key_disclaimer", "no_reprompt"), True)
        elif selected_option != "Yes":
            return

    args = parse_args(config)

    setup_logger(log_file=args.log_file, log_level=args.log_level)

    # The dashboard only reads on-disk artifacts — no Docker, no API key.
    if args.stats:
        run_dashboard_mode(args)
        return

    if args.config:
        run_config_mode()
        return

    check_docker_available()

    apply_ai_args(args, config)

    # Install signal handling for every mode (not just review): the first Ctrl-C
    # triggers a clean exit that runs container cleanup via atexit, and further
    # Ctrl-C presses are ignored (SIG_IGN) so cleanup is never left half-done.
    # Without this, --rca raised a bare KeyboardInterrupt traceback and a second
    # Ctrl-C could interrupt docker teardown.
    register_containers_cleanup()

    # The live dashboard only knows the event stream from AiCodeReview and the
    # crashdump RCA pipeline; checkpatch and the static-analysis reviews emit no
    # events and would run invisibly behind the footer (their INFO logs are
    # hidden). So the dashboard is limited to an --rca run or a local review
    # whose sole selected review is AiCodeReview — anything else falls back to
    # plain output. It also hides the INFO log stream, so it is suppressed when
    # debugging (--log-level DEBUG), when output is not a terminal
    # (piped/redirected), for --plain, and for the --mail daemon loop.
    ui_supported = args.rca or (
        not args.mail and get_selected_reviews_from_args(args) == {"AiCodeReview"}
    )
    use_ui = (
        ui_supported
        and sys.stdout.isatty()
        and not args.plain
        and args.log_level.upper() != "DEBUG"
    )
    if use_ui:
        from patchwise.ui.dashboard import live_dashboard

        dashboard_cm = live_dashboard(args)
    else:
        dashboard_cm = contextlib.nullcontext()

    with dashboard_cm as dashboard:
        try:
            if args.rca:
                run_rca_mode(args)
            elif args.mail:
                run_mail_mode(args)
            else:
                run_local_mode(args)
        except DockerError as error:
            # The host's Docker failed, not patchwise, so a traceback adds
            # nothing to the message. Container cleanup still runs at exit.
            raise SystemExit(str(error)) from error
        except (KeyboardInterrupt, SystemExit):
            # First Ctrl-C lands here (the signal handler raises SystemExit).
            # begin_cleanup stops the live's refresh thread (so the static box
            # can't stack into scrollback during teardown) and shows 'cleaning
            # up…' in the box. Teardown commands run in their own process group,
            # so further Ctrl-C cannot interrupt them.
            if dashboard is not None:
                dashboard.begin_cleanup()
            _cleanup_all_containers()
            raise


if __name__ == "__main__":
    main()
