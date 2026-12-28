# Bare "mail" and "calendar" also match newspapers and event listings.
# Scope other hosts to successful captures by the specific plugin.
EMAIL_AND_CALENDAR = {
    "query": (
        "domain__istartswith:mail. OR domain__istartswith:calendar. "
        "OR archiveresult__email__status__exact:succeeded OR archiveresult__calendar__status__exact:succeeded"
    ),
}


MEDIA_FOLDER = {
    "name": "✉️ Email & Calendar",
    "position": 7,
    "rules": EMAIL_AND_CALENDAR,
}
