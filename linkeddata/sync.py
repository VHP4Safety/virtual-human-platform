"""Sync tools (cloud repository) and case studies (ui-casestudy-config) from GitHub into a running platform.

Compare each source at the commit the platform has with the latest commit, and apply only what changed to the
records on the platform through the API, so that edits made on the platform stay. When a field changed on both sides,
keep the platform's value and print the conflict. Add the commit authors to each changed record as schema:contributor.

    python -m linkeddata.sync --site https://pseudo.platform.vhp4safety.nl --token-file token --state state.json
    python -m linkeddata.sync ... --apply

Without --apply, send previews only. With --apply, write the new commits to the state file. Set GITHUB_TOKEN to avoid
the GitHub rate limit.
"""

import argparse
import importlib
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import yaml
from rdflib import Graph, URIRef
from rdflib.namespace import RDF, SDO

LAUNCH = Path(__file__).parent / "launch"
SOURCES = ("tools", "casestudies")
RAW = re.compile(r"https://raw\.githubusercontent\.com/(?P<repo>[^/]+/[^/]+)/refs/heads/(?P<branch>[^/]+)/(?P<path>.+)")
# Map cloud.vhp4safety.nl addresses to the docs folder of the cloud repository, which it serves.
SERVED = {"https://cloud.vhp4safety.nl/service/": ("VHP4Safety/cloud", "docs/service/")}
BOTS = {"actions-user", "github-actions[bot]", "web-flow", "dependabot[bot]"}


def fetch(url: str, accept: str = "application/json", token: str | None = None, data: bytes | None = None, method: str | None = None,
          headers: dict | None = None) -> tuple[int, bytes, dict]:
    sent = {"Accept": accept, "User-Agent": "vhp4safety-platform-sync", **(headers or {})}
    if token:
        sent["Authorization"] = ("token " if "api.github.com" in url else "Bearer ") + token
    request = urllib.request.Request(url, data=data, method=method, headers=sent)
    try:
        with urllib.request.urlopen(request, timeout=120) as answer:
            return answer.status, answer.read(), {key.lower(): value for key, value in answer.headers.items()}
    except urllib.error.HTTPError as problem:
        return problem.code, problem.read(), {key.lower(): value for key, value in problem.headers.items()}


class GitHub:
    def __init__(self):
        self.token = os.environ.get("GITHUB_TOKEN")

    def api(self, path: str):
        # Retry GitHub server errors, which pass within seconds.
        for attempt in range(4):
            status, body, _ = fetch("https://api.github.com/" + path, token=self.token)
            if status < 500:
                break
            time.sleep(5 * (attempt + 1))
        if status != 200:
            sys.exit(f"GitHub {path}: {status} {body[:200]!r}")
        return json.loads(body)

    def name(self, login: str | None) -> str | None:
        return self.api(f"users/{login}").get("name") if login else None

    def head(self, repo: str, branch: str) -> str:
        return self.api(f"repos/{repo}/commits/{branch}")["sha"]

    def file(self, repo: str, sha: str, path: str) -> bytes | None:
        status, body, _ = fetch(f"https://raw.githubusercontent.com/{repo}/{sha}/{path}", accept="*/*")
        return body if status == 200 else None

    def authors(self, repo: str, base: str, head: str) -> dict[str, list[dict]]:
        """Return who changed each file between the two commits, leaving out bots."""
        found = {}
        if base == head:
            return found
        for commit in self.api(f"repos/{repo}/compare/{base}...{head}")["commits"]:
            login = (commit.get("author") or {}).get("login")
            if login in BOTS or commit["commit"]["author"]["name"] == "GitHub Action":
                continue
            person = {"login": login, "name": commit["commit"]["author"]["name"], "commit": commit["html_url"]}
            for changed in self.api(f"repos/{repo}/commits/{commit['sha']}")["files"]:
                found.setdefault(changed["filename"], [])
                if person["login"] not in [known["login"] for known in found[changed["filename"]]]:
                    found[changed["filename"]].append(person)
        return found


def spec_of(name: str) -> dict:
    return yaml.safe_load((LAUNCH / f"{name}.yaml").read_text())


def located(url: str) -> tuple[str, str, str]:
    """Split a raw.githubusercontent.com URL into repository, branch and path."""
    match = RAW.fullmatch(url)
    if not match:
        sys.exit(f"Not a raw GitHub address: {url}")
    return match["repo"], match["branch"], match["path"]


def contents_at(name: str, spec: dict, github: GitHub, sha: str) -> tuple[dict[str, bytes], dict[str, str]]:
    """Download the files of a source at a commit, keyed as its parser expects, with the path of each file."""
    contents, paths = {}, {}
    if "files" in spec:
        for key, url in spec["files"].items():
            repo, _, path = located(url)
            found = github.file(repo, sha, path)
            if found is not None:
                contents[key], paths[key] = found, path
    else:
        repo, _, path = located(spec["url"])
        contents[name], paths[name] = github.file(repo, sha, path), path
        prefix, (served_repo, folder) = next((prefix, place) for prefix, place in SERVED.items() if spec["entries"].startswith(prefix))
        for key in json.loads(contents[name]):
            detail = spec["entries"].replace(prefix, folder).replace("{key}", key)
            found = github.file(served_repo, sha, detail)
            if found is not None:
                contents[key], paths[key] = found, detail
    return contents, paths


def parsed_records(name: str, contents: dict[str, bytes], base: str) -> dict[str, Graph]:
    """Parse and convert a source the same way an import does, and return its records by address."""
    from database import records
    from linkeddata import imports
    from linkeddata.profile import settings

    parser = importlib.import_module(f"linkeddata.launch.{name}")
    data = imports.convert(parser.parse(contents), base)
    classes = [of_class for kind in settings()["kinds"].values() for of_class in records.within(kind)]
    return {listed[0]["iri"]: own for listed, own in imports.records_of(data, classes, name)}


def stored(found: Graph, iri: str, before: Graph) -> Graph:
    """Save a record in the temporary database and read it back, so that its parts get the same addresses as on the
    platform."""
    import database
    from database import records

    with database.session() as db, db.begin():
        records.save(db, found, iri, before)
    kept = records.described(records.read([iri]), iri)
    with database.session() as db, db.begin():
        records.delete(db, iri)
    return kept


def renames(base: Graph, head: Graph) -> dict[str, str]:
    """Find parts whose address changed in the source, such as a renamed case study step, and map old to new."""
    def subjects(graph):
        return {str(subject) for subject in graph.subjects() if isinstance(subject, URIRef)}
    old, new = subjects(base) - subjects(head), subjects(head) - subjects(base)
    candidates = {}
    for before in old:
        for after in new:
            first, second = before.split("#")[0].split("/"), after.split("#")[0].split("/")
            if len(first) != len(second) or before.partition("#")[2] != after.partition("#")[2]:
                continue
            differ = [position for position in range(len(first)) if first[position] != second[position]]
            if len(differ) == 1:
                position = differ[0]
                key = ("/".join(first[:position + 1]), "/".join(second[:position + 1]))
                candidates[key] = candidates.get(key, 0) + 1
    found = {}
    for (before, after), _ in sorted(candidates.items(), key=lambda item: -item[1]):
        under = [subject for subject in old if subject == before or subject.startswith((before + "/", before + "#"))]
        if under and all(after + subject[len(before):] in new for subject in under) and not any(before.startswith(known) for known in found):
            found[before] = after
    return found


def renamed(graph: Graph, moves: dict[str, str]) -> Graph:
    def moved(node):
        if isinstance(node, URIRef):
            for before, after in moves.items():
                if str(node) == before or str(node).startswith((before + "/", before + "#")):
                    return URIRef(after + str(node)[len(before):])
        return node
    result = Graph()
    for subject, predicate, value in graph:
        result.add((moved(subject), predicate, moved(value)))
    return result


def merged(base: Graph, head: Graph, current: Graph) -> tuple[Graph, list[str]]:
    """Apply the changes from base to head onto current, field by field, and list the fields changed on both sides."""
    def values(graph):
        found = {}
        for subject, predicate, value in graph:
            found.setdefault((subject, predicate), set()).add(value)
        return found
    before, after, now = values(base), values(head), values(current)
    result, conflicts = Graph(), []
    for statement in current:
        result.add(statement)
    for key in set(before) | set(after):
        if before.get(key, set()) == after.get(key, set()):
            continue
        if now.get(key, set()) != before.get(key, set()):
            if now.get(key, set()) != after.get(key, set()):
                conflicts.append(f"{key[0]} {key[1]}: the platform has {sorted(map(str, now.get(key, set())))}, the source {sorted(map(str, after.get(key, set())))}")
            continue
        for value in now.get(key, set()):
            result.remove((key[0], key[1], value))
        for value in after.get(key, set()):
            result.add((key[0], key[1], value))
    return result, conflicts


class Platform:
    def __init__(self, site: str, token: str, apply: bool):
        self.site, self.token, self.apply = site.rstrip("/") + "/", token, apply

    def path(self, iri: str) -> str:
        return urllib.parse.quote(iri.removeprefix(self.site), safe="/") if iri.startswith(self.site) else urllib.parse.quote(iri, safe="")

    def get(self, iri: str) -> tuple[Graph | None, str | None]:
        status, body, headers = fetch(self.site + "api/" + self.path(iri), accept="application/n-triples", token=self.token)
        if status != 200:
            return None, None
        from database import records
        return records.described(Graph().parse(data=body.decode(), format="nt"), iri), headers.get("etag")

    def put(self, iri: str, found: Graph, version: str | None) -> tuple[int, dict]:
        query = "" if self.apply else "?preview=true"
        condition = {"If-Match": version} if version else {"If-None-Match": "*"}
        status, body, _ = fetch(self.site + "api/" + self.path(iri) + query, accept="application/json", token=self.token, method="PUT",
                                data=found.serialize(format="turtle").encode(), headers={"Content-Type": "text/turtle", **condition})
        return status, json.loads(body or b"null")

    def people(self) -> list[dict]:
        found, page = [], 1
        while True:
            status, body, _ = fetch(f"{self.site}api/people?page_size=200&page={page}")
            got = json.loads(body)["@graph"] if status == 200 else []
            found += got
            if len(got) < 200:
                return found
            page += 1


def contributor(person: dict, people: list[dict]) -> str | None:
    """Find the person record of a GitHub author: by a link to their GitHub account, else by name."""
    def links(record):
        listed = record.get("sameAs") if isinstance(record.get("sameAs"), list) else [record["sameAs"]] if record.get("sameAs") else []
        return [value["@id"] if isinstance(value, dict) else value for value in listed]
    if person["login"]:
        for record in people:
            if f"https://github.com/{person['login']}".lower() in [link.lower() for link in links(record)]:
                return record["@id"]
    named = [record for record in people if (record.get("name") or "").casefold() == (person["name"] or "").casefold()]
    named.sort(key=lambda record: not any("orcid.org" in link for link in links(record)))
    return named[0]["@id"] if named else None


def sync(name: str, platform: Platform, github: GitHub, state: dict, people: list[dict]) -> bool:
    spec = spec_of(name)
    repo, branch, _ = located(spec["files"]["crate"] if "files" in spec else spec["url"])
    base, head = state.get(name), github.head(repo, branch)
    if not base:
        sys.exit(f"No commit of {name} in the state file: add the commit that the platform has.")
    print(f"== {name}: {repo} {base[:8]} -> {head[:8]}")
    if base == head:
        print("   no change")
        return True
    old, paths = contents_at(name, spec, github, base)
    new, new_paths = contents_at(name, spec, github, head)
    paths.update(new_paths)
    before, after = parsed_records(name, old, platform.site), parsed_records(name, new, platform.site)
    authors = github.authors(repo, base, head)
    primary = {"tools": str(SDO.SoftwareApplication), "casestudies": "https://bioschemas.org/draft_terms/Study"}[name]
    if name == "tools":
        files_of = {platform.site + "tools/" + entry["id"]: {paths[key]} for key, entry in json.loads(new[name]).items() if key in paths}
    else:
        files_of = {platform.site + "casestudies/" + key: {paths[key], paths["crate"]} for key in paths if key != "crate"}
    ok = True
    for iri in sorted(set(before) - set(after)):
        print(f"   removed from the source, kept on the platform: {iri}")
    for iri in sorted(after):
        current, version = platform.get(iri)
        if current is None:
            current = Graph()
        main = (URIRef(iri), RDF.type, URIRef(primary)) in after[iri]
        if version and not main:
            # Skip people, organisations and publications that already exist.
            continue
        moves = renames(before.get(iri, Graph()), after[iri])
        moved = renamed(current, moves)
        # Save each version next to the record at the same addresses, so that the part names line up.
        old_stored = renamed(stored(before[iri], iri, current), moves) if iri in before else Graph()
        new_stored = stored(after[iri], iri, moved)
        result, conflicts = merged(old_stored, new_stored, moved) if version else (new_stored, [])
        if not len(result ^ current):
            continue
        names, added = [], []
        for path in sorted(files_of.get(iri, set())):
            for person in authors.get(path, []):
                record = contributor(person, people) or contributor({**person, "login": None, "name": github.name(person["login"])}, people)
                names.append(f"{person['name']} ({record or 'no person record'})")
                if record:
                    added.append((URIRef(iri), SDO.contributor, URIRef(record)))
        credited = Graph()
        for statement in [*result, *added]:
            credited.add(statement)
        status, answer = platform.put(iri, credited, version)
        if status == 422 and "Unknown field 'contributor'" in str(answer.get("detail")):
            names.append("not recorded: this kind has no contributor field")
            status, answer = platform.put(iri, result, version)
        what = "added" if not version else "changed"
        print(f"   {'written' if platform.apply else 'preview'} {status} {what} {iri}" + (f"  renamed: {moves}" if moves else ""))
        if names:
            print(f"      contributors: {', '.join(names)}")
        for conflict in conflicts:
            print(f"      kept as on the platform: {conflict}")
        if status not in (200, 201):
            print(f"      {json.dumps(answer)[:500]}")
            ok = False
        elif not platform.apply:
            counts = {}
            def walk(found):
                for edge in found:
                    if edge["status"] != "kept":
                        counts.setdefault((edge["status"], edge["property"]), []).append(edge["value"][:60])
                    walk(edge.get("parts", []))
            walk(answer.get("edges", []))
            for (status_of, field), values in sorted(counts.items()):
                print(f"      {status_of} {field}: {len(values)}, such as {'; '.join(sorted(set(values))[:3])}")
        elif answer.get("change"):
            print(f"      {platform.site.rstrip('/')}{answer['change']}")
    if ok and platform.apply:
        state[name] = head
    return ok


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--site", required=True, help="The platform, such as https://pseudo.platform.vhp4safety.nl")
    parser.add_argument("--token-file", required=True, help="A file with a write token of the platform for the kinds of the sources")
    parser.add_argument("--state", required=True, help="The JSON file with the commit of each source that the platform has")
    parser.add_argument("--source", choices=SOURCES, action="append", help="Only this source; by default both")
    parser.add_argument("--apply", action="store_true", help="Store the changes; without it, they are only previewed")
    args = parser.parse_args()
    state_file = Path(args.state)
    state = json.loads(state_file.read_text())
    platform = Platform(args.site, Path(args.token_file).read_text().strip(), args.apply)
    github = GitHub()
    people = platform.people()
    with tempfile.TemporaryDirectory() as folder:
        import database
        database.STATE_DIR = Path(folder)
        ok = True
        for name in args.source or SOURCES:
            ok = sync(name, platform, github, state, people) and ok
    if args.apply:
        state_file.write_text(json.dumps(state, indent=2) + "\n")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
