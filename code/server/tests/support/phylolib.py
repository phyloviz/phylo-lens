"""Stubs for fixtures with already canonical, complete allele tokens."""

from phylo_lens_server.data.typing_profiles import PreparedTypingProfiles


def fixture_representatives(profiles: PreparedTypingProfiles) -> dict[str, str]:
    groups: dict[tuple[str | None, ...], str] = {}
    for row in sorted(profiles.rows, key=lambda row: row.node_id):
        groups.setdefault(row.alleles, row.node_id)
    return {row.node_id: groups[row.alleles] for row in profiles.rows}


def write_fixture_membership(_mode, profiles, output, *_args) -> None:
    output.write_text(
        "".join(
            f"{isolate}\t{node}\n"
            for isolate, node in fixture_representatives(profiles).items()
        ),
        encoding="utf-8",
    )
