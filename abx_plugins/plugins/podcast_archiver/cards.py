import json


def read_info(data, url):
    return json.loads(data)


snapshot_preview_metadata = {"podcast_archiver/*.info.json": read_info}
