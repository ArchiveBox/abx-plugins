MEDIA_FOLDER = {"name": "🎵 Music", "position": 2, "rules": {"viewer": "musiclist"}}


def music_results(results, role_names):
    return results.filter(status="succeeded", plugin="ytdlp")


def is_music(path, filetypes):
    # Use the installed Podcasts classifier on each file, including mixed
    # playlists. Music can also be installed without the Podcasts viewer.
    if podcast := filetypes.get("podcast"):
        return ~podcast["match"](path, filetypes)


# Test the audio bytes alone. The snapshot can include a large video.
FILETYPES = {
    "music": {
        "filter": music_results,
        "kind": "audio",
        "exclude_mimetype": "text/%",
        "match": is_music,
        "size_gt": 150_000,
    },
}
