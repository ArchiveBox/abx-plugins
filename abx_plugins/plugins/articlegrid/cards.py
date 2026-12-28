import json


def template_context(slot, context):
    if slot != "grid_byline":
        return {}
    return {"graph": json.dumps(context["card"]["related_files"] or {})}
