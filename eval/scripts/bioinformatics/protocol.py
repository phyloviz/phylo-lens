"""Full-MST inputs and measurement settings shared by the external viewers."""

import math
import re


TOOLS = {
    "phylolens": "PhyloLens",
    "phylotree": "phylotree.js",
    "taxonium": "Taxonium",
    "grapetree": "GrapeTree",
}
SIZES = [12500, 100000, 200000]
MIB = 2**20
SETTLE_S, SAMPLE_S, INTERVAL_S = 2.0, 3.0, 0.1


def parse_fullmst(text):
    """Independent iterative reader for this controlled, fully labelled series.

    Deliberately rejects quoted/unnamed/duplicate nodes and nonfinite weights.
    O(N) space and O(input bytes) time; no recursion on deep MSTs.
    """
    tokens = re.findall(r"[(),:;]|[^(),:;\s]+", text)
    labels, parents, lengths, children, stack = [], [], [], [], []
    current = None
    previous = None
    ended = False
    for token in tokens:
        if ended:
            raise ValueError("Extra content after Newick terminator")
        if token == "(":
            if previous not in (None, "(", ","):
                raise ValueError("Unexpected Newick child list")
            parent = stack[-1] if stack else None
            current = len(labels)
            labels.append(None)
            parents.append(parent)
            lengths.append(None)
            children.append(0)
            if parent is not None:
                children[parent] += 1
            stack.append(current)
        elif token == ",":
            if not stack or current is None:
                raise ValueError("Unexpected Newick separator")
            current = None
        elif token == ")":
            if not stack or current is None:
                raise ValueError("Unbalanced Newick")
            current = stack.pop()
        elif token == ":":
            if current is None or labels[current] is None:
                raise ValueError("Distance without labelled node")
        elif token == ";":
            if stack or current != 0:
                raise ValueError("Unbalanced or multiple Newick roots")
            ended = True
        elif previous == ":":
            number = float(token)
            if not math.isfinite(number) or number < 0:
                raise ValueError("Invalid branch distance")
            lengths[current] = number
        else:
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", token):
                raise ValueError("Unsupported label in controlled Full-MST fixture")
            if previous in (None, "(", ","):
                parent = stack[-1] if stack else None
                current = len(labels)
                labels.append(token)
                parents.append(parent)
                lengths.append(None)
                children.append(0)
                if parent is not None:
                    children[parent] += 1
            elif previous == ")" and labels[current] is None:
                labels[current] = token
            else:
                raise ValueError("Unexpected Newick label")
        previous = token
    if (
        not ended
        or any(label is None for label in labels)
        or len(set(labels)) != len(labels)
    ):
        raise ValueError("Expected one fully labelled tree with unique IDs")
    if any(length is None for length in lengths[1:]):
        raise ValueError("Missing branch distance")
    return {
        "labels": labels,
        "leaf_labels": [name for name, count in zip(labels, children) if count == 0],
        "native_ids": [
            f"_hypo_{i}" if count else name
            for i, (name, count) in enumerate(zip(labels, children))
        ],
        "edges": [
            (parent, i, lengths[i])
            for i, parent in enumerate(parents)
            if parent is not None
        ],
    }
