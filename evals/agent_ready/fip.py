"""Bring the FIP parts of features.yaml up to date with the published FIP "Virtual Human Platform".

Starts from the FIP nanopublication named in features.yaml, follows npx:supersedes to the latest version, reads its
declarations through the declaration index, and rewrites: the fip block, the label, status and declaration
nanopublications of every FIP entry under a feature and under not_ablatable, and the list of unmapped declarations
(question-FER pairs of the FIP that no feature or not_ablatable entry names yet). Entries whose pair is no longer
in the FIP are dropped. Which feature carries which pair is written by hand and kept.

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
PREFIXES = """PREFIX npa: <http://purl.org/nanopub/admin/>
PREFIX np: <http://www.nanopub.org/nschema#>
PREFIX npx: <http://purl.org/nanopub/x/>
PREFIX fip: <https://w3id.org/fair/fip/terms/>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
"""
STATUS = {"declares-current-use-of": "current", "declares-planned-use-of": "planned",
          "declares-planned-replacement-of": "to be replaced"}


def select(query: str) -> list[dict]:
    """Rows of a SPARQL SELECT on the nanopublication network, as dicts of strings."""
    body = urllib.parse.urlencode({"query": PREFIXES + query}).encode()
    request = urllib.request.Request(ENDPOINT, body, {"Accept": "application/sparql-results+json"})
    with urllib.request.urlopen(request, timeout=120) as response:
        result = json.load(response)
    return [{k: v["value"] for k, v in row.items()} for row in result["results"]["bindings"]]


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
    """The FIP that a nanopublication introduces: its IRI, label, version, community and declaration index."""
    rows = select(f"""SELECT ?fip ?label ?version ?community ?index WHERE {{
      GRAPH npa:graph {{ <{nanopub}> np:hasAssertion ?a . }}
      GRAPH ?a {{ ?fip a fip:FAIR-Implementation-Profile ; rdfs:label ?label ; fip:declared-by ?community ;
                  fip:has-declaration-index ?index ; ?v ?version . FILTER(STRENDS(STR(?v), "/version")) }} }}""")
    if len(rows) != 1:
        raise SystemExit(f"{nanopub}: expected one FIP, found {len(rows)}")
    row = rows[0]
    return {"iri": row["fip"], "label": row["label"], "version": row["version"], "nanopublication": nanopub,
            "declaration_index": row["index"], "community": row["community"]}


def declarations(index: str) -> dict[tuple[str, str], dict]:
    """Each question-FER pair of the FIP, with its status and the declaration nanopublications that make it."""
    rows = select(f"""SELECT ?el ?q ?rel ?fer WHERE {{
      GRAPH ?i {{ <{index}> npx:includesElement ?el . }}
      GRAPH npa:graph {{ ?el np:hasAssertion ?a . }}
      GRAPH ?a {{ ?d fip:refers-to-question ?q ; ?rel ?fer .
                  FILTER(?rel IN (fip:declares-current-use-of, fip:declares-planned-use-of, fip:declares-planned-replacement-of)) }} }}""")
    pairs: dict[tuple[str, str], dict] = {}
    for row in rows:
        pair = pairs.setdefault((row["q"].rsplit("-Question-", 1)[1], row["fer"]), {"status": set(), "declarations": set()})
        pair["status"].add(STATUS[row["rel"].rsplit("/", 1)[1]])
        pair["declarations"].add(row["el"])
    return pairs


def labels(fers: list[str]) -> dict[str, str]:
    """The label of each FER, from the nanopublication that defines it."""
    found = {}
    for start in range(0, len(fers), 40):
        values = " ".join(f"<{fer}>" for fer in fers[start:start + 40])
        for row in select(f"SELECT ?fer (MIN(STR(?l)) AS ?label) WHERE {{ VALUES ?fer {{ {values} }} GRAPH ?g {{ ?fer rdfs:label ?l }} }} GROUP BY ?fer"):
            found[row["fer"]] = row["label"].strip()
    return found


def updated(entries: list[dict], pairs: dict, names: dict, used: set) -> list[dict]:
    """The entries whose pair is still in the FIP, each once per list, with label, status and declarations from the FIP.
    A pair may stand under several features: one declaration can count for more than one feature."""
    kept, seen = [], set()
    for entry in entries:
        pair = (entry["question"], entry["fer"])
        if pair in seen:
            print(f"listed twice in one list, kept the first: {pair[0]} {entry.get('label', pair[1])}", file=sys.stderr)
            continue
        if pair not in pairs:
            print(f"no longer in the FIP: {pair[0]} {entry.get('label', pair[1])}", file=sys.stderr)
            continue
        seen.add(pair)
        used.add(pair)
        kept.append(entry | {"label": names.get(entry["fer"], entry.get("label", "")),
                             "status": sorted(pairs[pair]["status"]), "declarations": sorted(pairs[pair]["declarations"])})
    return kept


def text(value) -> str:
    """A scalar or a list of scalars as YAML: plain when it reads back the same, else quoted."""
    if isinstance(value, list):
        return "[" + ", ".join(text(v) for v in value) + "]"
    value = str(value)
    if value.startswith("http") and " " not in value and "," not in value:
        return value
    plain = value == value.strip() and not any(c in value for c in ":#[]{},'\"|&*!%@`") and yaml.safe_load(value) == value
    return value if plain else json.dumps(value, ensure_ascii=False)


def emit(items: dict | list, indent: int = 0) -> list[str]:
    """features.yaml in its own layout: blocks for mappings and lists of mappings, flow style for lists of scalars."""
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
    nanopub = latest(data["fip"]["nanopublication"])
    fip = profile(nanopub)
    pairs = declarations(fip["declaration_index"])
    names = labels(sorted({fer for _, fer in pairs}))
    used: set = set()
    for feature in data["features"]:
        feature["fip"] = updated(feature.get("fip") or [], pairs, names, used)
    data["not_ablatable"] = updated(data.get("not_ablatable") or [], pairs, names, used)
    data["unmapped"] = [{"question": q, "label": names.get(fer, ""), "fer": fer, "status": sorted(p["status"]),
                         "declarations": sorted(p["declarations"])} for (q, fer), p in sorted(pairs.items()) if (q, fer) not in used]
    data["fip"] = fip
    order = ["fip", "classes", "features", "conditions", "proposed_conditions", "not_ablatable", "unmapped"]
    out = header + "\n" + "\n\n".join("\n".join(emit({k: data[k]})) for k in order if k in data) + "\n"
    if args.check:
        sys.exit(0 if out == source else 1)
    args.file.write_text(out)
    print(f"FIP {fip['label']} {fip['version']}: {len(pairs)} declared pairs, {len(used)} mapped, {len(data['unmapped'])} unmapped")


if __name__ == "__main__":
    main()
