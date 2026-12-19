"""Bring the FIP parts of features.yaml up to date with the published FIP "Virtual Human Platform".

features.yaml keeps three things apart (schema: agent_ready.linkml.yaml): the resources the FIP names, the declarations
of the FIP, one per declaration nanopublication, and the features of the platform. A feature names the question-resource
pairs it implements (written by hand); those stay the same across versions of the FIP, while every new version
publishes its declarations with new IRIs. This script starts from the FIP nanopublication in the file, follows
npx:supersedes to the latest version, and rewrites fip, resources, declarations, the declarations of each feature (those
that state its pairs) and unmapped (pairs of the FIP that no feature implements and no kept entry names). A pair may
stand under several features; pairs no longer in the FIP are dropped.

    python evals/agent_ready/fip.py            # update features.yaml
    python evals/agent_ready/fip.py --check    # exit 1 if features.yaml is not up to date
"""

import argparse
import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ENDPOINT = "https://query.knowledgepixels.com/repo/full"
FIP = "https://w3id.org/fair/fip/terms/"
PREFIXES = f"""PREFIX npa: <http://purl.org/nanopub/admin/>
PREFIX np: <http://www.nanopub.org/nschema#>
PREFIX npx: <http://purl.org/nanopub/x/>
PREFIX fip: <{FIP}>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
"""
# The relations of a declaration to its resources, and their keys in features.yaml.
RELATIONS = {"declares-current-use-of": "uses", "declares-planned-use-of": "plans", "declares-planned-replacement-of": "replaces"}
ORDER = ["fip", "resources", "declarations", "features", "conditions", "proposed", "kept", "unmapped"]


def select(query: str) -> list[dict]:
    """Rows of a SPARQL SELECT on the nanopublication network, as dicts of strings."""
    body = urllib.parse.urlencode({"query": PREFIXES + query}).encode()
    request = urllib.request.Request(ENDPOINT, body, {"Accept": "application/sparql-results+json"})
    with urllib.request.urlopen(request, timeout=120) as response:
        result = json.load(response)
    return [{k: v["value"] for k, v in row.items()} for row in result["results"]["bindings"]]


def curie(iri: str) -> str:
    """fip: terms as CURIEs, other IRIs as they are."""
    return "fip:" + iri[len(FIP):] if iri.startswith(FIP) else iri


def latest(nanopub: str) -> str:
    """The newest FIP nanopublication that supersedes this one, step by step."""
    while True:
        newer = select(f"""SELECT DISTINCT ?np WHERE {{
          GRAPH npa:graph {{ ?np npa:hasValidSignatureForPublicKey ?key ; np:hasPublicationInfo ?info ; np:hasAssertion ?a . }}
          GRAPH ?info {{ ?np npx:supersedes <{nanopub}> . }}
          GRAPH ?a {{ ?fip a fip:FAIR-Implementation-Profile . }} }}""")
        if not newer:
            return nanopub
        if len(newer) > 1:
            raise SystemExit(f"{nanopub} is superseded by more than one FIP: {[r['np'] for r in newer]}")
        nanopub = newer[0]["np"]


def profile(nanopub: str) -> dict:
    """The FIP that a nanopublication introduces."""
    rows = select(f"""SELECT ?fip ?label ?version ?community ?index WHERE {{
      GRAPH npa:graph {{ <{nanopub}> np:hasAssertion ?a . }}
      GRAPH ?a {{ ?fip a fip:FAIR-Implementation-Profile ; rdfs:label ?label ; fip:declared-by ?community ;
                  fip:has-declaration-index ?index ; ?v ?version . FILTER(STRENDS(STR(?v), "/version")) }} }}""")
    if len(rows) != 1:
        raise SystemExit(f"{nanopub}: expected one FIP, found {len(rows)}")
    row = rows[0]
    return {"id": row["fip"], "label": row["label"], "version": row["version"], "nanopublication": nanopub,
            "index": row["index"], "community": row["community"]}


def declarations(index: str) -> list[dict]:
    """The declarations of the FIP that name resources, one per declaration, with the resources under each relation."""
    rows = select(f"""SELECT ?np ?d ?q ?rel ?fer WHERE {{
      GRAPH ?i {{ <{index}> npx:includesElement ?np . }}
      GRAPH npa:graph {{ ?np np:hasAssertion ?a . }}
      GRAPH ?a {{ ?d fip:refers-to-question ?q ; ?rel ?fer .
                  FILTER(?rel IN (fip:declares-current-use-of, fip:declares-planned-use-of, fip:declares-planned-replacement-of)) }} }}""")
    found: dict[str, dict] = {}
    for row in rows:
        entry = found.setdefault(row["d"], {"id": row["d"], "nanopublication": row["np"], "question": curie(row["q"])})
        key = RELATIONS[row["rel"].rsplit("/", 1)[1]]
        entry[key] = sorted(set(entry.get(key, [])) | {row["fer"]})
    return sorted(found.values(), key=lambda d: (d["question"], d["id"]))


def labels(resources: list[str]) -> dict[str, str]:
    """The label of each resource, from the nanopublication that defines it (the first label, for a stable result)."""
    found = {}
    for start in range(0, len(resources), 40):
        values = " ".join(f"<{iri}>" for iri in resources[start:start + 40])
        for row in select(f"SELECT ?fer (MIN(STR(?l)) AS ?label) WHERE {{ VALUES ?fer {{ {values} }} GRAPH ?g {{ ?fer rdfs:label ?l }} }} GROUP BY ?fer"):
            found[row["fer"]] = row["label"].strip()
    return found


def pairs_of(declaration: dict) -> set[tuple[str, str]]:
    """The question-resource pairs a declaration states."""
    return {(declaration["question"], iri) for key in RELATIONS.values() for iri in declaration.get(key, [])}


def still_declared(entries: list[dict], declared: set, where: str) -> list[dict]:
    """The entries whose pair is in the FIP, each once in this list."""
    out, seen = [], set()
    for entry in entries or []:
        pair = (entry["question"], entry["resource"])
        if pair in seen:
            print(f"{where}: listed twice, kept the first: {pair[0]} {pair[1]}", file=sys.stderr)
        elif pair not in declared:
            print(f"{where}: no longer in the FIP: {pair[0]} {pair[1]}", file=sys.stderr)
        else:
            seen.add(pair)
            out.append(entry)
    return out


def text(value, in_list: bool = False) -> str:
    """A scalar or a list of scalars as YAML: plain when it reads back the same where it stands, else quoted."""
    if isinstance(value, list):
        return "[" + ", ".join(text(v, in_list=True) for v in value) + "]"
    value = str(value)
    try:
        same = yaml.safe_load(f"[{value}]") == [value] if in_list else yaml.safe_load(value) == value
    except yaml.YAMLError:
        same = False
    plain = (same and value == value.strip() and value[:1] not in "-?:,[]{}#&*!|>'\"%@`" and ": " not in value
             and " #" not in value and "," not in value)
    return value if plain else json.dumps(value, ensure_ascii=False)


def emit(items: dict, indent: int = 0) -> list[str]:
    """YAML in the layout of features.yaml: blocks for mappings and lists of mappings, flow style for lists of scalars."""
    pad, lines = " " * indent, []
    for key, value in items.items():
        if isinstance(value, dict):
            lines += [f"{pad}{key}:"] + emit(value, indent + 2)
        elif isinstance(value, list) and value and isinstance(value[0], dict):
            lines.append(f"{pad}{key}:")
            for entry in value:
                block = emit(entry, indent + 4)
                lines += [f"{pad}  - {block[0].lstrip()}"] + block[1:]
        else:
            lines.append(f"{pad}{key}: {text(value)}")
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--file", default=HERE / "features.yaml", type=Path)
    parser.add_argument("--check", action="store_true", help="exit 1 if the file is not up to date")
    args = parser.parse_args()
    source = args.file.read_text()
    lines = source.splitlines(keepends=True)
    header = "".join(lines[:next(i for i, line in enumerate(lines) if not line.startswith("#"))])
    data = yaml.safe_load(source)
    fip = profile(latest(data["fip"]["nanopublication"]))
    found = declarations(fip["index"])
    declared = set().union(*(pairs_of(d) for d in found))
    names = labels(sorted({iri for _, iri in declared}))
    named: set = set()
    for feature in data["features"]:
        feature["implements"] = still_declared(feature.get("implements"), declared, feature["id"])
        pairs = {(e["question"], e["resource"]) for e in feature["implements"]}
        named |= pairs
        feature["declarations"] = [d["id"] for d in found if pairs_of(d) & pairs]
    data["kept"] = still_declared(data.get("kept"), declared, "kept")
    named |= {(e["question"], e["resource"]) for e in data["kept"]}
    data["unmapped"] = [{"question": q, "resource": iri} for q, iri in sorted(declared - named)]
    data["fip"] = fip
    data["resources"] = [{"id": iri, "label": names.get(iri, "")}
                         for iri in sorted({iri for _, iri in declared}, key=lambda i: (names.get(i, "").lower(), i))]
    data["declarations"] = found
    out = header + "\n" + "\n\n".join("\n".join(emit({k: data[k]})) for k in ORDER if k in data) + "\n"
    if args.check:
        sys.exit(0 if out == source else 1)
    args.file.write_text(out)
    print(f"FIP {fip['label']} {fip['version']}: {len(found)} declarations naming {len(names)} resources in {len(declared)} "
          f"question-resource pairs; {len(declared) - len(data['unmapped'])} implemented or kept, {len(data['unmapped'])} unmapped")


if __name__ == "__main__":
    main()
