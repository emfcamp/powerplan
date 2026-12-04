from __future__ import annotations

import logging
from typing import Iterable, List, Optional, Union  # noqa

import networkx as nx

from . import ureg
from .cables import CableConfiguration, get_cable_ratings
from .data import (
    AMF,
    Distro,
    Generator,
    LogicalSink,
    LogicalSource,
    PowerNode,
    PowerSource,
    VirtualNode,
)
from .spec import EquipmentSpec
from .validator import ValidationError, validate_basic, validate_spec


class Plan:
    def __init__(
        self,
        name: str | None = None,
        parent: Plan | None = None,
        spec: EquipmentSpec | None = None,
        methodology: str = "Eland",
        graph: nx.DiGraph | None = None,
    ):
        self.name = name
        self.parent = parent

        self.log = logging.getLogger(__name__)

        if graph:
            self.graph = graph
        else:
            self.graph = nx.DiGraph()
        self.spec = spec
        self.methodology = methodology

        self.valid = True

    def num_generators(self) -> int:
        return sum(1 for n in self.graph.nodes() if type(n) == Generator)

    def num_distros(self) -> int:
        return sum(1 for n in self.graph.nodes() if type(n) == Distro)

    def add_node(self, node: PowerNode) -> None:
        node.plan = self
        self.graph.add_node(node)

    def add_connection(
        self,
        from_node: PowerNode,
        to_node: PowerNode,
        current: int | None = None,
        phases: int = 1,
        length: float | None = None,
        logical: bool = False,
        extra_length: float = 0.0
    ) -> None:
        if not self.graph.has_node(from_node):
            self.add_node(from_node)
        if not self.graph.has_node(to_node):
            self.add_node(to_node)

        self.graph.add_edge(
            from_node,
            to_node,
            current=current,
            phases=phases,
            length=length,
            logical=logical,
            extra_length=extra_length
        )

    def validate(self) -> Iterable[ValidationError]:
        errors = validate_basic(self)
        if self.spec:
            errors += validate_spec(self)

        if len(errors)>0:
            self.valid = False

        return errors

    def nodes(self, include_virtual: bool = False) -> Iterable[PowerNode]:
        """Enumerate nodes in the plan.
        Excludes virtual nodes (loads) unless `include_virtual` is True.
        """
        for node, _node_data in self.graph.nodes(True):
            if not include_virtual and isinstance(node, VirtualNode):
                continue
            yield node

    def edges(
        self, include_virtual: bool = False
    ) -> Iterable[tuple[PowerNode, PowerNode, dict]]:
        """Iterate over edges (cables) in the plan.

        Excludes virtual nodes (loads) unless `include_virtual` is True.

        Returns an iterator of `(from_node, to_node, data)` tuples.

        """
        for u, v, edge_data in self.graph.edges(data=True):
            if not include_virtual and (
                isinstance(u, VirtualNode) or isinstance(v, VirtualNode)
            ):
                continue
            yield (u, v, edge_data)

    def generate(self) -> None:
        self.assign_ports()
        self.assign_cables()
        self.calculate_voltage_drop()

    def assign_output(self, node: PowerNode, current: int, phases: int) -> int:
        spec = node.get_spec()
        outputs = spec.get("outputs", [])

        for out_id in range(0, len(outputs)):
            if out_id in node.outputs_allocated:
                continue
            output = spec["outputs"][out_id]
            if current == output["current"] and phases == output["phases"]:
                node.outputs_allocated.add(out_id)
                return out_id
        else:
            raise ValueError(
                f"Can't assign output from node {node}, current {current}, phases {phases}."
            )

    def assign_input(self, node: PowerNode, current: int, phases: int) -> int:
        spec = node.get_spec()
        inputs = spec.get("inputs", [])

        for in_id in range(0, len(inputs)):
            if in_id in node.inputs_allocated:
                continue
            input = spec["inputs"][in_id]
            if current == input["current"] and phases == input["phases"]:
                node.inputs_allocated.add(in_id)
                return in_id
        else:
            raise ValueError(
                f"Can't assign input to node {node}, current {current}, phases {phases}"
            )

    def assign_ports(self) -> None:
        """Assign edges a port on each power node.

        If a node at either end of a cable doesn't have a spec
        (perhaps because it has no type assigned), it will be skipped.
        """
        if not self.spec:
            raise Exception("Cannot assign ports with no spec data")

        for a in self.nodes():
            a_spec = a.get_spec()

            if a_spec is None:
                continue

            # Sort outputs alphabetically by name so assignments are stable
            for b, data in sorted(a.outputs(), key=lambda d: d[0].name or ""):
                if "in_port" in data:
                    continue

                b_spec = b.get_spec()
                if b_spec is None:
                    continue

                try:
                    out_id = self.assign_output(a, data["current"], data["phases"])
                    in_id = self.assign_input(b, data["current"], data["phases"])

                    out_type = a_spec["outputs"][out_id]["type"]
                    in_type = b_spec["inputs"][in_id]["type"]

                    if out_type != in_type:
                        raise ValueError(
                            f"Connector types don't match: {out_type} on {a} != {in_type} on {b}"
                        )

                    self.graph[a][b]["out_port"] = out_id
                    self.graph[a][b]["in_port"] = in_id
                    self.graph[a][b]["connector"] = a_spec["outputs"][out_id]["type"]
                    self.graph[a][b]["rcd"] = a_spec["outputs"][out_id].get("rcd")

                    if a_spec["outputs"][out_id].get("cable", False):
                        # This is an adaptor cable, so the downstream cable is part of it.
                        # TODO: somehow check the length etc.
                        self.graph[a][b]["logical"] = True
                except ValueError as e:
                    self.log.error(e)
                    self.valid = False
                    continue

    def assign_cables(self) -> None:
        """Assign cable cross-sectional areas to all cables.

        Cables with no assigned connectors will be skipped.
        """
        if self.spec is None:
            return

        self.log.info("Assigning cables")
        for a, b, data in self.edges():
            if "connector" not in data:
                continue

            try:
                lengths, csa = self.spec.select_cable(
                    data["connector"], data["current"], data["phases"], data["length"], data["extra_length"]
                )
                self.graph[a][b]["csa"] = csa
                self.graph[a][b]["cable_lengths"] = lengths

                if data["connector"] == "Powerlock":
                    config = CableConfiguration.TWO_SINGLE
                elif data["connector"] == "IEC 60309":
                    config = CableConfiguration.MULTI_CORE
                else:
                    raise ValueError("Unknown cable configuration: %s", data["connector"])

                ratings = get_cable_ratings(csa, self.methodology, config)
                if ratings is None:
                    raise ValueError(
                        f"No ratings found for CSA: {csa}mm², "
                        f"methodology {self.methodology}, configuration {config}"
                    )
                drop = ratings["voltage_drop"]
                if type(drop) == tuple:
                    # Use the scalar impedance value (Zr)
                    # TODO: use the complex impedance and calculate with expected PF
                    drop = drop[2]

                if drop is None:
                    continue

                drop *= ureg("mohm/m")

                self.graph[a][b]["impedance"] = drop
            except ValueError as e:
                self.log.error("%s %u/%u: %s", data["connector"], data["current"], data["phases"], e)
                self.valid = False
                continue

    def calculate_voltage_drop(self) -> None:
        "Calculate voltage drop per cable length."
        for a, b, data in self.edges():
            if not data.get("cable_lengths") or not data.get("impedance"):
                continue

            length = sum(data["cable_lengths"]) * ureg.m
            # Per-phase current is the load in watts divided by the source L-L voltage
            current = b.load() / b.voltage

            self.graph[a][b]["voltage_drop"] = (
                current * data["impedance"] * length
            ).to(ureg.V)

    def grids(self, split_amf: bool = True):
        graph = self.graph
        if split_amf:
            graph = graph.copy()
            # Iterate over the original graph and modify the copy
            for node in self.graph.nodes():
                if type(node) == AMF:
                    # Insert LogicalSource and LogicalSink nodes to split grids at the AMF.
                    self.split_graph(graph, node)

        grids = []
        for c in nx.weakly_connected_components(graph):
            sources = [node for node in c if isinstance(node, PowerSource)]
            if len(sources) == 0:
                continue
            name_source = sources[0]

            name = None
            if type(name_source) == LogicalSource:
                amfs = [node for node in c if isinstance(node, AMF)]
                name = amfs[0].name
            else:
                name = name_source.name
            grids.append(
                Plan(parent=self, name=name, graph=graph.subgraph(c), spec=self.spec)
            )

        return sorted(grids, key=lambda plan: plan.name)

    def __repr__(self):
        return (
            f"<Plan '{self.name}': {self.num_generators()} generators, "
            f"{self.num_distros()} distros, {len(self.graph.edges())} connections>"
        )

    def split_graph(self, graph: nx.DiGraph, node: Distro) -> None:
        for upstream, data in node.inputs():
            # node.inputs() yields the original plan's edge data: copy it so splitting
            # the grids doesn't change cable lengths in the plan itself.
            data = dict(data)
            source = upstream.source()
            logical_source = LogicalSource(
                f"Grid {source.name}",
                node.voltage,
                node.v_drop(upstream),
                node.z_s(upstream),
                data["current"],
                data["phases"],
                source.geom
            )
            logical_sink = LogicalSink(
                f"{node.name} {source.name}",
                node.load(),
                data["current"],
                data["phases"],
                node.z_s(upstream),
            )

            logical_source.plan = self
            logical_sink.plan = self

            graph.remove_edge(upstream, node)
            graph.add_edge(upstream, logical_sink, **data)

            data["length"] = 0
            data["cable_lengths"] = [0]
            data["voltage_drop"] = 0
            data["logical"] = True
            graph.add_edge(logical_source, node, **data)
