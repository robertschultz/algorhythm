"""Read explicitly sourced producer and remixer credits for exact editions."""

import re

from hyphy_curator.transition_evidence import RecordingRef

ContributorRef = tuple[str, str, str]
ContributorEvidence = dict[RecordingRef, frozenset[ContributorRef]]

_ROLE_FIELDS = {"producer": "producers", "remixer": "remixers"}
_BEATPORT_DETAIL = re.compile(
    r"https://(?:www\.)?beatport\.com/(track|artist)/[a-z0-9-]{1,160}/([1-9][0-9]{0,17})/?"
)


def _beatport_ref(url, kind):
    match = _BEATPORT_DETAIL.fullmatch(url) if isinstance(url, str) else None
    return match[2] if match and match[1] == kind else None


def read_contributor_evidence(payload) -> ContributorEvidence:
    """Bind caller-observed role fields to exact provider record and profile URLs."""
    if (not isinstance(payload, dict) or type(payload.get("schema_version")) is not int
            or payload["schema_version"] != 1 or not isinstance(payload.get("credits"), list)):
        raise ValueError("Contributor evidence needs schema version 1 and a credits array.")
    credits = {}
    for row in payload["credits"]:
        if not isinstance(row, dict) or row.get("source") != "beatport":
            continue
        role = row.get("role")
        if not isinstance(role, str) or role not in _ROLE_FIELDS or row.get("credit_field") != _ROLE_FIELDS[role]:
            continue
        edition = _beatport_ref(row.get("source_url"), "track")
        contributor = _beatport_ref(row.get("profile_url"), "artist")
        if (edition and contributor and row.get("recording_id") == edition
                and row.get("contributor_id") == contributor):
            credits.setdefault(("beatport", edition), set()).add(("beatport", contributor, role))
    return {ref: frozenset(contributors) for ref, contributors in credits.items()}


def shared_contributors(evidence: ContributorEvidence, outgoing: RecordingRef, incoming: RecordingRef):
    """Return exact source-role intersections, with unknown credits left unknown."""
    return evidence.get(outgoing, frozenset()) & evidence.get(incoming, frozenset())


def has_contributor_diversity(evidence: ContributorEvidence, outgoing: RecordingRef,
                              incumbent: RecordingRef, alternative: RecordingRef) -> bool:
    """An alternate corroborates different credits in every role at issue.

    Consumers must establish that both transitions are feasible and musically
    comparable. This checks the same role only. A different remixer's credit
    gives no evidence about the producer. Uncredited alternatives are unknown.
    """
    repeated = shared_contributors(evidence, outgoing, incumbent)
    roles = {(source, role) for source, _, role in evidence.get(alternative, ())}
    return (bool(repeated) and not shared_contributors(evidence, outgoing, alternative)
            and all((source, role) in roles for source, _, role in repeated))
