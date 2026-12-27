def institutions(entry):
    """Keep publication affiliations small even for large collaborations."""
    return [
        {k: org[k] for k in ("id", "display_name") if org.get(k)}
        for org in (entry.get("institutions") or [])[:3]
        if isinstance(org, dict) and org.get("display_name")
    ]
