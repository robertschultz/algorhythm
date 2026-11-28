from datetime import datetime, timezone

from hyphy_curator.catalog import Recording

NOW = datetime(2026, 11, 28, 17, tzinfo=timezone.utc)
SEED_ID = "9b8548a9-5991-42a9-ba96-fe83bd238b7a"


def song(track_id, artist, genre="house", bpm=124, **kwargs):
    return Recording("fixture", track_id, "Track " + track_id, (artist,),
                     "https://example.com/track/" + track_id, (genre,), bpm, **kwargs)
