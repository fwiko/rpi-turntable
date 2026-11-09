from dataclasses import asdict, dataclass
from typing import Optional


@dataclass(eq=False)
class Track:
    artist: str
    title: str
    duration_seconds: Optional[float] = None
    album: Optional[str] = None
    cover_url: Optional[str] = None
    shazam_url: Optional[str] = None

    def __eq__(self, other):
        if not isinstance(other, Track):
            return False

        return (self.artist.casefold(), self.title.casefold()) == (
            other.artist.casefold(),
            other.title.casefold(),
        )

    def __hash__(self):
        return hash((self.artist.casefold(), self.title.casefold()))

    def __str__(self):
        return f"{self.artist} - {self.title}"

    def to_dict(self) -> dict:
        return asdict(self)
