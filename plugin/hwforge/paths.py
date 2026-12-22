"""Path validation for HWF annotations (no GUI dependency, unit-testable).

A path walks pins in order. Two consecutive nodes are connected when they share a net
(a wire) **or** belong to the same component (you travel through the part). The buck
switching loop is exactly that mix:

    C1.1[VIN] → Q1.D[VIN] → Q1.S[SW] → L1.1[SW] → L1.2[VOUT] → C2.1[VOUT] → C2.2[GND] → C1.2[GND]

So a step that changes both net and component is a real break, and closure means the
last node touches the first across a net or through a part.
"""

from __future__ import annotations


def node_net_map(pads: list[dict]) -> dict[str, str]:
    return {f"{p.get('ref')}.{p.get('pin')}": p.get("net") or "" for p in pads}


def node_ref(node: str) -> str:
    return node.split(".", 1)[0]


def validate_path(nodes: list[str], net_of: dict[str, str]) -> dict:
    issues: list[str] = []
    nets: list[str] = []
    for node in nodes:
        if node not in net_of:
            issues.append(f"{node} 不在本页焊盘里")
        nets.append(net_of.get(node, "?"))

    for index in range(len(nets) - 1):
        a, b = nodes[index], nodes[index + 1]
        same_net = nets[index] == nets[index + 1] and nets[index] != "?"
        same_part = node_ref(a) == node_ref(b)
        if not (same_net or same_part):
            issues.append(
                f"第 {index + 1}→{index + 2} 节点断开（{a}[{nets[index]}] 与 {b}[{nets[index + 1]}] 既不同网也不同器件）"
            )

    closed = False
    if len(nodes) >= 3 and nets[0] != "?" and nets[-1] != "?":
        closed = nets[0] == nets[-1] or node_ref(nodes[0]) == node_ref(nodes[-1])
    if len(nodes) >= 2 and not closed:
        issues.append(f"首尾未闭合（{nodes[0]}[{nets[0]}] vs {nodes[-1]}[{nets[-1]}]）")

    return {"nets": nets, "closed": closed, "issues": issues}
