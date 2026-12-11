import datetime
import hashlib
import os
import time
from pathlib import Path

import requests
from dateutil import relativedelta
from lxml import etree

TOKEN = os.environ.get("ACCESS_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
if not TOKEN:
    raise RuntimeError("Missing ACCESS_TOKEN or GITHUB_TOKEN environment variable.")

HEADERS = {"Authorization": f"bearer {TOKEN}"}
USER_NAME = os.environ.get("USER_NAME", "renan-dias")
UPTIME_START = os.environ.get("UPTIME_START", "2017-03-04")
SVG_WIDTH_COLS = 60
LEFT_PIPE_COL = 37
RIGHT_PIPE_COL = 23

QUERY_COUNT = {
    "user_getter": 0,
    "owner_repos_stars": 0,
    "contributions_all_years": 0,
    "loc_query": 0,
    "recursive_loc": 0,
}


def format_plural(unit: int) -> str:
    return "s" if unit != 1 else ""


def format_uptime(start_iso: str) -> str:
    start_date = datetime.date.fromisoformat(start_iso)
    today = datetime.date.today()
    diff = relativedelta.relativedelta(today, start_date)
    cake = " 🎂" if (diff.months == 0 and diff.days == 0) else ""
    return (
        f"{diff.years} year{format_plural(diff.years)}, "
        f"{diff.months} month{format_plural(diff.months)}, "
        f"{diff.days} day{format_plural(diff.days)}{cake}"
    )


def graphql_post(func_name: str, query: str, variables: dict) -> dict:
    for attempt in range(3):
        resp = requests.post(
            "https://api.github.com/graphql",
            json={"query": query, "variables": variables},
            headers=HEADERS,
            timeout=30,
        )
        if resp.status_code == 200:
            payload = resp.json()
            if "errors" in payload:
                raise RuntimeError(f"{func_name} GraphQL errors: {payload['errors']}")
            return payload["data"]
        if resp.status_code in (403, 502, 503) and attempt < 2:
            time.sleep(2 ** (attempt + 1))
            continue
        raise RuntimeError(f"{func_name} failed with {resp.status_code}: {resp.text}")
    raise RuntimeError(f"{func_name} exceeded retries")


def user_getter(username: str) -> tuple[str, str, int]:
    QUERY_COUNT["user_getter"] += 1
    query = """
    query($login: String!) {
      user(login: $login) {
        id
        createdAt
        followers {
          totalCount
        }
      }
    }"""
    data = graphql_post("user_getter", query, {"login": username})["user"]
    return data["id"], data["createdAt"], int(data["followers"]["totalCount"])


def owner_repos_stars(username: str) -> tuple[int, int]:
    total_repos = 0
    total_stars = 0
    cursor = None
    query = """
    query($login: String!, $cursor: String) {
      user(login: $login) {
        repositories(first: 100, after: $cursor, ownerAffiliations: [OWNER]) {
          totalCount
          pageInfo {
            hasNextPage
            endCursor
          }
          nodes {
            stargazerCount
          }
        }
      }
    }"""
    while True:
        QUERY_COUNT["owner_repos_stars"] += 1
        repos = graphql_post(
            "owner_repos_stars", query, {"login": username, "cursor": cursor}
        )["user"]["repositories"]
        total_repos = int(repos["totalCount"])
        for node in repos["nodes"]:
            total_stars += int(node["stargazerCount"])
        if not repos["pageInfo"]["hasNextPage"]:
            break
        cursor = repos["pageInfo"]["endCursor"]
    return total_repos, total_stars


def total_contributions_all_years(username: str, created_at_iso: str) -> int:
    QUERY_COUNT["contributions_all_years"] += 1
    start_year = int(created_at_iso[:4])
    end_year = datetime.datetime.now(datetime.timezone.utc).year
    blocks = []
    for year in range(start_year, end_year + 1):
        blocks.append(
            f'y{year}: contributionsCollection(from: "{year}-01-01T00:00:00Z", '
            f'to: "{year}-12-31T23:59:59Z") {{ '
            "contributionCalendar { totalContributions } }"
        )
    query = f"""
    query($login: String!) {{
      user(login: $login) {{
        {' '.join(blocks)}
      }}
    }}"""
    user_data = graphql_post("contributions_all_years", query, {"login": username})["user"]
    return sum(
        int(user_data[f"y{year}"]["contributionCalendar"]["totalContributions"])
        for year in range(start_year, end_year + 1)
    )


def recursive_loc(
    owner: str,
    repo_name: str,
    author_id: str,
) -> tuple[int, int]:
    add_total = 0
    del_total = 0
    cursor = None
    batch_size = 50
    query_tpl = """
    query($owner: String!, $repo: String!, $authorId: ID!, $cursor: String, $first: Int!) {
      repository(owner: $owner, name: $repo) {
        defaultBranchRef {
          target {
            ... on Commit {
              history(first: $first, author: {id: $authorId}, after: $cursor) {
                pageInfo {
                  hasNextPage
                  endCursor
                }
                nodes {
                  additions
                  deletions
                }
              }
            }
          }
        }
      }
    }"""
    while True:
        QUERY_COUNT["recursive_loc"] += 1
        try:
            repo = graphql_post(
                "recursive_loc",
                query_tpl,
                {
                    "owner": owner,
                    "repo": repo_name,
                    "authorId": author_id,
                    "cursor": cursor,
                    "first": batch_size,
                },
            )["repository"]
        except RuntimeError as exc:
            if "502" in str(exc) and batch_size > 10:
                batch_size = 10
                continue
            raise
        branch = repo.get("defaultBranchRef") if repo else None
        target = (branch or {}).get("target") or {}
        history = target.get("history")
        if not history:
            break
        for node in history["nodes"]:
            add_total += int(node["additions"])
            del_total += int(node["deletions"])
        if not history["pageInfo"]["hasNextPage"]:
            break
        cursor = history["pageInfo"]["endCursor"]
    return add_total, del_total


def load_cache(cache_path: Path) -> dict[str, tuple[int, int, int]]:
    cache: dict[str, tuple[int, int, int]] = {}
    if not cache_path.exists():
        return cache
    for line in cache_path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 4:
            repo_hash, commits, adds, dels = parts
            cache[repo_hash] = (int(commits), int(adds), int(dels))
    return cache


def save_cache(cache_path: Path, cache: dict[str, tuple[int, int, int]]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"{repo_hash} {commits} {adds} {dels}"
        for repo_hash, (commits, adds, dels) in sorted(cache.items())
    ]
    cache_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def loc_and_commits_cached(username: str, author_id: str) -> tuple[int, int, int, int]:
    cache_file = Path("cache") / f"{hashlib.sha256(username.encode('utf-8')).hexdigest()}.txt"
    cache = load_cache(cache_file)
    updated_cache: dict[str, tuple[int, int, int]] = {}
    repo_list: list[tuple[str, str, int]] = []
    contrib_repos = 0
    cursor = None

    query = """
    query($login: String!, $authorId: ID!, $cursor: String) {
      user(login: $login) {
        repositories(
          first: 50,
          after: $cursor,
          ownerAffiliations: [OWNER, COLLABORATOR, ORGANIZATION_MEMBER]
        ) {
          totalCount
          pageInfo {
            hasNextPage
            endCursor
          }
          nodes {
            nameWithOwner
            defaultBranchRef {
              target {
                ... on Commit {
                  history(first: 1, author: {id: $authorId}) {
                    totalCount
                  }
                }
              }
            }
          }
        }
      }
    }"""

    while True:
        QUERY_COUNT["loc_query"] += 1
        repos = graphql_post(
            "loc_query",
            query,
            {"login": username, "authorId": author_id, "cursor": cursor},
        )["user"]["repositories"]
        contrib_repos = int(repos["totalCount"])
        for node in repos["nodes"]:
            full_name = node["nameWithOwner"]
            repo_hash = hashlib.sha256(full_name.encode("utf-8")).hexdigest()
            branch = node.get("defaultBranchRef")
            target = (branch or {}).get("target") or {}
            history = target.get("history")
            authored_commits = int(history["totalCount"]) if history else 0
            repo_list.append((full_name, repo_hash, authored_commits))
        if not repos["pageInfo"]["hasNextPage"]:
            break
        cursor = repos["pageInfo"]["endCursor"]

    try:
        uncached_processed = 0
        for full_name, repo_hash, authored_commits in repo_list:
            if authored_commits == 0:
                updated_cache[repo_hash] = (0, 0, 0)
                continue
            cached_entry = cache.get(repo_hash)
            if cached_entry and cached_entry[0] == authored_commits:
                updated_cache[repo_hash] = cached_entry
                continue
            owner, repo_name = full_name.split("/", 1)
            add_total, del_total = recursive_loc(owner, repo_name, author_id)
            updated_cache[repo_hash] = (authored_commits, add_total, del_total)
            uncached_processed += 1
            if uncached_processed % 10 == 0:
                merged = dict(cache)
                merged.update(updated_cache)
                save_cache(cache_file, merged)
    finally:
        merged = dict(cache)
        merged.update(updated_cache)
        save_cache(cache_file, merged)

    total_authored_commits = sum(v[0] for v in merged.values())
    total_add = sum(v[1] for v in merged.values())
    total_del = sum(v[2] for v in merged.values())
    return max(contrib_repos, len(merged)), total_authored_commits, total_add, total_del


def load_meta(meta_path: Path) -> tuple[int, int]:
    if not meta_path.exists():
        return 0, 0
    parts = meta_path.read_text(encoding="utf-8").strip().split()
    if len(parts) == 2:
        return int(parts[0]), int(parts[1])
    return 0, 0


def save_meta(meta_path: Path, repos: int, contrib_repos: int) -> None:
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(f"{repos} {contrib_repos}\n", encoding="utf-8")


def make_dots(width: int) -> str:
    if width <= 1:
        return " "
    if width == 2:
        return ". "
    return " " + ("." * (width - 2)) + " "


def set_text(root: etree._Element, element_id: str, text: str) -> None:
    el = root.find(f".//*[@id='{element_id}']")
    if el is not None:
        el.text = text


def svg_overwrite(
    filename: Path,
    age_str: str,
    repo_count: int,
    contrib_count: int,
    star_count: int,
    commit_count: int,
    follower_count: int,
    loc_add: int,
    loc_del: int,
) -> None:
    parser = etree.XMLParser(remove_blank_text=False)
    tree = etree.parse(str(filename), parser)
    root = tree.getroot()

    repo_str = f"{repo_count:,}"
    contrib_str = f"{contrib_count:,}"
    star_str = f"{star_count:,}"
    commit_str = f"{commit_count:,}"
    follower_str = f"{follower_count:,}"
    loc_net_str = f"{(loc_add - loc_del):,}"
    loc_add_str = f"{loc_add:,}"
    loc_del_str = f"{loc_del:,}"

    set_text(root, "age_data", age_str)
    set_text(root, "age_data_dots", make_dots(SVG_WIDTH_COLS - 9 - len(age_str)))

    set_text(root, "repo_data", repo_str)
    set_text(root, "contrib_data", contrib_str)
    set_text(root, "star_data", star_str)
    set_text(
        root,
        "repo_data_dots",
        make_dots(LEFT_PIPE_COL - 24 - len(repo_str) - len(contrib_str)),
    )
    set_text(root, "star_data_dots", make_dots(RIGHT_PIPE_COL - 9 - len(star_str)))

    set_text(root, "commit_data", commit_str)
    set_text(root, "follower_data", follower_str)
    set_text(root, "commit_data_dots", make_dots(LEFT_PIPE_COL - 10 - len(commit_str)))
    set_text(
        root,
        "follower_data_dots",
        make_dots(RIGHT_PIPE_COL - 13 - len(follower_str)),
    )

    set_text(root, "loc_data", loc_net_str)
    set_text(root, "loc_add", loc_add_str)
    set_text(root, "loc_del", loc_del_str)
    loc_remaining = SVG_WIDTH_COLS - 27 - (len(loc_net_str) + len(loc_add_str) + len(loc_del_str))
    set_text(root, "loc_data_dots", make_dots(loc_remaining) if loc_remaining >= 1 else " ")
    set_text(root, "loc_del_dots", "")

    tree.write(str(filename), encoding="utf-8", xml_declaration=True)


def main() -> None:
    t0 = time.perf_counter()
    author_id, created_at, followers = user_getter(USER_NAME)
    age_str = format_uptime(UPTIME_START)
    repos, stars = owner_repos_stars(USER_NAME)
    contributions = total_contributions_all_years(USER_NAME, created_at)
    contrib_repos, authored_commits, loc_add, loc_del = loc_and_commits_cached(
        USER_NAME, author_id
    )
    meta_path = Path("cache") / "meta.txt"
    prev_repos, prev_contrib = load_meta(meta_path)
    repos = max(repos, prev_repos)
    contrib_repos = max(contrib_repos, prev_contrib)
    save_meta(meta_path, repos, contrib_repos)
    commit_total = max(contributions, authored_commits)

    for svg_name in ("dark_mode.svg", "light_mode.svg"):
        svg_overwrite(
            Path(svg_name),
            age_str,
            repos,
            contrib_repos,
            stars,
            commit_total,
            followers,
            loc_add,
            loc_del,
        )

    elapsed = time.perf_counter() - t0
    print(f"Updated SVGs for {USER_NAME} in {elapsed:.2f}s")
    print(
        f"Stats -> Uptime: {age_str} | Repos: {repos} (Contrib: {contrib_repos}) | "
        f"Stars: {stars} | Commits: {commit_total} (calendar={contributions}, authored={authored_commits}) | "
        f"Followers: {followers} | LOC: {loc_add - loc_del:,} ({loc_add:,}++, {loc_del:,}--)"
    )
    print("GraphQL calls:", QUERY_COUNT)


if __name__ == "__main__":
    main()
