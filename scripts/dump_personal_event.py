#!/usr/bin/env python3
"""Diagnostic: dump a specific personal calendar event by UID.

Usage:
    poetry run python scripts/dump_personal_event.py <personal_uid>
"""

import sys
from configparser import ConfigParser

import gi

gi.require_version("EDataServer", "1.2")
gi.require_version("ICalGLib", "3.0")
from gi.repository import EDataServer
from gi.repository import ICalGLib

from eds_calendar_sync.eds_client import EDSCalendarClient
from eds_calendar_sync.models import DEFAULT_CONFIG


def main():
    if len(sys.argv) < 2:
        print("Usage: poetry run python scripts/dump_personal_event.py <personal_uid>")
        sys.exit(1)

    target_uid = sys.argv[1]

    cfg = ConfigParser()
    cfg.read(DEFAULT_CONFIG)

    personal_ids = []
    for section in cfg.sections():
        val = cfg.get(section, "personal_calendar_id", fallback=None)
        if val:
            personal_ids.append((section, val))

    if not personal_ids:
        print("No personal_calendar_id found in config.")
        sys.exit(1)

    registry = EDataServer.SourceRegistry.new_sync(None)

    for pair_name, personal_id in personal_ids:
        client = EDSCalendarClient(registry, personal_id)
        client.connect()

        comp = client.get_event(target_uid)
        if not comp:
            print(f"[{pair_name}] UID not found: {target_uid}")
            continue

        # If it's a VCALENDAR, dig into the VEVENT
        vevent = comp
        if comp.isa() == ICalGLib.ComponentKind.VCALENDAR_COMPONENT:
            vevent = comp.get_first_component(ICalGLib.ComponentKind.VEVENT_COMPONENT)
            if not vevent:
                print(f"[{pair_name}] VCALENDAR found but no VEVENT child")
                continue

        print(f"\n[{pair_name}] Found event:")
        print(f"  SUMMARY  : {vevent.get_summary()}")
        print(f"  UID      : {vevent.get_uid()}")

        dtstart = vevent.get_first_property(ICalGLib.PropertyKind.DTSTART_PROPERTY)
        print(f"  DTSTART  : {dtstart.get_value_as_string() if dtstart else '(none)'}")

        rrule = vevent.get_first_property(ICalGLib.PropertyKind.RRULE_PROPERTY)
        print(f"  RRULE    : {rrule.get_value_as_string() if rrule else '(none)'}")

        rid = vevent.get_first_property(ICalGLib.PropertyKind.RECURRENCEID_PROPERTY)
        print(f"  RID      : {rid.get_value_as_string() if rid else '(none)'}")

        ex = vevent.get_first_property(ICalGLib.PropertyKind.EXDATE_PROPERTY)
        exdates = []
        while ex:
            exdates.append(ex.get_value_as_string())
            ex = vevent.get_next_property(ICalGLib.PropertyKind.EXDATE_PROPERTY)
        for e in exdates:
            print(f"  EXDATE   : {e}")

        status = vevent.get_first_property(ICalGLib.PropertyKind.STATUS_PROPERTY)
        print(f"  STATUS   : {status.get_value_as_string() if status else '(none)'}")

        transp = vevent.get_first_property(ICalGLib.PropertyKind.TRANSP_PROPERTY)
        print(f"  TRANSP   : {transp.get_value_as_string() if transp else '(none)'}")

        print("\n  --- raw iCal ---")
        print(comp.as_ical_string())


if __name__ == "__main__":
    main()
