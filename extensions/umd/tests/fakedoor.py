"""A stand-in for Herald's calendar write door, for umd's offline tests.

`lib/umd_pim.py` reaches the door through `umd_pim._door()`. Tests patch that
to return a `FakeDoor`, so nothing here talks to a calendar server, and no
Google client is imported. The event body has the shape calsync plans with.
"""

from __future__ import annotations

import contextlib
from unittest import mock


class FakeDoor:
    def __init__(self, calendars=None, live=None):
        self.calendars = calendars if calendars is not None else {"UMD Campus Events": "cal-1"}
        self.live = live or []
        self.windows = []

    def calendar_id(self, name):
        return self.calendars.get(name)

    def calendar_window(self, cal_id, lo, hi):
        self.windows.append((cal_id, lo, hi))
        return list(self.live)

    @staticmethod
    def build_event(*, summary, start, end, all_day, location, description,
                    color_id, sync_key, source_url, source_title):
        span = ({"date": start[:10]}, {"date": (end or start)[:10]}) if all_day else \
            ({"dateTime": start}, {"dateTime": end or start})
        return {"summary": summary, "start": span[0], "end": span[1],
                "location": location or "", "description": description or "",
                "colorId": color_id,
                "extendedProperties": {"private": {"syncKey": sync_key}}}


@contextlib.contextmanager
def installed(door=None):
    """Patch umd_pim so every calendar call reaches `door`."""
    import umd_pim  # noqa: PLC0415
    door = door or FakeDoor()
    with mock.patch.object(umd_pim, "_door", return_value=door):
        yield door
