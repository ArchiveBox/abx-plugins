"""Regroup indexed storage entries without opening collection files."""

from functools import lru_cache
import time
import json
import re

FIELDS = ("date", "domain", "plugin")
SNAPSHOT = re.compile(
    r"/snapshots/(\d{8})/([^/]+)/[0-9a-fA-F-]{32,36}(?:/([^/]+)(/.*)?)?$",
)


@lru_cache(maxsize=8192)
def dimensions(path, kind):
    match = SNAPSHOT.search(path)
    if not match:
        return '["","",""]'
    day, domain, plugin, nested = match.groups()
    # Files directly inside a snapshot are not plugin directories. Keep them
    # in the unassigned group, together with collection metadata outside it.
    plugin = plugin if nested or kind == "dir" else ""
    return json.dumps([f"{day[:4]}-{day[4:6]}-{day[6:]}", domain, plugin or ""])


def browse(db, root, *, path, order, values, metric, query, offset, hidden):
    if tuple(sorted(order)) != tuple(sorted(FIELDS)) or len(values) > 3:
        raise ValueError("Invalid storage grouping")
    started = time.monotonic()
    db.create_function("storage_dimensions", 2, dimensions, deterministic=True)
    # SQLite spills temporary grouping data to disk rather than growing an HTTP
    # worker's Python heap with every file in a large collection.
    db.execute("PRAGMA temp_store = FILE")
    where = "1"
    args = [str(root).rstrip("/") + "/"]
    if path:
        where += " AND (e.path = ? OR (e.path >= ? AND e.path < ?))"
        args.extend([path, path + "/", path + "/\uffff"])
    if not hidden:
        where += " AND e.path NOT LIKE '.%' AND e.path NOT LIKE '%/.%'"
    selected = []
    for field, value in zip(order, values, strict=False):
        selected.append(f"json_extract(dimensions, '$[{FIELDS.index(field)}]') = ?")
        args.append(value)
    selected_where = " AND ".join(selected) or "1"
    if len(values) < 3:
        dimension = FIELDS.index(order[len(values)])
        groups = f"""SELECT json_extract(dimensions, '$[{dimension}]') AS name,
            sum(disk) AS disk, sum(apparent) AS apparent, count(*) AS entries,
            'dir' AS type FROM selected GROUP BY name"""
    else:
        groups = "SELECT path AS name, disk, apparent, 1 AS entries, type FROM selected WHERE type != 'dir'"
    # Directory records contain subtree totals. Subtract their immediate children
    # before regrouping so every allocated byte and inventory item contributes
    # exactly once, including hard links already accounted for by the scanner.
    sql = f"""WITH records AS MATERIALIZED (
        SELECT e.path, json_extract(e.data, '$.type') AS type,
          storage_dimensions(? || e.path, json_extract(e.data, '$.type')) AS dimensions,
          json_extract(e.data, '$.disk') - CASE WHEN json_extract(e.data, '$.type') = 'dir'
            THEN coalesce((SELECT sum(json_extract(c.data, '$.disk')) FROM entries c WHERE c.parent = e.rowid), 0) ELSE 0 END AS disk,
          json_extract(e.data, '$.apparent') - CASE WHEN json_extract(e.data, '$.type') = 'dir'
            THEN coalesce((SELECT sum(json_extract(c.data, '$.apparent')) FROM entries c WHERE c.parent = e.rowid), 0) ELSE 0 END AS apparent
        FROM entries e WHERE {where}
    ), selected AS MATERIALIZED (SELECT * FROM records WHERE {selected_where}),
    grouped AS ({groups}),
    page AS (SELECT * FROM grouped WHERE instr(lower(name), lower(?)) > 0
             ORDER BY {metric} DESC, name LIMIT 257 OFFSET ?)
    SELECT (SELECT coalesce(sum(disk), 0) FROM selected),
           (SELECT coalesce(sum(apparent), 0) FROM selected),
           (SELECT count(*) FROM selected),
           (SELECT json_group_array(json_object('name', name, 'disk', disk,
               'apparent', apparent, 'entries', entries, 'type', type)) FROM page)
    """
    args.extend([query, offset])
    disk, apparent, count, raw = db.execute(sql, args).fetchone()
    rows = json.loads(raw)
    for entry in rows:
        if len(values) < 3:
            entry["group_path"] = [*values, entry["name"]]
            entry["name"] = entry["name"] or "—"
            entry["path"] = "/".join(value or "—" for value in entry["group_path"])
        else:
            entry["path"] = entry.pop("name")
        entry["errors"] = 0
    result = {
        "entry": {
            "path": "/".join(value or "—" for value in values),
            "type": "dir",
            "disk": disk,
            "apparent": apparent,
            "entries": count,
            "errors": 0,
        },
        "entries": rows[:256],
        "next": offset + 256 if len(rows) > 256 else None,
    }

    # A full grouping query is local but still costs CPU. Space live refreshes
    # according to its measured cost rather than repeatedly regrouping the
    # entire inventory while captures and the scan need the same server.
    result["poll_after"] = max(2, (time.monotonic() - started) * 20)
    return result
