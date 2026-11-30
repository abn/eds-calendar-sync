"""
iCal event sanitization — strips sensitive data before syncing.
"""

import datetime
import hashlib
import re

import gi

gi.require_version("ICalGLib", "3.0")
gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: F401 (GLib kept for version side-effect)
from gi.repository import ICalGLib  # noqa: F401 (GLib kept for version side-effect)

# Regex to extract the UNTIL date from an RRULE string as YYYYMMDD.
# Works for both date-only (UNTIL=20260316) and UTC datetime
# (UNTIL=20260316T100000Z) — we only need the date portion.
_RRULE_UNTIL_RE = re.compile(r"UNTIL=(\d{8})")
_EXDATE_DATE_RE = re.compile(r"^EXDATE[^:\n]*:(\d{8})", re.MULTILINE)

# Increment this when sanitization logic changes in a way that affects the
# content of already-synced events (e.g. new fields included/excluded,
# new property normalisations).  Stored alongside each sync record so that
# a version bump forces a one-time re-sync of all existing events.
SANITIZER_VERSION = 4

# Google Calendar's own machine-readable conference section, delimited by a
# "-::~:~::...::~:~::-" marker pair and ending in "Please do not edit this
# section."  It contains nothing but Meet plumbing, so it is dropped whole.
_GMEET_BLOCK_RE = re.compile(r"-::~[~:]*::-.*?-::~[~:]*::-", re.DOTALL)

# A Google Meet join URL and the matching dial-in helper URL.  Both embed the
# meeting code, which is what Google matches on.
_GMEET_URL_RE = re.compile(r"https?://meet\.google\.com/[a-z]{3}-[a-z]{4}-[a-z]{3}\S*")
_GMEET_TEL_RE = re.compile(r"https?://tel\.meet/\S*")

# Substituted for a Meet URL that appears outside Google's own block (e.g. one
# added by a scheduling tool), so the surrounding sentence still reads sensibly.
_GMEET_OMITTED = "(Google Meet link omitted — join from the work calendar)"


class EventSanitizer:
    """Handles sanitization of calendar events per privacy spec."""

    @staticmethod
    def is_managed_event(component: ICalGLib.Component) -> bool:
        """Check if an event was created by our sync tool."""
        # Check CATEGORIES property for our marker
        # (X-properties and COMMENT are stripped by Microsoft 365, so we use CATEGORIES)
        prop = component.get_first_property(ICalGLib.PropertyKind.CATEGORIES_PROPERTY)
        while prop:
            categories = prop.get_categories()
            if categories and "CALENDAR-SYNC-MANAGED" in categories:
                return True
            prop = component.get_next_property(ICalGLib.PropertyKind.CATEGORIES_PROPERTY)
        return False

    @staticmethod
    def _remove_all_properties(component: ICalGLib.Component, prop_kind: ICalGLib.PropertyKind):
        """Remove all instances of a specific property from a component."""
        prop = component.get_first_property(prop_kind)
        while prop:
            component.remove_property(prop)
            prop = component.get_first_property(prop_kind)

    @classmethod
    def _strip_google_meet_references(cls, event: ICalGLib.Component):
        """Remove Google Meet join links from DESCRIPTION and LOCATION in-place.

        Google Calendar refuses to let a second event use a Meet code that
        belongs to another event.  When it finds one it applies meeting-code-reuse
        protection: it mints a replacement code, rewrites DESCRIPTION with its own
        join block and *clears LOCATION*.  The mirror then advertises a join link
        that leads nowhere near the real meeting, and its location is gone.

        Declaring the source conference in X-GOOGLE-CONFERENCE does not help —
        verified against Google, which rotated the code anyway.  The code itself
        is what it matches on, wherever it appears, so the only way to keep the
        rest of the event intact is to carry no Meet code at all.

        Everything else in DESCRIPTION/LOCATION is preserved verbatim; join the
        meeting from the work calendar, which still holds the real link.
        """

        def _clean(text: str) -> str:
            text = _GMEET_BLOCK_RE.sub("", text)
            text = _GMEET_URL_RE.sub(_GMEET_OMITTED, text)
            text = _GMEET_TEL_RE.sub(_GMEET_OMITTED, text)
            # Tidy up the whitespace the removals leave behind.
            text = re.sub(r"[ \t]+\n", "\n", text)
            text = re.sub(r"\n{3,}", "\n\n", text)
            return text.strip()

        desc_prop = event.get_first_property(ICalGLib.PropertyKind.DESCRIPTION_PROPERTY)
        if desc_prop:
            original = desc_prop.get_description() or ""
            cleaned = _clean(original)
            if cleaned != original:
                cls._remove_all_properties(event, ICalGLib.PropertyKind.DESCRIPTION_PROPERTY)
                if cleaned:
                    event.add_property(ICalGLib.Property.new_description(cleaned))

        loc_prop = event.get_first_property(ICalGLib.PropertyKind.LOCATION_PROPERTY)
        if loc_prop:
            original = loc_prop.get_location() or ""
            cleaned = _clean(original)
            if cleaned != original:
                # A location that was nothing but Meet URLs leaves only
                # separators behind — drop the property rather than keep noise.
                if not re.search(r"\w", cleaned.replace(_GMEET_OMITTED, "")):
                    cleaned = ""
                cls._remove_all_properties(event, ICalGLib.PropertyKind.LOCATION_PROPERTY)
                if cleaned:
                    event.add_property(ICalGLib.Property.new_location(cleaned))

    @staticmethod
    def _remove_all_components(component: ICalGLib.Component, comp_kind: ICalGLib.ComponentKind):
        """Remove all sub-components of a specific kind."""
        subcomp = component.get_first_component(comp_kind)
        while subcomp:
            component.remove_component(subcomp)
            subcomp = component.get_first_component(comp_kind)

    @staticmethod
    def get_source_fingerprint(component: ICalGLib.Component) -> str | None:
        """Extract the 16-char source fingerprint from CALENDAR-SYNC-SRC-* categories, or None."""
        prop = component.get_first_property(ICalGLib.PropertyKind.CATEGORIES_PROPERTY)
        while prop:
            categories = prop.get_categories() or ""
            if categories.startswith("CALENDAR-SYNC-SRC-"):
                return categories[len("CALENDAR-SYNC-SRC-") :]
            prop = component.get_next_property(ICalGLib.PropertyKind.CATEGORIES_PROPERTY)
        return None

    @classmethod
    def sanitize(
        cls,
        ical_string: str,
        new_uid: str,
        mode: str = "normal",
        keep_reminders: bool = False,
        source_uid: str | None = None,
        private_work_sync: bool = False,
    ) -> ICalGLib.Component:
        """
        Parse an iCal string, replace UID, and strip sensitive data.

        Args:
            ical_string: Raw iCal data from source calendar
            new_uid: New UUID to assign to the event
            mode: 'normal' = work→personal (keep title; location/description kept
                  unless private_work_sync is True)
                  'busy' = personal→work (strip everything, title becomes "Busy")
            keep_reminders: When True, preserve VALARM sub-components.
                  Defaults to False — reminders are stripped to prevent
                  duplicate notifications on the target calendar.
            source_uid: When provided, a SHA-256 fingerprint of this UID is
                  embedded as a CATEGORIES:CALENDAR-SYNC-SRC-<hex16> property.
                  Used for orphan recovery after a crash-before-commit.
            private_work_sync: When True (work→personal), replace SUMMARY with
                  "Work Commitment" and strip LOCATION and DESCRIPTION so that
                  personal calendar viewers cannot see work event details.
                  Has no effect when mode='busy'.

        Returns:
            Sanitized ICalGLib.Component ready for target calendar
        """
        comp = ICalGLib.Component.new_from_string(ical_string)

        # Properties to strip for security/privacy
        # Note: We strip these specific properties and retain everything else
        # (SUMMARY, DTSTART, DTEND, RRULE, EXDATE, etc. are kept by default)
        #
        # RECURRENCE-ID is stripped to make each event standalone in the target
        # calendar. Exception occurrences from recurring series (which carry
        # RECURRENCE-ID) are created as ordinary one-off events so the target
        # Exchange/CalDAV backend does not reject them with "ExpandSeries can
        # only be performed against a series".
        # Always strip these (sensitive protocol/tracking data)
        strip_props = [
            ICalGLib.PropertyKind.ATTACH_PROPERTY,
            ICalGLib.PropertyKind.URL_PROPERTY,
            ICalGLib.PropertyKind.ORGANIZER_PROPERTY,
            ICalGLib.PropertyKind.ATTENDEE_PROPERTY,
            ICalGLib.PropertyKind.RECURRENCEID_PROPERTY,
            # Strip STATUS so Exchange creates the event as a plain appointment
            # rather than attempting to process it as a meeting response.
            # STATUS:CANCELLED events are skipped entirely before sanitize.
            ICalGLib.PropertyKind.STATUS_PROPERTY,
            # Strip all vendor/server-specific X- extension properties.
            # Exchange embeds X-MS-OLK-*, X-MICROSOFT-CDO-*, and
            # X-MS-EXCHANGE-ORGANIZATION-* properties that can reference
            # internal Exchange objects in the source tenant.  Keeping them
            # causes ErrorItemNotFound when the target Exchange server tries
            # to resolve those references.
            #
            # X-GOOGLE-CONFERENCE goes too.  Preserving it to declare the
            # source Meet room was tried and verified not to work: Google
            # rotates a reused meeting code regardless of how it is declared
            # (see _strip_google_meet_references).
            ICalGLib.PropertyKind.X_PROPERTY,
            # COMMENT is stripped by M365 anyway (see is_managed_event comment),
            # but stripping proactively prevents it being used as the body fallback
            # by Exchange when DESCRIPTION is absent, which triggers
            # ErrorInvalidRequest: body of the item is invalid.
            ICalGLib.PropertyKind.COMMENT_PROPERTY,
        ]

        # Strip DESCRIPTION and LOCATION only in busy mode (personal→work)
        # or when private_work_sync is enabled (work→personal).
        strip_details = mode == "busy" or private_work_sync
        if strip_details:
            strip_props += [
                ICalGLib.PropertyKind.DESCRIPTION_PROPERTY,
                ICalGLib.PropertyKind.LOCATION_PROPERTY,
            ]

        def sanitize_vevent(event):
            """Sanitize a single VEVENT component."""
            # Replace UID to disconnect from source tracking
            cls._remove_all_properties(event, ICalGLib.PropertyKind.UID_PROPERTY)
            event.add_property(ICalGLib.Property.new_uid(new_uid))

            # Strip security/protocol-sensitive properties
            for prop_kind in strip_props:
                cls._remove_all_properties(event, prop_kind)

            # When the details are retained, they must not carry a Google Meet
            # code: a Google-backed target would claim the event and overwrite
            # them.  When they are stripped, there is nothing to clean.
            if not strip_details:
                cls._strip_google_meet_references(event)

            # Remove alarms to prevent duplicate notifications.
            # Preserved only when the caller has explicitly opted in.
            if not keep_reminders:
                cls._remove_all_components(event, ICalGLib.ComponentKind.VALARM_COMPONENT)

            # For 'busy' mode, replace title with "Busy"
            if mode == "busy":
                cls._remove_all_properties(event, ICalGLib.PropertyKind.SUMMARY_PROPERTY)
                event.add_property(ICalGLib.Property.new_summary("Busy"))
            elif private_work_sync:
                cls._remove_all_properties(event, ICalGLib.PropertyKind.SUMMARY_PROPERTY)
                event.add_property(ICalGLib.Property.new_summary("Work Commitment"))

            # Advance DTSTART (and DTEND) to the first occurrence not excluded
            # by EXDATE, when DTSTART itself falls on an excluded date.
            # Exchange does not reliably suppress a series occurrence when the
            # EXDATE coincides with DTSTART — it may still render that first
            # occurrence in the calendar.  Moving the series start to the next
            # valid date avoids the ambiguity entirely.
            _dts_prop = event.get_first_property(ICalGLib.PropertyKind.DTSTART_PROPERTY)
            _rrule_prop = event.get_first_property(ICalGLib.PropertyKind.RRULE_PROPERTY)
            if _dts_prop and _rrule_prop:
                _exdates: set[str] = set()
                _ed_p = event.get_first_property(ICalGLib.PropertyKind.EXDATE_PROPERTY)
                while _ed_p:
                    try:
                        _et = _ed_p.get_exdate()
                        if _et and not _et.is_null_time():
                            _exdates.add(
                                f"{_et.get_year():04d}{_et.get_month():02d}{_et.get_day():02d}"
                            )
                    except Exception:
                        pass
                    _ed_p = event.get_next_property(ICalGLib.PropertyKind.EXDATE_PROPERTY)
                # Fallback: VALUE=DATE EXDATEs return null_time via get_exdate()
                # in some libical-glib builds; parse them from the iCal string.
                if not _exdates:
                    try:
                        for _em in _EXDATE_DATE_RE.finditer(event.as_ical_string() or ""):
                            _exdates.add(_em.group(1))
                    except Exception:
                        pass
                if _exdates:
                    _dts = _dts_prop.get_dtstart()
                    _dts_date = f"{_dts.get_year():04d}{_dts.get_month():02d}{_dts.get_day():02d}"
                    if _dts_date in _exdates:
                        try:
                            # Compute event duration so DTEND can be shifted by the
                            # same amount as DTSTART.
                            _dte_prop = event.get_first_property(
                                ICalGLib.PropertyKind.DTEND_PROPERTY
                            )
                            if _dte_prop:
                                _dte = _dte_prop.get_dtend()
                                _dts_py = datetime.datetime(
                                    _dts.get_year(),
                                    _dts.get_month(),
                                    _dts.get_day(),
                                    _dts.get_hour(),
                                    _dts.get_minute(),
                                    _dts.get_second(),
                                )
                                _dte_py = datetime.datetime(
                                    _dte.get_year(),
                                    _dte.get_month(),
                                    _dte.get_day(),
                                    _dte.get_hour(),
                                    _dte.get_minute(),
                                    _dte.get_second(),
                                )
                                _dur = _dte_py - _dts_py
                            else:
                                _dte_prop = None
                                _dur = datetime.timedelta(hours=1)

                            # Find first RRULE occurrence not in EXDATE.
                            _rule = _rrule_prop.get_rrule()
                            # Parse UNTIL for explicit bounding — same fix
                            # as has_valid_occurrences: when DTSTART has a
                            # TZID and UNTIL is date-only, libical may emit
                            # occurrences past UNTIL.  Guard against advancing
                            # DTSTART beyond the series end.  Parse from the
                            # raw string rather than rule.get_until() which
                            # may silently fail in some libical-glib builds.
                            _adv_until_str = None
                            try:
                                # Parse UNTIL from comp.as_ical_string() (the
                                # root component string) rather than from the
                                # RRULE property accessor, which may silently
                                # fail in some libical-glib builds.  comp is
                                # accessible from the enclosing sanitize scope.
                                _adv_m = _RRULE_UNTIL_RE.search(comp.as_ical_string() or "")
                                if _adv_m:
                                    _adv_until_str = _adv_m.group(1)
                            except Exception:
                                pass
                            # Use a floating (timezone-free) copy of _dts to
                            # avoid TZID resolution failures in RecurIterator
                            # (same fix as in has_valid_occurrences).
                            try:
                                _dts_fl = ICalGLib.Time.new_from_string(
                                    f"{_dts.get_year():04d}{_dts.get_month():02d}"
                                    f"{_dts.get_day():02d}"
                                    f"T{_dts.get_hour():02d}{_dts.get_minute():02d}"
                                    f"{_dts.get_second():02d}"
                                )
                            except Exception:
                                _dts_fl = _dts
                            _it = ICalGLib.RecurIterator.new(_rule, _dts_fl)
                            for _ in range(500):
                                _occ = _it.next()
                                if _occ is None or _occ.is_null_time():
                                    break
                                _occ_date = (
                                    f"{_occ.get_year():04d}"
                                    f"{_occ.get_month():02d}"
                                    f"{_occ.get_day():02d}"
                                )
                                if _adv_until_str and _occ_date > _adv_until_str:
                                    break  # Don't advance DTSTART past UNTIL
                                if _occ_date not in _exdates:
                                    # Build new DTSTART / DTEND strings, preserving TZID.
                                    _tzid_param = _dts_prop.get_first_parameter(
                                        ICalGLib.ParameterKind.TZID_PARAMETER
                                    )
                                    _occ_py = datetime.datetime(
                                        _occ.get_year(),
                                        _occ.get_month(),
                                        _occ.get_day(),
                                        _occ.get_hour(),
                                        _occ.get_minute(),
                                        _occ.get_second(),
                                    )
                                    _new_dte_py = _occ_py + _dur
                                    if _tzid_param:
                                        _tz = _tzid_param.get_tzid()
                                        _new_dts_str = (
                                            f"DTSTART;TZID={_tz}:"
                                            f"{_occ_py.year:04d}{_occ_py.month:02d}"
                                            f"{_occ_py.day:02d}"
                                            f"T{_occ_py.hour:02d}{_occ_py.minute:02d}"
                                            f"{_occ_py.second:02d}"
                                        )
                                        _new_dte_str = (
                                            f"DTEND;TZID={_tz}:"
                                            f"{_new_dte_py.year:04d}{_new_dte_py.month:02d}"
                                            f"{_new_dte_py.day:02d}"
                                            f"T{_new_dte_py.hour:02d}{_new_dte_py.minute:02d}"
                                            f"{_new_dte_py.second:02d}"
                                        )
                                    else:
                                        _new_dts_str = (
                                            f"DTSTART:"
                                            f"{_occ_py.year:04d}{_occ_py.month:02d}"
                                            f"{_occ_py.day:02d}"
                                            f"T{_occ_py.hour:02d}{_occ_py.minute:02d}"
                                            f"{_occ_py.second:02d}Z"
                                        )
                                        _new_dte_str = (
                                            f"DTEND:"
                                            f"{_new_dte_py.year:04d}{_new_dte_py.month:02d}"
                                            f"{_new_dte_py.day:02d}"
                                            f"T{_new_dte_py.hour:02d}{_new_dte_py.minute:02d}"
                                            f"{_new_dte_py.second:02d}Z"
                                        )
                                    cls._remove_all_properties(
                                        event, ICalGLib.PropertyKind.DTSTART_PROPERTY
                                    )
                                    event.add_property(
                                        ICalGLib.Property.new_from_string(_new_dts_str)
                                    )
                                    if _dte_prop:
                                        cls._remove_all_properties(
                                            event, ICalGLib.PropertyKind.DTEND_PROPERTY
                                        )
                                        event.add_property(
                                            ICalGLib.Property.new_from_string(_new_dte_str)
                                        )
                                    break
                        except Exception:
                            pass  # On any error, leave DTSTART unchanged

            # Normalise EXDATE;VALUE=DATE to EXDATE;TZID=<tz>:<datetime>.
            # Exchange ignores date-only EXDATEs when DTSTART carries a TZID —
            # the two formats don't match in Exchange's internal comparison so
            # the excluded occurrences still appear in the calendar.
            # Re-read DTSTART here to pick up any advancement done above.
            _cur_dts_prop = event.get_first_property(ICalGLib.PropertyKind.DTSTART_PROPERTY)
            if _cur_dts_prop:
                _tz_norm_p = _cur_dts_prop.get_first_parameter(
                    ICalGLib.ParameterKind.TZID_PARAMETER
                )
                if _tz_norm_p:
                    _tz_norm = _tz_norm_p.get_tzid()
                    _dts_norm = _cur_dts_prop.get_dtstart()
                    _hms_norm = (
                        f"T{_dts_norm.get_hour():02d}"
                        f"{_dts_norm.get_minute():02d}"
                        f"{_dts_norm.get_second():02d}"
                    )
                    _date_exdates: set[str] = set()
                    _ed_n = event.get_first_property(ICalGLib.PropertyKind.EXDATE_PROPERTY)
                    while _ed_n:
                        try:
                            _ed_t = _ed_n.get_exdate()
                            if _ed_t and not _ed_t.is_null_time() and _ed_t.is_date():
                                _date_exdates.add(
                                    f"{_ed_t.get_year():04d}"
                                    f"{_ed_t.get_month():02d}"
                                    f"{_ed_t.get_day():02d}"
                                )
                                event.remove_property(_ed_n)
                                _ed_n = event.get_first_property(
                                    ICalGLib.PropertyKind.EXDATE_PROPERTY
                                )
                                continue
                        except Exception:
                            pass
                        _ed_n = event.get_next_property(ICalGLib.PropertyKind.EXDATE_PROPERTY)
                    for _d in sorted(_date_exdates):
                        event.add_property(
                            ICalGLib.Property.new_from_string(
                                f"EXDATE;TZID={_tz_norm}:{_d}{_hms_norm}"
                            )
                        )

            # Add metadata to identify this as a managed event
            # Use CATEGORIES property (X-properties and COMMENT are stripped by Microsoft 365)
            # First remove any existing CATEGORIES to avoid duplicates
            cls._remove_all_properties(event, ICalGLib.PropertyKind.CATEGORIES_PROPERTY)
            categories_prop = ICalGLib.Property.new_categories("CALENDAR-SYNC-MANAGED")
            event.add_property(categories_prop)

            # Embed source UID fingerprint for orphan recovery after a crash.
            # A 16-char hex SHA-256 prefix is sufficient to uniquely identify
            # the source event and survives Exchange/Google round-trips.
            if source_uid is not None:
                fingerprint = hashlib.sha256(source_uid.encode()).hexdigest()[:16]
                src_prop = ICalGLib.Property.new_categories(f"CALENDAR-SYNC-SRC-{fingerprint}")
                event.add_property(src_prop)

            # Mark event as private so other users with read access to the
            # target calendar cannot see its title or details.
            # CLASS:PRIVATE is honoured by both Exchange/M365 ("Private
            # Appointment") and Google Calendar ("Private" visibility).
            cls._remove_all_properties(event, ICalGLib.PropertyKind.CLASS_PROPERTY)
            event.add_property(ICalGLib.Property.new_from_string("CLASS:PRIVATE"))

        # Check if comp is a VCALENDAR or a VEVENT directly
        if comp.isa() == ICalGLib.ComponentKind.VCALENDAR_COMPONENT:
            # Strip the METHOD property from the VCALENDAR wrapper.
            # METHOD:CANCEL or METHOD:REQUEST causes Exchange to treat the
            # create request as a meeting response and attempt to look up the
            # original meeting in the target calendar, resulting in
            # ErrorItemNotFound when the meeting doesn't exist there.
            cls._remove_all_properties(comp, ICalGLib.PropertyKind.METHOD_PROPERTY)

            # Process all VEVENT components inside VCALENDAR
            event = comp.get_first_component(ICalGLib.ComponentKind.VEVENT_COMPONENT)
            while event:
                sanitize_vevent(event)
                event = comp.get_next_component(ICalGLib.ComponentKind.VEVENT_COMPONENT)
        elif comp.isa() == ICalGLib.ComponentKind.VEVENT_COMPONENT:
            # It's already a VEVENT, sanitize it directly
            sanitize_vevent(comp)

        return comp
