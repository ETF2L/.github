#!/usr/bin/env python3
# Copyright 2026 davenonymous
"""Build an org profile README from the org's repos and a profile.toml.

Usage: GH_TOKEN=... generate-profile.py --org ETF2L --config profile.toml \
           --output profile/README.md
"""

import argparse
import json
import os
import sys
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

GRAPHQL_URL = "https://api.github.com/graphql"
OTHER_SECTION_TITLE = "Other"

PRIVATE_MARK = "\N{LOCK}"
ARCHIVED_MARK = "\N{PACKAGE}"
PR_STATE_MARKS = {
    "OPEN": "\N{LARGE GREEN CIRCLE}",
    "MERGED": "\N{LARGE PURPLE CIRCLE}",
    "CLOSED": "\N{LARGE RED CIRCLE}",
}

REPOS_QUERY = """
query($search: String!, $cursor: String) {
  search(query: $search, type: REPOSITORY, first: 25, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on Repository {
        name url description isPrivate isArchived isFork pushedAt createdAt
        primaryLanguage { name }
        latestRelease { tagName url }
        issues(states: OPEN) { totalCount }
        pullRequests(states: OPEN) { totalCount }
        refs(refPrefix: "refs/heads/", first: 100) {
          nodes {
            associatedPullRequests(first: 10) {
              nodes { number url state baseRepository { nameWithOwner } }
            }
          }
        }
      }
    }
  }
}
"""


class ProfileError(Exception):
    pass


@dataclass(frozen=True)
class Mark:
    symbol: str
    label: str


@dataclass(frozen=True)
class Section:
    title: str
    repos: frozenset[str]
    name_prefix: str | None
    takes_forks: bool
    takes_archived: bool
    takes_inactive: bool
    shows_upstream_prs: bool
    collapsed: bool
    language_marks: dict[str, Mark]


@dataclass(frozen=True)
class Config:
    intro: str
    hidden: frozenset[str]
    excluded_kinds: frozenset[str]
    legacy_after_days: int
    show_issue_counts: bool
    sections: tuple[Section, ...]


@dataclass(frozen=True)
class PullRequest:
    repo: str
    number: int
    url: str
    state: str


@dataclass(frozen=True)
class Release:
    tag: str
    url: str


@dataclass(frozen=True)
class Repo:
    name: str
    url: str
    description: str
    is_private: bool
    is_archived: bool
    is_fork: bool
    language: str | None
    last_push: datetime
    latest_release: Release | None
    open_issues: int
    open_prs: int
    upstream_prs: tuple[PullRequest, ...]


# --- Config -----------------------------------------------------------------

SECTION_KEYS = {"title", "repos", "name_prefix", "forks", "archived", "inactive",
                "layout", "collapsed", "language_marks"}
LAYOUTS = {"default", "upstream"}
CONFIG_KEYS = {"intro", "hidden", "exclude", "legacy_after_days", "show_issue_counts",
               "sections"}
EXCLUDABLE_KINDS = {"private", "archived", "inactive", "forks"}


def parse_mark(raw: object, where: str) -> Mark:
    if not (isinstance(raw, dict) and set(raw) == {"mark", "label"}
            and all(isinstance(v, str) and v for v in raw.values())):
        raise ProfileError(f"{where}: expected {{ mark = \"...\", label = \"...\" }}, found {raw!r}")
    return Mark(symbol=raw["mark"], label=raw["label"])


def parse_section(raw: dict) -> Section:
    unknown = set(raw) - SECTION_KEYS
    if unknown:
        raise ProfileError(f"section {raw.get('title')!r}: unknown keys {sorted(unknown)}")
    if not isinstance(raw.get("title"), str) or not raw["title"]:
        raise ProfileError(f"section without a title: {raw}")
    layout = raw.get("layout", "default")
    if layout not in LAYOUTS:
        raise ProfileError(f"section {raw['title']!r}: layout must be one of {sorted(LAYOUTS)}")
    return Section(
        title=raw["title"],
        repos=frozenset(raw.get("repos", [])),
        name_prefix=raw.get("name_prefix"),
        takes_forks=raw.get("forks", False),
        takes_archived=raw.get("archived", False),
        takes_inactive=raw.get("inactive", False),
        shows_upstream_prs=layout == "upstream",
        collapsed=raw.get("collapsed", False),
        language_marks={
            language: parse_mark(mark, f"section {raw['title']!r}, language {language!r}")
            for language, mark in raw.get("language_marks", {}).items()
        },
    )


def require_at_most_one(sections: tuple[Section, ...], flag: str, key: str) -> None:
    owners = [s.title for s in sections if getattr(s, flag)]
    if len(owners) > 1:
        raise ProfileError(f"only one section may set {key} = true, found {owners}")


def parse_config(raw: dict) -> Config:
    unknown = set(raw) - CONFIG_KEYS
    if unknown:
        raise ProfileError(f"unknown config keys {sorted(unknown)}")
    excluded_kinds = frozenset(raw.get("exclude", []))
    if not excluded_kinds <= EXCLUDABLE_KINDS:
        raise ProfileError(f"exclude may only contain {sorted(EXCLUDABLE_KINDS)}, "
                           f"found {sorted(excluded_kinds - EXCLUDABLE_KINDS)}")

    sections = tuple(parse_section(s) for s in raw.get("sections", []))
    if not sections:
        raise ProfileError("the config defines no sections")

    titles = [s.title for s in sections]
    if len(set(titles)) != len(titles) or OTHER_SECTION_TITLE in titles:
        raise ProfileError(f"section titles must be unique and not {OTHER_SECTION_TITLE!r}")

    require_at_most_one(sections, "takes_forks", "forks")
    require_at_most_one(sections, "takes_archived", "archived")
    require_at_most_one(sections, "takes_inactive", "inactive")

    seen: dict[str, str] = {}
    for section in sections:
        for name in section.repos:
            if name in seen:
                raise ProfileError(f"repo {name!r} is listed in {seen[name]!r} and {section.title!r}")
            seen[name] = section.title

    return Config(
        intro=raw.get("intro", "").strip(),
        hidden=frozenset(raw.get("hidden", [])),
        excluded_kinds=excluded_kinds,
        legacy_after_days=int(raw.get("legacy_after_days", 365)),
        show_issue_counts=raw.get("show_issue_counts", True),
        sections=sections,
    )


def load_config(path: Path) -> Config:
    with path.open("rb") as f:
        return parse_config(tomllib.load(f))


# --- GitHub -----------------------------------------------------------------

def graphql(token: str, query: str, variables: dict) -> dict:
    request = urllib.request.Request(
        GRAPHQL_URL,
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "org-profile-generator",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = json.load(response)
    except urllib.error.HTTPError as e:
        raise ProfileError(f"GitHub API returned HTTP {e.code}: {e.read().decode(errors='replace')}")
    if body.get("errors"):
        raise ProfileError(f"GitHub API errors: {body['errors']}")
    return body["data"]


def parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse_upstream_prs(node: dict, own_full_name: str) -> tuple[PullRequest, ...]:
    prs = {
        pr["url"]: PullRequest(
            repo=pr["baseRepository"]["nameWithOwner"],
            number=pr["number"],
            url=pr["url"],
            state=pr["state"],
        )
        for ref in node["refs"]["nodes"]
        for pr in ref["associatedPullRequests"]["nodes"]
        if pr["baseRepository"]["nameWithOwner"] != own_full_name
    }
    return tuple(sorted(prs.values(), key=lambda pr: (pr.repo, pr.number)))


def parse_repo(node: dict, org: str) -> Repo:
    release = node["latestRelease"]
    return Repo(
        name=node["name"],
        url=node["url"],
        description=node["description"] or "",
        is_private=node["isPrivate"],
        is_archived=node["isArchived"],
        is_fork=node["isFork"],
        language=(node["primaryLanguage"] or {}).get("name"),
        last_push=parse_timestamp(node["pushedAt"] or node["createdAt"]),
        latest_release=Release(release["tagName"], release["url"]) if release else None,
        open_issues=node["issues"]["totalCount"],
        open_prs=node["pullRequests"]["totalCount"],
        upstream_prs=parse_upstream_prs(node, f"{org}/{node['name']}"),
    )


def fetch_repos(token: str, org: str, public_only: bool) -> list[Repo]:
    """Find the org's repos by search, which, unlike listing the org's repos,
    also returns every public repo to a token scoped to a single repo."""
    search = f"org:{org} fork:true" + (" is:public" if public_only else "")
    repos: list[Repo] = []
    cursor = None
    while True:
        page = graphql(token, REPOS_QUERY, {"search": search, "cursor": cursor})["search"]
        repos.extend(parse_repo(node, org) for node in page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            return repos
        cursor = page["pageInfo"]["endCursor"]


# --- Sorting into sections --------------------------------------------------

def is_inactive(repo: Repo, config: Config, now: datetime) -> bool:
    return (now - repo.last_push).days > config.legacy_after_days


def is_excluded(repo: Repo, config: Config, now: datetime) -> bool:
    kinds = {
        "private": repo.is_private,
        "archived": repo.is_archived,
        "inactive": is_inactive(repo, config, now),
        "forks": repo.is_fork,
    }
    return repo.name in config.hidden or any(kinds[k] for k in config.excluded_kinds)


def section_title_for(repo: Repo, config: Config, now: datetime) -> str:
    sections = config.sections
    for section in sections:
        if repo.name in section.repos:
            return section.title

    rules = (
        (repo.is_archived, lambda s: s.takes_archived),
        (is_inactive(repo, config, now), lambda s: s.takes_inactive),
        (repo.is_fork, lambda s: s.takes_forks),
        (True, lambda s: s.name_prefix is not None and repo.name.startswith(s.name_prefix)),
    )
    for applies, catches in rules:
        if not applies:
            continue
        match = next((s for s in sections if catches(s)), None)
        if match:
            return match.title
    return OTHER_SECTION_TITLE


def group_into_sections(repos: list[Repo], config: Config, now: datetime) -> dict[str, list[Repo]]:
    groups: dict[str, list[Repo]] = {}
    for repo in repos:
        if is_excluded(repo, config, now):
            continue
        groups.setdefault(section_title_for(repo, config, now), []).append(repo)
    for members in groups.values():
        members.sort(key=lambda r: (-r.last_push.timestamp(), r.name.lower()))
    return groups


# --- Rendering --------------------------------------------------------------

def table_cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def language_mark(repo: Repo, section: Section) -> Mark | None:
    return section.language_marks.get(repo.language) if repo.language else None


def repo_cell(repo: Repo, section: Section) -> str:
    language = language_mark(repo, section)
    marks = [symbol for symbol, applies in ((PRIVATE_MARK, repo.is_private),
                                             (ARCHIVED_MARK, repo.is_archived)) if applies]
    if language:
        marks.append(language.symbol)
    return " ".join([*marks, f"[{table_cell(repo.name)}]({repo.url})"])


def release_cell(repo: Repo) -> str:
    if repo.latest_release is None:
        return "-"
    return f"[{table_cell(repo.latest_release.tag)}]({repo.latest_release.url})"


def issues_and_prs_cell(repo: Repo) -> str:
    if not repo.open_issues and not repo.open_prs:
        return "-"
    return f"[{repo.open_issues}]({repo.url}/issues) / [{repo.open_prs}]({repo.url}/pulls)"


def upstream_pr_cell(repo: Repo) -> str:
    if not repo.upstream_prs:
        return "-"
    return "<br>".join(f"[{pr.repo}#{pr.number}]({pr.url})" for pr in repo.upstream_prs)


def upstream_status_cell(repo: Repo) -> str:
    if not repo.upstream_prs:
        return "-"
    return "<br>".join(f"{PR_STATE_MARKS[pr.state]} {pr.state.lower()}" for pr in repo.upstream_prs)


def render_table(section: Section, repos: list[Repo], show_issue_counts: bool) -> list[str]:
    if section.shows_upstream_prs:
        header = ["Repo", "Description", "Upstream PR", "Status", "Last push"]
        rows = [[repo_cell(r, section), table_cell(r.description), upstream_pr_cell(r),
                 upstream_status_cell(r), f"{r.last_push:%Y-%m-%d}"] for r in repos]
    else:
        header = ["Repo", "Description", "Release", "Last push"]
        rows = [[repo_cell(r, section), table_cell(r.description), release_cell(r),
                 f"{r.last_push:%Y-%m-%d}"] for r in repos]
        if show_issue_counts:
            header.append("Issues / PRs")
            rows = [[*row, issues_and_prs_cell(r)] for row, r in zip(rows, repos)]
    return [
        "| " + " | ".join(header) + " |",
        "|" + "|".join("---" for _ in header) + "|",
        *("| " + " | ".join(row) + " |" for row in rows),
    ]


def render_legend(marks: list[Mark]) -> list[str]:
    if not marks:
        return []
    return [" - ".join(f"{mark.symbol} {mark.label}" for mark in marks), ""]


def render_section(section: Section, repos: list[Repo], show_issue_counts: bool) -> list[str]:
    used_language_marks = list(dict.fromkeys(
        mark for mark in (language_mark(r, section) for r in repos) if mark))
    heading = [f"## {section.title}", "", *render_legend(used_language_marks)]
    table = render_table(section, repos, show_issue_counts)
    if not section.collapsed:
        return [*heading, *table, ""]
    noun = "repo" if len(repos) == 1 else "repos"
    return [*heading, "<details>",
            f"<summary>Show {len(repos)} {noun}</summary>", "", *table, "", "</details>", ""]


def render_profile(groups: dict[str, list[Repo]], config: Config) -> str:
    other = Section(OTHER_SECTION_TITLE, frozenset(), None, False, False, False, False, False, {})
    sections = (*config.sections, other)
    shown = [r for repos in groups.values() for r in repos]
    used_status_marks = [mark for mark, used in (
        (Mark(PRIVATE_MARK, "private"), any(r.is_private for r in shown)),
        (Mark(ARCHIVED_MARK, "archived"), any(r.is_archived for r in shown)),
    ) if used]
    lines = ["<!-- Generated by scripts/generate-profile.py from profile.toml. Do not edit by hand. -->",
             ""]
    if config.intro:
        lines += [config.intro, ""]
    lines += render_legend(used_status_marks)
    for section in sections:
        repos = groups.get(section.title)
        if repos:
            lines += render_section(section, repos, config.show_issue_counts)
    return "\n".join(lines).rstrip("\n") + "\n"


# --- Main -------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--org", required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    token = os.environ.get("GH_TOKEN")
    if not token:
        print("error: GH_TOKEN is not set", file=sys.stderr)
        return 1

    try:
        config = load_config(args.config)
        repos = fetch_repos(token, args.org, public_only="private" in config.excluded_kinds)
    except ProfileError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    groups = group_into_sections(repos, config, datetime.now(timezone.utc))
    if not groups:
        print(f"error: no visible repos in {args.org}; refusing to write an empty profile",
              file=sys.stderr)
        return 1

    args.output.write_text(render_profile(groups, config), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
