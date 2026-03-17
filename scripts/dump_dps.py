#!/usr/bin/env python3
"""Diagnostic: dump all work-calendar VEVENTs whose SUMMARY matches a keyword.

Usage:
    poetry run python scripts/dump_dps.py [keyword]

keyword defaults to "DPS" if omitted.

Prints UID, RECURRENCE-ID presence, RRULE, EXDATE list, DTSTART, STATUS, TRANSP,
and the raw iCal for each matching VEVENT.  Run this to understand how Exchange
represents a recurring series (e.g. "Change all future occurrences") in EDS.
"""

import sys
from configparser import ConfigParser

import gi

gi.require_version("EDataServer", "1.2")
gi.require_version("ECal", "2.0")
gi.require_version("ICalGLib", "3.0")
from gi.repository import EDataServer
from gi.repository import ICalGLib

from eds_calendar_sync.eds_client import EDSCalendarClient
from eds_calendar_sync.models import DEFAULT_CONFIG
from eds_calendar_sync.sync.utils import parse_component


def _prop_str(comp, kind):
    p = comp.get_first_property(kind)
    return p.get_value_as_string() if p else None


def _all_prop_str(comp, kind):
    results = []
    p = comp.get_first_property(kind)
    while p:
        results.append(p.get_value_as_string())
        p = comp.get_next_property(kind)
    return results


def main():
    keyword = sys.argv[1] if len(sys.argv) > 1 else "DPS"

    cfg = ConfigParser()
    cfg.read(DEFAULT_CONFIG)

    # Collect all work_calendar_id values from all pairs
    work_ids = []
    for section in cfg.sections():
        for key in ("work_calendar_id",):
            val = cfg.get(section, key, fallback=None)
            if val:
                work_ids.append((section, val))

    if not work_ids:
        print("No work_calendar_id found in config. Check ~/.config/eds-calendar-sync.conf")
        sys.exit(1)

    registry = EDataServer.SourceRegistry.new_sync(None)

    for pair_name, work_id in work_ids:
        print(f"\n{'=' * 70}")
        print(f"Pair: {pair_name}  |  Work calendar: {work_id}")
        print(f"{'=' * 70}")

        client = EDSCalendarClient(registry, work_id)
        client.connect()

        events = client.get_all_events()
        matches = []
        for obj in events:
            comp = parse_component(obj)
            summary = _prop_str(comp, ICalGLib.PropertyKind.SUMMARY_PROPERTY) or ""
            if keyword.lower() in summary.lower():
                matches.append(comp)

        if not matches:
            print(f"  No VEVENTs matching '{keyword}' found.")
            continue

        print(f"  Found {len(matches)} VEVENT(s) matching '{keyword}':\n")
        for comp in matches:
            uid = comp.get_uid() or "(none)"
            summary = _prop_str(comp, ICalGLib.PropertyKind.SUMMARY_PROPERTY) or "(none)"
            rid = _prop_str(comp, ICalGLib.PropertyKind.RECURRENCEID_PROPERTY)
            rrule = _prop_str(comp, ICalGLib.PropertyKind.RRULE_PROPERTY)
            dtstart = _prop_str(comp, ICalGLib.PropertyKind.DTSTART_PROPERTY)
            status = _prop_str(comp, ICalGLib.PropertyKind.STATUS_PROPERTY)
            transp = _prop_str(comp, ICalGLib.PropertyKind.TRANSP_PROPERTY)
            exdates = _all_prop_str(comp, ICalGLib.PropertyKind.EXDATE_PROPERTY)

            print(f"  SUMMARY     : {summary}")
            print(f"  UID         : {uid}")
            print(f"  RECURRENCE-ID: {rid if rid else '(none — master VEVENT)'}")
            print(f"  DTSTART     : {dtstart}")
            print(f"  RRULE       : {rrule if rrule else '(none)'}")
            print(f"  STATUS      : {status}")
            print(f"  TRANSP      : {transp}")
            for ex in exdates:
                print(f"  EXDATE      : {ex}")
            print()
            print("  --- raw iCal ---")
            print(comp.as_ical_string())
            print(f"  {'-' * 60}")


if __name__ == "__main__":
    main()
