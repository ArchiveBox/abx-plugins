"""Regroup indexed storage entries without opening collection files."""

from functools import lru_cache
import time
import json
import re

FIELDS = ("date", "domain", "plugin")
SNAPSHOT = re.compile(
    r"/snapshots/(\d{8})(?:/([^/]+)(?:/[0-9a-fA-F-]{32,36}(?:/([^/]+)(/.*)?)?)?)?$",
)


@lru_cache(maxsize=8192)
def dimensions(path, kind):
    match = SNAPSHOT.search(path)
    if not match:
        return '["","",""]'
    day, domain, plugin, nested = match.groups()
    # Date and domain folders are useful as soon as BFS discovers them; a
    # snapshot UUID or plugin listing is not needed to classify their estimates.
    # Files directly inside a snapshot are not plugin directories.
    plugin = plugin if nested or kind == "dir" else ""
    return json.dumps([f"{day[:4]}-{day[4:6]}-{day[6:]}", domain or "", plugin or ""])


def browse(
    db,
    root,
    *,
    path,
    order,
    values,
    metric,
    query,
    offset,
    hidden,
    estimate,
    samples,
):
    if tuple(sorted(order)) != tuple(sorted(FIELDS)) or len(values) > 5:
        raise ValueError("Invalid storage grouping")
    started = time.monotonic()
    db.create_function("storage_dimensions", 2, dimensions, deterministic=True)

    def projected(data, path):
        return json.dumps(estimate({**json.loads(data), "path": path}))

    db.create_function("storage_estimate", 2, projected)
    # SQLite spills temporary grouping data to disk rather than growing an HTTP
    # worker's Python heap with every file in a large collection.
    db.execute("PRAGMA temp_store = FILE")
    where = "1"
    args = []
    if path:
        where += " AND (e.path = ? OR (e.path >= ? AND e.path < ?))"
        args.extend([path, path + "/", path + "/\uffff"])
    if not hidden:
        where += " AND e.path NOT LIKE '.%' AND e.path NOT LIKE '%/.%'"
    args.append(str(root).rstrip("/") + "/")
    # Unlisted days/domains/snapshots have no plugin component yet. Allocate
    # their existing size estimates using measured plugin shares, including
    # snapshots where a plugin was absent. Otherwise Plugin silently drops
    # almost all unexplored storage and looks like a tiny completed inventory.
    shares = {
        plugin: {
            metric: values[metric] / max(1, samples[metric])
            for metric in ("disk", "apparent")
        }
        for plugin, values in samples.get("plugins", {}).items()
    }
    # Date occupies three consecutive navigation levels wherever the user puts
    # it in the grouping order. Reuse the indexed date; never inspect mtimes.
    fields = []
    for field in order:
        expression = f"json_extract(dimensions, '$[{FIELDS.index(field)}]')"
        fields.extend(
            [
                f"substr({expression}, {start}, {length})"
                for start, length in ((1, 4), (6, 2), (9, 2))
            ]
            if field == "date"
            else [expression],
        )
    visible_fields = fields[: len(values) + 1]
    # Collapse to the dimensions this page actually needs before allocating
    # missing plugin outputs. Plugin-first needs dozens of rows, not every
    # unlisted domain multiplied by every sampled plugin on each refresh.
    aggregate = (
        "SELECT path, type, dimensions, sum(disk) AS disk, sum(apparent) AS apparent, "
        "sum(entries) AS entries, estimated FROM ungrouped GROUP BY "
        + ", ".join([*visible_fields, "estimated"])
        if len(values) < len(fields)
        else "SELECT * FROM ungrouped"
    )
    args.append(
        json.dumps(
            shares
            if any("'$[2]'" in field for field in visible_fields)
            and len(values) < len(fields)
            else {},
        ),
    )
    selected = []
    for field, value in zip(fields, values, strict=False):
        selected.append(f"{field} = ?")
        args.append(value)
    # Group only entries with this dimension. Collection databases have no
    # snapshot date/domain/plugin and must not swallow the map in an empty group.
    if len(values) < len(fields):
        selected.append(f"{fields[len(values)]} != ''")
    selected_where = " AND ".join(selected) or "1"
    if len(values) < len(fields):
        groups = f"""SELECT {fields[len(values)]} AS name,
            sum(disk) AS disk, sum(apparent) AS apparent, sum(entries) AS entries, max(estimated) AS estimated,
            'dir' AS type FROM selected GROUP BY name"""
    else:
        groups = "SELECT path AS name, disk, apparent, 1 AS entries, estimated, type FROM selected WHERE type != 'dir'"
    # Directory records contain subtree totals. Subtract their immediate children
    # before regrouping so every allocated byte and inventory item contributes
    # exactly once, including hard links already accounted for by the scanner.
    # Only unlisted leaf directories receive an estimate. Estimating ancestors
    # as well would count the same unexplored subtree at every nesting level.
    sql = f"""WITH projected AS MATERIALIZED (
        SELECT e.rowid, e.path, e.data,
          CASE WHEN json_extract(e.data, '$.pending') > 0
            AND NOT EXISTS (SELECT 1 FROM entries c WHERE c.parent = e.rowid)
          THEN storage_estimate(e.data, e.path) ELSE e.data END AS sized
        FROM entries e WHERE {where}
    ), ungrouped AS MATERIALIZED (
        SELECT e.path, json_extract(e.data, '$.type') AS type,
          storage_dimensions(? || e.path, json_extract(e.data, '$.type')) AS dimensions,
          json_extract(e.sized, '$.disk') - CASE WHEN json_extract(e.data, '$.type') = 'dir'
            THEN coalesce((SELECT sum(json_extract(c.data, '$.disk')) FROM entries c WHERE c.parent = e.rowid), 0) ELSE 0 END AS disk,
          json_extract(e.sized, '$.apparent') - CASE WHEN json_extract(e.data, '$.type') = 'dir'
            THEN coalesce((SELECT sum(json_extract(c.data, '$.apparent')) FROM entries c WHERE c.parent = e.rowid), 0) ELSE 0 END AS apparent,
          1 AS entries, coalesce(json_extract(e.sized, '$.estimated'), 0) AS estimated
        FROM projected e
    ), measured AS MATERIALIZED ({aggregate}), shares AS MATERIALIZED (
        SELECT key AS plugin, json_extract(value, '$.disk') AS disk,
          json_extract(value, '$.apparent') AS apparent FROM json_each(?)
    ), records AS MATERIALIZED (
        SELECT path, type, dimensions,
          disk * CASE WHEN estimated AND json_extract(dimensions, '$[2]') = ''
            THEN 1 - coalesce((SELECT sum(disk) FROM shares), 0) ELSE 1 END AS disk,
          apparent * CASE WHEN estimated AND json_extract(dimensions, '$[2]') = ''
            THEN 1 - coalesce((SELECT sum(apparent) FROM shares), 0) ELSE 1 END AS apparent,
          entries, estimated FROM measured
        UNION ALL
        SELECT m.path, 'dir', json_set(m.dimensions, '$[2]', s.plugin),
          m.disk * s.disk, m.apparent * s.apparent, m.entries, 1
        FROM measured m CROSS JOIN shares s
        WHERE m.estimated AND json_extract(m.dimensions, '$[2]') = ''
    ), selected AS MATERIALIZED (SELECT * FROM records WHERE {selected_where}),
    grouped AS ({groups}),
    page AS (SELECT * FROM grouped WHERE instr(lower(name), lower(?)) > 0
             ORDER BY {metric} DESC, name LIMIT 257 OFFSET ?)
    SELECT (SELECT coalesce(sum(disk), 0) FROM selected),
           (SELECT coalesce(sum(apparent), 0) FROM selected),
           (SELECT coalesce(sum(entries), 0) FROM selected),
           (SELECT coalesce(max(estimated), 0) FROM selected),
           (SELECT json_group_array(json_object('name', name, 'disk', disk,
               'apparent', apparent, 'entries', entries, 'estimated', estimated, 'type', type)) FROM page)
    """
    args.extend([query, offset])
    disk, apparent, count, estimated, raw = db.execute(sql, args).fetchone()
    rows = json.loads(raw)
    for entry in rows:
        if len(values) < len(fields):
            entry["group_path"] = [*values, entry["name"]]
            entry["path"] = "/".join(entry["group_path"])
        else:
            entry["path"] = entry.pop("name")
        entry["errors"] = 0
    result = {
        "entry": {
            "path": "/".join(values),
            "type": "dir",
            "disk": disk,
            "apparent": apparent,
            "entries": count,
            "estimated": bool(estimated),
            "errors": 0,
        },
        "entries": rows[:256],
        "next": offset + 256 if len(rows) > 256 else None,
    }

    # A full grouping query is local but still costs CPU. Space live refreshes
    # according to its measured cost rather than repeatedly regrouping the
    # entire inventory while captures and the scan need the same server.
    result["poll_after"] = max(15, (time.monotonic() - started) * 20)
    return result
