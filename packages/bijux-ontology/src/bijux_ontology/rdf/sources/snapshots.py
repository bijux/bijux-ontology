"""Independent graph and dataset snapshots with explicit scope and fidelity."""

from collections.abc import Iterable, Iterator
from threading import Lock
from typing import Literal as TypingLiteral
from typing import cast

from rdflib import BNode, ConjunctiveGraph, Dataset, Graph, Literal, URIRef
from rdflib.store import Store
from rdflib.term import Node

from bijux_ontology.diagnostics.errors import InputError, LimitExceeded
from bijux_ontology.execution.limits import Budget, bound_text
from bijux_ontology.rdf.identifiers import absolute_iri
from bijux_ontology.rdf.terms import bound_node, validate_node, validate_triple

GraphSelection = URIRef | BNode | str


def owned_graph_name(
    names: Iterable[URIRef | BNode],
    requested: GraphSelection,
    budget: Budget | None = None,
) -> URIRef | BNode:
    """Qualify a name against an owned inventory without equating foreign blanks."""
    if not isinstance(requested, str) or isinstance(requested, Literal):
        raise InputError("RDF graph selection requires an IRI or an owned blank term")
    if budget is not None:
        bound_text(requested, budget)
    selected = (
        requested
        if isinstance(requested, BNode)
        else URIRef(absolute_iri(str(requested)))
    )
    for name in names:
        if budget is not None:
            budget.consume("work")
            bound_node(name, budget)
        if (name is selected) if isinstance(selected, BNode) else (name == selected):
            return name
    raise InputError(
        "A blank graph selector requires its actual owned term"
        if isinstance(selected, BNode)
        else "Selected graph is absent from the supplied dataset"
    )


class _SnapshotStore(Store):
    """Expose owned triples and namespaces without mutable graph/store handles."""

    def __init__(self, source: Graph) -> None:
        super().__init__()
        self.__source = source

    def triples(
        self,
        triple_pattern: tuple[Node | None, Node | None, Node | None],
        context: Graph | None = None,
    ) -> Iterator[tuple[tuple[Node, Node, Node], Iterator[Graph]]]:
        """Read the selected graph; never return underlying mutable contexts."""
        for triple in self.__source.triples(triple_pattern):
            yield triple, iter(())

    def __len__(self, context: Graph | None = None) -> int:
        return len(self.__source)

    def namespaces(self) -> Iterator[tuple[str, URIRef]]:
        """Read stable prefix bindings from the selected snapshot."""
        yield from self.__source.namespaces()

    def namespace(self, prefix: str) -> URIRef | None:
        """Resolve one existing prefix without creating a new binding."""
        return self.__source.store.namespace(prefix)

    def prefix(self, namespace: URIRef) -> str | None:
        """Find an existing namespace label without mutating the source."""
        return self.__source.store.prefix(namespace)

    def add(
        self,
        triple: tuple[Node, Node, Node],
        context: Graph,
        quoted: bool = False,  # noqa: F841
    ) -> None:
        """Reject writes through both graph and store operations."""
        raise InputError("Owned RDF readers do not support mutation")

    def remove(
        self,
        triple: tuple[Node | None, Node | None, Node | None],
        context: Graph | None = None,
    ) -> None:
        """Reject removal through both graph and store operations."""
        raise InputError("Owned RDF readers do not support mutation")

    def bind(self, prefix: str, namespace: URIRef, override: bool = True) -> None:  # noqa: F841
        """Keep namespace writes outside the read boundary."""
        raise InputError("Owned RDF readers do not support mutation")


def _read_graph(source: Graph) -> Graph:
    """Build a read-only handle over an already owned graph, without copying it.

    Internal callers alone may supply snapshots here. The wrapper exposes no
    underlying graph handles, including through store triple contexts. Public
    exports must still use copy_graph rather than returning this internal reader.
    """
    return Graph(
        store=_SnapshotStore(source),
        identifier=source.identifier,
        bind_namespaces="none",
    )


def _is_owned_reader(source: Graph) -> bool:
    """Recognize only handles created at the internal owned snapshot boundary."""
    return isinstance(source.store, _SnapshotStore)


def bind_namespaces(target: Graph, *sources: Graph) -> None:
    """Retain readable bindings without confusing prefix labels with RDF identity."""
    bindings: dict[str, set[str]] = {}
    for source in sources:
        for prefix, namespace in source.namespaces():
            bindings.setdefault(prefix, set()).add(str(namespace))
    used: set[str] = set(bindings)
    for prefix, namespaces in sorted(bindings.items()):
        for index, namespace_iri in enumerate(sorted(namespaces)):
            label = prefix
            if index:
                suffix = index
                while f"{prefix}_{suffix}" in used:
                    suffix += 1
                label = f"{prefix}_{suffix}"
            used.add(label)
            target.bind(label, URIRef(namespace_iri), override=True, replace=True)


def copy_graph(
    source: Graph, *, max_triples: int = 1_000_000, standardize_apart: bool = True
) -> Graph:
    """Own a validated graph, separating document blank nodes by default.

    Deliberately shared caller graph roles may retain immutable blank-node IDs
    with ``standardize_apart=False``; separate parsed documents must stay apart.
    """
    if type(standardize_apart) is not bool:
        raise InputError("standardize_apart must be a boolean")
    if isinstance(source, Dataset | ConjunctiveGraph):
        raise InputError("Dataset sources require explicit graph selection or union")
    if len(source) > max_triples:
        raise LimitExceeded("RDF graph exceeds max_triples")
    graph = Graph(bind_namespaces="none")
    nodes: dict[BNode, BNode] = {}

    def own(node: Node) -> Node:
        """Keep this document's blank-node identity separate from other sources."""
        return (
            nodes.setdefault(node, BNode())
            if standardize_apart and isinstance(node, BNode)
            else node
        )

    for subject, predicate, value in source:
        validate_triple(subject, predicate, value)
        graph.add((own(subject), own(predicate), own(value)))
    bind_namespaces(graph, source)
    return graph


def copy_dataset(
    source: Dataset | ConjunctiveGraph,
    max_triples: int,
    *,
    standardize_apart: bool = True,
) -> Dataset:
    """Own graph scopes and terms while retaining cross-graph blank-node links."""
    if len(source) > max_triples:
        raise LimitExceeded("RDF dataset exceeds max_triples")
    dataset = Dataset()
    nodes: dict[BNode, BNode] = {}

    def own(node: Node) -> Node:
        """Share one blank-node mapping across all graphs in this dataset."""
        return (
            nodes.setdefault(node, BNode())
            if standardize_apart and isinstance(node, BNode)
            else node
        )

    default = (
        source.default_graph.identifier
        if isinstance(source, Dataset)
        else source.default_context.identifier
    )
    contexts = source.graphs() if isinstance(source, Dataset) else source.contexts()
    for context in contexts:
        if not isinstance(context.identifier, URIRef | BNode):
            raise InputError("RDF graph names must be IRIs or blank nodes")
        validate_node(context.identifier)
        if context.identifier != default:
            dataset.graph(cast(URIRef | BNode, own(context.identifier)))
    for count, (subject, predicate, value, graph) in enumerate(source.quads(), 1):
        if count > max_triples:
            raise LimitExceeded("RDF dataset exceeds max_triples")
        name = graph.identifier if isinstance(graph, Graph) else graph
        validate_triple(subject, predicate, value)
        if name is not None:
            validate_node(name)
        if name is None or name == default:
            target = dataset.default_graph
        elif isinstance(name, URIRef | BNode):
            target = dataset.graph(cast(URIRef | BNode, own(name)))
        else:
            raise InputError("RDF graph names must be IRIs or blank nodes")
        target.add((own(subject), own(predicate), own(value)))
    bind_namespaces(dataset, source)
    return dataset


class PreparedSource:
    """An owned RDF document with explicit dataset selection and fidelity status."""

    def __init__(
        self,
        dataset: Dataset,
        *,
        is_dataset: bool,
        document_iri: str | None,
        effective_url: str | None,
        literal_fidelity: str,
        max_triples: int = 1_000_000,
        graph_fidelity: TypingLiteral["complete", "nonempty-only"] = "complete",
        graph_name: str | None = None,
        union: bool = False,
    ) -> None:
        self._initialize(
            dataset,
            is_dataset=is_dataset,
            document_iri=document_iri,
            effective_url=effective_url,
            literal_fidelity=literal_fidelity,
            max_triples=max_triples,
            graph_fidelity=graph_fidelity,
            graph_name=graph_name,
            union=union,
            copy=True,
        )

    @classmethod
    def _from_owned(
        cls,
        dataset: Dataset,
        *,
        is_dataset: bool,
        document_iri: str | None,
        effective_url: str | None,
        literal_fidelity: str,
        max_triples: int = 1_000_000,
        graph_fidelity: TypingLiteral["complete", "nonempty-only"] = "complete",
        graph_name: str | None = None,
        union: bool = False,
    ) -> "PreparedSource":
        """Adopt a dataset created and standardized within native preparation."""
        result = cls.__new__(cls)
        result._initialize(
            dataset,
            is_dataset=is_dataset,
            document_iri=document_iri,
            effective_url=effective_url,
            literal_fidelity=literal_fidelity,
            max_triples=max_triples,
            graph_fidelity=graph_fidelity,
            graph_name=graph_name,
            union=union,
            copy=False,
        )
        return result

    def _initialize(
        self,
        dataset: Dataset,
        *,
        is_dataset: bool,
        document_iri: str | None,
        effective_url: str | None,
        literal_fidelity: str,
        max_triples: int = 1_000_000,
        graph_fidelity: TypingLiteral["complete", "nonempty-only"] = "complete",
        graph_name: str | None = None,
        union: bool = False,
        copy: bool,
    ) -> None:
        """Validate metadata and retain exactly one owned dataset snapshot."""
        if graph_fidelity not in ("complete", "nonempty-only"):
            raise InputError("Unknown RDF graph-scope fidelity")
        if type(union) is not bool:
            raise InputError("union must be a boolean")
        if graph_name is not None:
            if isinstance(graph_name, BNode):
                raise InputError(
                    "Blank graph names require selection on an owned snapshot"
                )
            if union:
                raise InputError("Choose a graph name or union, not both")
            if graph_name != "@default":
                absolute_iri(graph_name, location="graph_name")
        self.graph_name = (
            str(graph_name) if isinstance(graph_name, URIRef) else graph_name
        )
        self.union = union
        self.graph_fidelity = graph_fidelity
        self._dataset = copy_dataset(dataset, max_triples) if copy else dataset
        self._readers: dict[tuple[GraphSelection | int | None, bool], Graph] = {}
        self._read_lock = Lock()
        self._max_triples = max_triples
        self.is_dataset = is_dataset
        self.document_iri = document_iri
        self.effective_url = effective_url
        self.literal_fidelity = literal_fidelity

    def dataset(self) -> Dataset:
        """Export an independent dataset, retaining graph and blank-node relations."""
        return copy_dataset(self._dataset, self._max_triples, standardize_apart=False)

    def _owned_contexts(self, budget: Budget | None) -> Iterator[Graph]:
        """Qualify names before maintained dataset default-graph comparisons.

        Dataset.graphs compares identifiers before yielding them. The public
        superclass context iterator lets this boundary bound existing names first.
        """
        for graph in ConjunctiveGraph.contexts(self._dataset):
            if budget is not None:
                budget.consume("work")
                budget.consume("states")
                bound_node(graph.identifier, budget)
            yield graph

    def _graph_names(self, *, budget: Budget | None = None) -> Iterator[URIRef | BNode]:
        """Read owned named identifiers without exporting storage or a new cache."""
        default = self._dataset.default_graph.identifier
        for graph in self._owned_contexts(budget):
            if graph.identifier != default:
                yield cast(URIRef | BNode, graph.identifier)

    def _quad_count(self) -> int:
        """Count owned records across graph contexts without exporting a copy."""
        return sum(len(graph) for graph in self._dataset.graphs())

    def graph(
        self, graph_name: GraphSelection | None = None, *, union: bool = False
    ) -> Graph:
        """Export one selected graph; a dataset never silently becomes a union.

        The exported graph is independent of every owned read handle. Blank graph
        selectors must be the actual identifier terms exported by this snapshot.
        """
        return copy_graph(
            self._read(graph_name, union=union),
            max_triples=self._max_triples,
            standardize_apart=False,
        )

    def _contexts(
        self,
        graph_name: GraphSelection | None = None,
        *,
        union: bool = False,
        budget: Budget,
    ) -> Iterator[
        tuple[TypingLiteral["graph", "default", "named"], URIRef | BNode | None, Graph]
    ]:
        """Read exact contexts within the authorized selection, retaining ownership."""
        selected = self._read(graph_name, union=union, budget=budget)
        if self.graph_name is not None or self.union:
            graph_name, union = self.graph_name, self.union
        if not union or not self.is_dataset:
            budget.consume("work")
            budget.consume("states")
            if not self.is_dataset:
                yield "graph", None, selected
            elif graph_name == "@default":
                yield "default", None, selected
            else:
                assert graph_name is not None
                name = (
                    graph_name if isinstance(graph_name, BNode) else URIRef(graph_name)
                )
                yield "named", name, selected
            return
        default = self._dataset.default_graph.identifier
        for context in self._owned_contexts(budget):
            if context.identifier == default:
                yield "default", None, _read_graph(context)
            else:
                yield (
                    "named",
                    cast(URIRef | BNode, context.identifier),
                    _read_graph(context),
                )

    def _read(
        self,
        graph_name: GraphSelection | None = None,
        *,
        union: bool = False,
        budget: Budget | None = None,
    ) -> Graph:
        """Read an already owned selection through its immutable boundary.

        Select ``'@default'`` for the default graph, a named graph IRI/blank node,
        or explicitly request ``union=True``. A graph source needs no selection.
        A declared resource selection is retained and conflicting overrides fail.
        """
        if type(union) is not bool:
            raise InputError("union must be a boolean")
        if graph_name is not None and (
            not isinstance(graph_name, str) or isinstance(graph_name, Literal)
        ):
            raise InputError(
                "RDF graph selection requires an IRI or an owned blank term"
            )
        if graph_name is not None and budget is not None:
            bound_text(graph_name, budget)
        if isinstance(graph_name, URIRef):
            graph_name = str(graph_name)
        if self.graph_name is not None or self.union:
            if self.graph_name is not None and budget is not None:
                bound_text(self.graph_name, budget)
            if (graph_name is not None or union) and (
                (
                    graph_name is not self.graph_name
                    if isinstance(graph_name, BNode)
                    or isinstance(self.graph_name, BNode)
                    else graph_name != self.graph_name
                )
                or union != self.union
            ):
                raise InputError(
                    "Graph selection conflicts with the resource declaration"
                )
            graph_name, union = self.graph_name, self.union
        if graph_name is not None and union:
            raise InputError("Choose a graph name or union, not both")
        if self.is_dataset and graph_name is None and not union:
            raise InputError("Dataset requires a graph name or explicit union=True")
        # Blank labels do not establish ownership: only an already qualified
        # exact object may reuse its reader without re-enumerating the inventory.
        key = (id(graph_name) if isinstance(graph_name, BNode) else graph_name), union
        with self._read_lock:
            if key not in self._readers:
                if union:
                    graph = Graph(bind_namespaces="none")
                    for subject, predicate, value, _ in self._dataset.quads():
                        if budget is not None:
                            budget.consume("work")
                        graph.add((subject, predicate, value))
                elif graph_name is None or graph_name == "@default":
                    graph = self._dataset.default_graph
                else:
                    name = (
                        graph_name
                        if isinstance(graph_name, BNode)
                        else URIRef(absolute_iri(str(graph_name)))
                    )
                    name = owned_graph_name(
                        self._graph_names(budget=budget), name, budget
                    )
                    graph = self._dataset.graph(name)
                bind_namespaces(graph, self._dataset)
                self._readers[key] = _read_graph(graph)
            return self._readers[key]
