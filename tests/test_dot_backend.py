"""Opt-in DOT scanner backend for JoernParser (``dot_backend="scanner"``).

Self-contained: every input is an inline DOT string written to ``tmp_path``;
Joern is never run. Parity reference is the unchanged stock reader
``networkx.drawing.nx_pydot.read_dot`` on the same bytes, projected by the same
JoernParser code. Scanner expectations are written out by hand.
"""

import inspect
import re
import subprocess
from copy import deepcopy

import networkx as nx
import pydot
import pyparsing
import pytest

from codegraphene.core import CodeGraph, NodeGranularity
from codegraphene.parsers import dot_scanner
from codegraphene.parsers.dot_scanner import DotParseError, RawDotGraph, scan_dot_file
from codegraphene.parsers.joern import JoernParser
from codegraphene.pipeline import GraphPipeline
from codegraphene.serializers.graph_json import GraphJSONSerializer
from codegraphene.trimmers.khop import KHopTrimmer

GRANULARITIES = (NodeGranularity.LINE, NodeGranularity.METHOD, NodeGranularity.FILE, NodeGranularity.RAW)
# The isolated synthetic node stock pydot 1.4.2 adds for ' ;\n'-terminated
# statements: backslash + "n" (two characters). Never assumed, always proven.
PYDOT_ARTIFACT_ID = "\\n"
PINNED_REFERENCE_STACK = (nx.__version__, pydot.__version__, pyparsing.__version__) == ("3.6.1", "1.4.2", "3.3.2")

# Small Joern-shaped export of:
#   1  int calc(int x) {
#   2    int y = x + 1;
#   3    return y; }
JOERN_LIKE = rb'''digraph "calc" {
"1" [label="TYPE_DECL" NAME="<global>" FULL_NAME="calc.c:<global>"] ;
"10" [label="METHOD" NAME="calc" FULL_NAME="calc" CODE="int calc(int x)" LINE_NUMBER="1"] ;
"11" [label="METHOD_PARAMETER_IN" NAME="x" CODE="int x" LINE_NUMBER="1"] ;
"12" [label="BLOCK" CODE="<empty>" LINE_NUMBER="1"] ;
"20" [label="CALL" NAME="<operator>.assignment" CODE="y = x + 1" LINE_NUMBER="2"] ;
"21" [label="IDENTIFIER" NAME="y" CODE="y" LINE_NUMBER="2"] ;
"22" [label="CALL" NAME="<operator>.addition" CODE="x + 1" LINE_NUMBER="2"] ;
"23" [label="IDENTIFIER" NAME="x" CODE="x" LINE_NUMBER="2"] ;
"24" [label="LITERAL" CODE="1" LINE_NUMBER="2"] ;
"30" [label="RETURN" CODE="return y;" LINE_NUMBER="3"] ;
"31" [label="IDENTIFIER" NAME="y" CODE="y" LINE_NUMBER="3"] ;
"40" [label="METHOD_RETURN" CODE="int" LINE_NUMBER="1"] ;
"1" -> "10" [label="AST"] ;
"10" -> "11" [label="AST"] ;
"10" -> "12" [label="AST"] ;
"12" -> "20" [label="AST"] ;
"20" -> "21" [label="AST"] ;
"20" -> "21" [label="ARGUMENT"] ;
"20" -> "22" [label="AST"] ;
"20" -> "22" [label="ARGUMENT"] ;
"22" -> "23" [label="AST"] ;
"22" -> "24" [label="AST"] ;
"12" -> "30" [label="AST"] ;
"30" -> "31" [label="AST"] ;
"10" -> "40" [label="AST"] ;
"10" -> "23" [label="CFG"] ;
"23" -> "24" [label="CFG"] ;
"24" -> "22" [label="CFG"] ;
"22" -> "21" [label="CFG"] ;
"21" -> "20" [label="CFG"] ;
"20" -> "31" [label="CFG"] ;
"20" -> "31" [label="REACHING_DEF" property="y"] ;
"11" -> "23" [label="REACHING_DEF" property="x"] ;
"31" -> "30" [label="CFG"] ;
"30" -> "40" [label="CFG"] ;
}
'''
# Same graph without statement terminators: stock pydot adds no artefact here.
JOERN_LIKE_NO_SEMICOLON = JOERN_LIKE.replace(b" ;\n", b"\n")
assert JOERN_LIKE_NO_SEMICOLON.count(b";") == 1   # only the one inside CODE="return y;"

# Hand-written scanner oracle: quotes kept on values, parallel edges, a
# self-loop, an implicit (undeclared) node, escapes and a 'property' attribute.
BASIC = rb'''digraph "g" {
"1" [label="METHOD" NAME="main" LINE_NUMBER="3"] ;
"2" [label="CALL" CODE="a \"q\" b\\" LINE_NUMBER="x"] ;
"1" -> "2" [label="AST"] ;
"1" -> "2" [label="AST"] ;
"2" -> "1" [label="CFG"] ;
"2" -> "2" [label="REACHING_DEF" property="v"] ;
"1" -> "3" [label="CDG"] ;
}
'''


class InlineJoernParser(JoernParser):
    """JoernParser whose export step writes JOERN_LIKE instead of running Joern."""

    def _generate_dot_file(self, file_path, temp_dir):
        path = f"{temp_dir}/export.dot"
        with open(path, "wb") as handle:
            handle.write(JOERN_LIKE)
        return path

    def _run_command(self, cmd, timeout_seconds, step_name):  # pragma: no cover - guard
        raise AssertionError(f"Joern must not run in these tests: {cmd!r}")


def write(tmp_path, data, name="case.dot"):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def fail(*args, **kwargs):
    raise AssertionError("unexpected call (wrong backend or fallback)")


def load(path, granularity, backend):
    return JoernParser(granularity=granularity, dot_backend=backend)._load_graph_from_dot(path)


def facts(graph):
    return list(graph.nx_graph.nodes(data=True)), list(graph.nx_graph.edges(keys=True, data=True))


def proven_artifacts(data, reference, scanned):
    """Node IDs only stock pydot produced, each proven absent from the input bytes."""
    extra = [n for n in reference.nodes if n not in set(scanned.nodes())]
    for node_id in extra:
        assert node_id == PYDOT_ARTIFACT_ID, repr(node_id)
        assert b'"' + node_id.encode() + b'"' not in data
        assert reference.nodes[node_id] == {} and reference.degree(node_id) == 0
    return extra


# --------------------------------------------------------------------------
# API and dispatch
# --------------------------------------------------------------------------
def test_signature_keeps_positional_parameters_and_appends_backend():
    params = list(inspect.signature(JoernParser.__init__).parameters.values())[1:]
    assert [(p.name, p.default) for p in params] == [
        ("joern_path", "joern"), ("granularity", NodeGranularity.LINE), ("export_format", "dot"),
        ("parse_timeout_seconds", 120), ("export_timeout_seconds", 120), ("keep_cpg_at", None),
        ("dot_backend", "pydot")]
    assert JoernParser().describe()["dot_backend"] == "pydot"
    assert JoernParser(dot_backend="scanner").describe()["dot_backend"] == "scanner"


@pytest.mark.parametrize("backend", ["", "SCANNER", " scanner", "auto", None, ["scanner"]])
def test_unknown_backend_rejected_before_any_read(backend, monkeypatch):
    monkeypatch.setattr(nx.drawing.nx_pydot, "read_dot", fail)
    monkeypatch.setattr(dot_scanner, "scan_dot_file", fail)
    with pytest.raises(ValueError, match="dot_backend"):
        JoernParser(dot_backend=backend)


@pytest.mark.parametrize("explicit", [False, True])
def test_default_and_explicit_pydot_dispatch_only_to_read_dot(tmp_path, explicit, monkeypatch):
    path = write(tmp_path, JOERN_LIKE)
    calls = []
    real = nx.drawing.nx_pydot.read_dot
    monkeypatch.setattr(nx.drawing.nx_pydot, "read_dot", lambda p: calls.append(p) or real(p))
    monkeypatch.setattr(dot_scanner, "scan_dot_file", fail)
    monkeypatch.setattr(dot_scanner, "scan_dot_text", fail)
    parser = JoernParser(dot_backend="pydot") if explicit else JoernParser()
    assert parser.dot_backend == "pydot"
    graph = parser._load_graph_from_dot(path)
    assert calls == [path]
    assert graph.nx_graph.number_of_nodes() > 0


def test_scanner_dispatch_never_touches_pydot(tmp_path, monkeypatch):
    path = write(tmp_path, JOERN_LIKE)
    calls = []
    monkeypatch.setattr(nx.drawing.nx_pydot, "read_dot", fail)
    monkeypatch.setattr(pydot, "graph_from_dot_data", fail)
    monkeypatch.setattr(dot_scanner, "scan_dot_file", lambda p: calls.append(p) or scan_dot_file(p))
    graph = JoernParser(dot_backend="scanner")._load_graph_from_dot(path)
    assert calls == [path]
    assert graph.nx_graph.number_of_nodes() > 0


@pytest.mark.parametrize("backend", ["pydot", "scanner"])
def test_non_dot_exports_skip_both_readers(backend, monkeypatch):
    monkeypatch.setattr(nx.drawing.nx_pydot, "read_dot", fail)
    monkeypatch.setattr(dot_scanner, "scan_dot_file", fail)
    monkeypatch.setattr(subprocess, "run", fail)
    json_parser = JoernParser(export_format="json", dot_backend=backend)
    monkeypatch.setattr(json_parser, "_generate_dot_file", lambda *a: '{"nodes": [1]}')
    assert json_parser.build_graph(source_code="int x;", language="c") == {"nodes": [1]}
    monkeypatch.setattr(json_parser, "_generate_dot_file", lambda *a: "not json")
    with pytest.raises(ValueError, match="JSON Decode Error"):
        json_parser.build_graph(source_code="int x;", language="c")


# --------------------------------------------------------------------------
# scanner semantics (hand-written expectations)
# --------------------------------------------------------------------------
def test_scanner_raw_facts_parallel_edges_and_edge_count(tmp_path):
    graph = scan_dot_file(write(tmp_path, BASIC))
    assert isinstance(graph, RawDotGraph)
    assert graph.nodes(data=True) == [
        ("1", {"label": '"METHOD"', "NAME": '"main"', "LINE_NUMBER": '"3"'}),
        ("2", {"label": '"CALL"', "CODE": r'"a \"q\" b\\"', "LINE_NUMBER": '"x"'}),
        ("3", {}),                                   # implicit node: absent attrs, not empty values
    ]
    # Adjacency order: source in node order, then target by first appearance, then file order.
    assert graph.edges(data=True) == [
        ("1", "2", {"label": '"AST"'}),
        ("1", "2", {"label": '"AST"'}),              # parallel edge kept
        ("1", "3", {"label": '"CDG"'}),
        ("2", "1", {"label": '"CFG"'}),              # direction kept
        ("2", "2", {"label": '"REACHING_DEF"', "property": '"v"'}),
    ]
    assert graph.edges() == [("1", "2"), ("1", "2"), ("1", "3"), ("2", "1"), ("2", "2")]
    assert (graph.number_of_nodes(), graph.number_of_edges()) == (3, 5)
    empty = scan_dot_file(write(tmp_path, b"digraph {\n}\n", "empty.dot"))
    assert (empty.nodes(), empty.edges(), empty.number_of_nodes(), empty.number_of_edges()) == ([], [], 0, 0)


def test_scanner_ids_escapes_and_merging(tmp_path):
    data = '''digraph {
"01" [label="A"] ;
"1" [label="B"] ;
"a\\"b" [label="C" CODE=""] ;
"ü\\\\" [label="D" CODE="x\\ny
z"] ;
"\\n" [label="E"] ;
"01" -> "a\\"b" ;
"m" [label="L1" K="1"] ;
"m" [label="L2" M=""] ;
}
'''.encode("utf-8")
    graph = scan_dot_file(write(tmp_path, data))
    assert graph.nodes(data=True) == [
        ("01", {"label": '"A"'}),                    # "01" and "1" stay distinct
        ("1", {"label": '"B"'}),
        ('a\\"b', {"label": '"C"', "CODE": '""'}),   # exactly one outer quote pair removed
        ("ü\\\\", {"label": '"D"', "CODE": '"x\\ny\nz"'}),  # escaped and real LF verbatim
        ("\\n", {"label": '"E"'}),                   # a declared backslash-n node is real
        ("m", {"label": '"L2"', "K": '"1"', "M": '""'}),  # repeated statements: last wins per key
    ]
    assert graph.edges(data=True) == [("01", 'a\\"b', {})]


@pytest.mark.parametrize("data, error", [
    (b'digraph {\r\n"a" [label="A"] ;\r\n}\r\n', DotParseError),          # CRLF
    (b'digraph {\n"a" [label="A" CODE="x\ry"] ;\n}\n', DotParseError),    # literal CR in value
    (b'digraph {\n"a" [label="A"] ;\n', DotParseError),                   # missing close
    (b'digraph {\n"a" [label="A] ;\n}\n', DotParseError),                 # unterminated string
    (b'digraph {\n"a" [label="A" label="B"] ;\n}\n', DotParseError),      # duplicate key
    (b'digraph {\n"a" [label="A"] [CODE="c"] ;\n}\n', DotParseError),     # two attribute lists
    (b'digraph {\na [label="A"] ;\n}\n', DotParseError),                  # unquoted ID
    (b'digraph {\n"a" -> "b" -> "c" ;\n}\n', DotParseError),              # edge chain
    (b'digraph {\nsubgraph "s" { "a" [label="A"] ; } ;\n}\n', DotParseError),
    (b'digraph {\n// hidden\n"a" [label="A"] ;\n}\n', DotParseError),     # comment
    (b'digraph {\n"a" [label="A"] ;\n}\n"b" [label="B"] ;\n', DotParseError),  # trailing data
    (b'', DotParseError),
    (b'digraph {\n"a" [label="\xff"] ;\n}\n', UnicodeDecodeError),
])
def test_scanner_rejects_unsupported_input_without_fallback_or_partial_graph(tmp_path, monkeypatch, data, error):
    path = write(tmp_path, data)
    with pytest.raises(error):
        scan_dot_file(path)
    monkeypatch.setattr(nx.drawing.nx_pydot, "read_dot", fail)
    monkeypatch.setattr(pydot, "graph_from_dot_data", fail)
    with pytest.raises(error):
        load(path, NodeGranularity.RAW, "scanner")


def test_scanner_missing_file_raises_oserror(tmp_path, monkeypatch):
    monkeypatch.setattr(nx.drawing.nx_pydot, "read_dot", fail)
    with pytest.raises(FileNotFoundError):
        load(str(tmp_path / "missing.dot"), NodeGranularity.LINE, "scanner")


def test_known_difference_id_with_trailing_escaped_quote(tmp_path):
    path = write(tmp_path, b'digraph {\n"x\\"" [label="A"] ;\n"x\\"" -> "y" [label="E"] ;\n}\n')
    assert scan_dot_file(path).nodes() == ['x\\"', "y"]           # exactly one quote pair removed
    assert 'x\\' in nx.drawing.nx_pydot.read_dot(path).nodes        # networkx strip('"') removes more


# --------------------------------------------------------------------------
# parity with stock pydot through the shared JoernParser projection
# --------------------------------------------------------------------------
@pytest.mark.parametrize("granularity", GRANULARITIES, ids=lambda g: g.granularity_name)
def test_codegraph_parity_without_pydot_artifact_is_exact(tmp_path, granularity):
    path = write(tmp_path, JOERN_LIKE_NO_SEMICOLON)
    reference, scanned = load(path, granularity, "pydot"), load(path, granularity, "scanner")
    assert scanned.nx_graph.number_of_nodes() > 0 and scanned.nx_graph.number_of_edges() > 0
    assert facts(scanned) == facts(reference)
    assert GraphJSONSerializer().serialize(scanned) == GraphJSONSerializer().serialize(reference)


@pytest.mark.parametrize("granularity", GRANULARITIES, ids=lambda g: g.granularity_name)
def test_codegraph_parity_on_joern_shaped_input(tmp_path, granularity):
    path = write(tmp_path, JOERN_LIKE)
    reference, scanned = load(path, granularity, "pydot"), load(path, granularity, "scanner")
    assert scanned.nx_graph.number_of_nodes() > 0 and scanned.nx_graph.number_of_edges() > 0
    if granularity is not NodeGranularity.RAW:
        assert facts(scanned) == facts(reference)
        assert GraphJSONSerializer().serialize(scanned) == GraphJSONSerializer().serialize(reference)
        return
    artifacts = proven_artifacts(JOERN_LIKE, nx.drawing.nx_pydot.read_dot(path), scan_dot_file(path))
    assert artifacts == [PYDOT_ARTIFACT_ID] if PINNED_REFERENCE_STACK else artifacts in ([], [PYDOT_ARTIFACT_ID])
    if artifacts:   # the explicit, unnormalized difference first
        assert set(reference.nx_graph) - set(scanned.nx_graph) == {PYDOT_ARTIFACT_ID}
        assert reference.nx_graph.nodes[PYDOT_ARTIFACT_ID]["properties"] == {"label": "UNKNOWN", "LINE_NUMBER": -1}
    trimmed = deepcopy(reference)
    trimmed.nx_graph.remove_nodes_from(artifacts)
    assert facts(scanned) == facts(trimmed)
    assert GraphJSONSerializer().serialize(scanned) == GraphJSONSerializer().serialize(trimmed)


def test_projection_of_scanner_graph(tmp_path):
    raw = load(write(tmp_path, JOERN_LIKE), NodeGranularity.RAW, "scanner")
    assert raw.nx_graph.nodes["22"]["code"] == "x + 1"
    assert raw.nx_graph.nodes["22"]["line_number"] == 2
    assert raw.nx_graph.get_edge_data("20", "31") == {0: {"label": "CFG"}, 1: {"label": "REACHING_DEF"}}
    assert raw.nx_graph.get_edge_data("20", "22") == {0: {"label": "AST"}, 1: {"label": "ARGUMENT"}}
    assert raw.nx_graph.number_of_edges() == 23


def test_targets_and_khop_trims_match_stock_pydot(tmp_path):
    path = write(tmp_path, JOERN_LIKE)
    for granularity, target, center_free in [
        (NodeGranularity.LINE, 2, False),
        (NodeGranularity.LINE, re.compile(r"x \+ 1"), False),
        (NodeGranularity.METHOD, "calc", False),
        (NodeGranularity.RAW, "CALL", False),
        (NodeGranularity.LINE, 9999, True),
    ]:
        reference, scanned = load(path, granularity, "pydot"), load(path, granularity, "scanner")
        expected = [n.id for n in granularity.find_target_nodes(reference, target)]
        assert [n.id for n in granularity.find_target_nodes(scanned, target)] == expected
        assert (expected == []) is center_free
        for center in expected:
            for hops in (1, 2):
                left = KHopTrimmer(hops=hops).trim(scanned, center)
                right = KHopTrimmer(hops=hops).trim(reference, center)
                assert facts(left) == facts(right)
                assert GraphJSONSerializer().serialize(left) == GraphJSONSerializer().serialize(right)
                assert PYDOT_ARTIFACT_ID not in left.nx_graph


@pytest.mark.parametrize("granularity", [NodeGranularity.LINE, NodeGranularity.RAW], ids=lambda g: g.granularity_name)
def test_pipeline_multi_target_matches_stock_pydot(granularity, monkeypatch):
    monkeypatch.setattr(subprocess, "run", fail)
    target = 2 if granularity is NodeGranularity.LINE else "CALL"
    outputs = {}
    for backend in ("pydot", "scanner"):
        pipeline = GraphPipeline(
            parser=InlineJoernParser(granularity=granularity, dot_backend=backend),
            trimmer=KHopTrimmer(hops=1), serializer=GraphJSONSerializer())
        result = pipeline.run(source_code="int calc(int x) {}", language="c", target=target)
        assert isinstance(result.metadata["target_node_ids"], list)
        outputs[backend] = (result.metadata["target_node_ids"], result.output, result.kind)
        with pytest.raises(ValueError, match="No nodes found matching target 9999"):
            pipeline.run(source_code="int calc(int x) {}", language="c", target=9999)
    assert outputs["scanner"] == outputs["pydot"]
    assert len(outputs["scanner"][0]) > 1 and outputs["scanner"][2] == "serialized_code"


def test_build_graph_returns_codegraph_for_scanner(monkeypatch):
    monkeypatch.setattr(subprocess, "run", fail)
    monkeypatch.setattr(nx.drawing.nx_pydot, "read_dot", fail)
    graph = InlineJoernParser(granularity=NodeGranularity.LINE, dot_backend="scanner").build_graph(
        source_code="int calc(int x) {}", language="c")
    assert isinstance(graph, CodeGraph) and graph.nx_graph.number_of_nodes() > 0
