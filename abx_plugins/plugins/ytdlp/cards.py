import json


# Playlist links can target saved tracks from other extractors, including
# extensionless responses identified only by the recorded MIME type.
player_filetypes = ("audio", "video")


def read_info(data, url):
    return json.loads(data)


snapshot_preview_metadata = {"ytdlp/*.info.json": read_info}
