"""Exact playback and transition evidence supplied by the consumer."""

from dataclasses import dataclass
from math import isfinite


RecordingRef = tuple[str, str]
TransitionRef = tuple[RecordingRef, RecordingRef]


def _exact_recording_ref(value):
    return (isinstance(value, tuple) and len(value) == 2
            and all(isinstance(part, str) and part.strip() for part in value))


@dataclass(frozen=True)
class PlaybackFeedback:
    """Playback constraints supplied for a single planning request."""

    unavailable_recordings: frozenset[RecordingRef] = frozenset()
    rejected_edges: frozenset[TransitionRef] = frozenset()

    def __post_init__(self):
        unavailable = tuple(self.unavailable_recordings)
        edges = tuple(self.rejected_edges)
        if (isinstance(self.unavailable_recordings, (str, bytes))
                or not all(_exact_recording_ref(ref) for ref in unavailable)):
            raise ValueError("Unavailable recordings require exact (source, recording_id) references.")
        if (isinstance(self.rejected_edges, (str, bytes))
                or not all(isinstance(edge, tuple) and len(edge) == 2
                           and all(_exact_recording_ref(ref) for ref in edge) for edge in edges)):
            raise ValueError("Rejected edges require exact (outgoing, incoming) recording references.")
        object.__setattr__(self, "unavailable_recordings", frozenset(unavailable))
        object.__setattr__(self, "rejected_edges", frozenset(edges))


@dataclass(frozen=True)
class StemFit:
    source: str
    vocal_overlap: float
    low_end_overlap: float
    drums_to_bass_gap: float

    def __post_init__(self):
        values = self.vocal_overlap, self.low_end_overlap, self.drums_to_bass_gap
        if (not isinstance(self.source, str) or not self.source.strip()
                or any(type(value) not in (int, float) or not isfinite(value) or not 0 <= value <= 1
                       for value in values)):
            raise ValueError("Stem evidence requires a source and normalized overlap values.")

    @property
    def adjustment(self):
        return 4 * self.vocal_overlap + 1.5 * self.low_end_overlap + self.drums_to_bass_gap - 1.25


def read_stem_evidence(payload):
    if type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
        raise ValueError("Unsupported transition evidence schema.")
    result = {}
    for pair in payload["pairs"]:
        key = tuple((pair[role]["source"], pair[role]["recording_id"]) for role in ("outgoing","incoming"))
        if not all(_exact_recording_ref(ref) for ref in key) or key in result:
            raise ValueError("Stem evidence requires unique, exact recording pairs.")
        result[key] = StemFit(**pair["stems"])
    return result
