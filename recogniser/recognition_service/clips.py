"""Storage for the small rotating set of review audio clips."""

from __future__ import annotations

import logging
import os
import re
import shutil
from pathlib import Path
from typing import List, Optional, Tuple

log = logging.getLogger(__name__)

_CLIP_NAME = re.compile(r"^review_(\d+)\.wav$")


class ClipStore:
    """Keeps only the newest ``limit`` review clips on disk.

    Older clips are deleted while their FFT fingerprints stay in the database,
    so the review item can still be classified from the remaining information.
    """

    def __init__(self, directory: str, limit: int = 10):
        self.directory = Path(directory)
        self.limit = max(1, int(limit))

    def _files(self) -> List[Tuple[int, Path]]:
        if not self.directory.exists():
            return []
        found = []
        for path in self.directory.iterdir():
            if not path.is_file():
                continue
            match = _CLIP_NAME.match(path.name)
            if not match:
                continue
            found.append((int(match.group(1)), path))
        found.sort(key=lambda item: item[0])
        return found

    def save(self, review_id: int, source_path: str) -> Tuple[Optional[str], List[str]]:
        """Copy the snippet for ``review_id``; return (filename, removed filenames)."""
        source = Path(source_path)
        if not source.is_file():
            return None, []
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.warning("Could not create clip directory %s: %s", self.directory, exc)
            return None, []
        filename = f"review_{int(review_id)}.wav"
        target = self.directory / filename
        try:
            shutil.copyfile(source, target)
        except OSError as exc:
            log.warning("Could not store review clip %s: %s", target, exc)
            return None, []
        return filename, self._prune()

    def _prune(self) -> List[str]:
        files = self._files()
        removed = []
        while len(files) > self.limit:
            _, path = files.pop(0)
            try:
                os.remove(path)
            except OSError as exc:
                log.warning("Could not remove old review clip %s: %s", path, exc)
                continue
            removed.append(path.name)
        return removed

    def resolve(self, filename: str) -> Optional[Path]:
        if not filename or os.path.basename(filename) != filename:
            return None
        path = self.directory / filename
        return path if path.is_file() else None

    def remove(self, filename: str) -> bool:
        if not filename or os.path.basename(filename) != filename:
            return False
        path = self.directory / filename
        try:
            os.remove(path)
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            log.warning("Could not remove review clip %s: %s", path, exc)
            return False
