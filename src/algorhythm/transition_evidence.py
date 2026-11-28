"""Pairwise transition evidence supplied by an audio-analysis consumer."""

from dataclasses import dataclass
from math import isfinite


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
        if any(not isinstance(value, str) or not value.strip() for ref in key for value in ref) or key in result:
            raise ValueError("Stem evidence requires unique, exact recording pairs.")
        result[key] = StemFit(**pair["stems"])
    return result
