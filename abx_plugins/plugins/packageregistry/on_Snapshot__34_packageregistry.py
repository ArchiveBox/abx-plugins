#!/usr/bin/env -S abxpkg run --script python3
# /// script
# requires-python = ">=3.12"
# ///
"""Download the selected release from a public package registry."""

import base64
import hashlib
import json
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from functools import lru_cache
from pathlib import Path

import rich_click as click
from abx_plugins.plugins.base.utils import emit_archive_result_record, load_config

CONFIG = load_config()


@lru_cache(maxsize=1)
def docker_pull_token(name, timeout):
    query = urllib.parse.urlencode(
        {"service": "registry.docker.io", "scope": f"repository:{name}:pull"},
    )
    return json_url("https://auth.docker.io/token?" + query, timeout)["token"]


def request(url, timeout):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "ArchiveBox-PackageRegistry/1.0 (https://archivebox.io)",
            "Accept": "*/*",
        },
    )
    if req.host == "registry-1.docker.io":
        name = "/".join(req.selector.split("/")[2:4])
        # The registry redirects blob downloads to a CDN. Never forward
        # the anonymous pull token there or store it in the saved metadata.
        req.add_unredirected_header(
            "Authorization",
            "Bearer " + docker_pull_token(name, timeout),
        )
        req.add_header(
            "Accept",
            "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json",
        )
    return urllib.request.urlopen(req, timeout=timeout)


def json_url(url, timeout):
    with request(url, timeout) as response:
        return json.load(response)


def identify(url):
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower().removeprefix("www.")
    parts = [urllib.parse.unquote(part) for part in parsed.path.split("/") if part]
    if host == "pypi.org" and len(parts) in (2, 3) and parts[0] == "project":
        return "pypi", parts[1], parts[2] if len(parts) == 3 else None
    if host == "npmjs.com" and len(parts) >= 2 and parts[0] == "package":
        name_end = 3 if parts[1].startswith("@") else 2
        if (
            len(parts) < name_end
            or len(parts) not in (name_end, name_end + 2)
            or (len(parts) > name_end and parts[name_end] != "v")
        ):
            return None
        return (
            "npm",
            "/".join(parts[1:name_end]),
            parts[name_end + 1] if len(parts) > name_end else None,
        )
    if host == "crates.io" and len(parts) in (2, 3) and parts[0] == "crates":
        return "crates", parts[1], parts[2] if len(parts) == 3 else None
    if (
        host == "rubygems.org"
        and len(parts) in (2, 4)
        and parts[0] == "gems"
        and (len(parts) == 2 or parts[2] == "versions")
    ):
        return "rubygems", parts[1], parts[3] if len(parts) == 4 else None
    if host == "pkg.go.dev" and parts and "." in parts[0]:
        module, _, tag = "/".join(parts).partition("@")
        return "go", module, tag.split("/")[0] or None
    if host == "nuget.org" and len(parts) in (2, 3) and parts[0] == "packages":
        return "nuget", parts[1], parts[2] if len(parts) == 3 else None
    if (
        host in ("central.sonatype.com", "mvnrepository.com")
        and len(parts) in (3, 4)
        and parts[0] == "artifact"
    ):
        return "maven", "/".join(parts[1:3]), parts[3] if len(parts) == 4 else None
    if host == "packagist.org" and len(parts) == 3 and parts[0] == "packages":
        return "packagist", "/".join(parts[1:]), parsed.fragment or None
    if host == "cocoapods.org" and len(parts) == 2 and parts[0] == "pods":
        return "cocoapods", parts[1], None
    if (
        host == "pub.dev"
        and len(parts) in (2, 4)
        and parts[0] == "packages"
        and (len(parts) == 2 or parts[2] == "versions")
    ):
        return "pub", parts[1], parts[3] if len(parts) == 4 else None
    if host == "metacpan.org":
        if len(parts) == 2 and parts[0] == "dist":
            return "metacpan", parts[1], None
        if len(parts) == 3 and parts[0] == "release":
            return "metacpan", "/".join(parts[1:]), None
    if host in ("cran.r-project.org", "cloud.r-project.org"):
        if (
            len(parts) in (3, 4)
            and parts[:2] == ["web", "packages"]
            and (len(parts) == 3 or parts[3] == "index.html")
        ):
            return "cran", parts[2], None
        if len(parts) == 1 and parts[0].startswith("package="):
            return "cran", parts[0][8:], None
        if not parts and "package" in urllib.parse.parse_qs(parsed.query):
            return "cran", urllib.parse.parse_qs(parsed.query)["package"][0], None
        if parts[:2] == ["src", "contrib"] and (
            match := re.fullmatch(r"([\w.]+)_([\w.-]+)\.tar\.gz", parts[-1])
        ):
            return "cran", match[1], match[2]
    if host == "hex.pm" and len(parts) in (2, 3) and parts[0] == "packages":
        return "hex", parts[1], parts[2] if len(parts) == 3 else None
    if (
        host == "clojars.org"
        and parts
        and parts[0] not in ("search", "groups", "users", "login", "register", "api")
    ):
        if len(parts) in (3, 4) and parts[-2] == "versions":
            return "clojars", "/".join(parts[:-2]), parts[-1]
        if len(parts) in (1, 2):
            return "clojars", "/".join(parts), None
    if host == "hub.docker.com" and len(parts) >= 2:
        # Both official and namespaced image pages link to /layers/.../images/<digest>.
        if len(parts) == 6 and parts[0] == "layers" and parts[4] == "images":
            return "dockerhub", "/".join(parts[1:3]), parts[3]
        if parts[0] == "_":
            parts = ["r", "library", *parts[1:]]
        if (
            parts[0] == "r"
            and len(parts) >= 3
            and (
                len(parts) == 3
                or parts[3:] in (["tags"], ["overview"])
                or (len(parts) >= 6 and parts[3] == "tags" and parts[5] == "images")
            )
        ):
            name, _, tag = parts[2].partition(":")
            return (
                "dockerhub",
                parts[1] + "/" + name,
                parts[4] if len(parts) >= 6 else tag or "latest",
            )
    return None


def read_url(url, timeout):
    with request(url, timeout) as response:
        return response.read()


def github_zip(repository, ref):
    # Registry records can contain arbitrary source URLs. Resolve only a
    # recognized GitHub repository and never execute a package manager.
    match = re.fullmatch(
        r"https://github\.com/([\w.-]+/[\w.-]+)",
        repository,
    )
    if not match or not ref:
        raise ValueError("Missing GitHub distribution or revision")
    return f"https://codeload.github.com/{match[1].removesuffix('.git')}/zip/{urllib.parse.quote(ref, safe='')}"


def docker_image(name, tag, timeout, image_digest):
    # Use Hub's platform digests so a tag change cannot mix manifests and blobs.
    hub = json_url(f"https://hub.docker.com/v2/repositories/{name}/tags/{tag}", timeout)
    if image_digest:
        image = next(
            (img for img in hub["images"] if img["digest"] == image_digest),
            None,
        )
    else:
        image = next(
            (
                img
                for img in hub["images"]
                if img.get("os") == "linux" and img.get("architecture") == "amd64"
            ),
            None,
        )
    if not image:
        return "", hub, []
    base = f"https://registry-1.docker.io/v2/{name}"
    digest = image["digest"]
    if not re.fullmatch("sha256:[a-f0-9]{64}", digest):
        raise ValueError("Invalid image digest")
    content = read_url(f"{base}/manifests/{digest}", timeout)
    if hashlib.sha256(content).hexdigest() != digest[7:]:
        raise ValueError("Image manifest checksum mismatch")
    manifest = json.loads(content)
    files = []
    seen = set()
    for blob in [manifest["config"], *manifest["layers"]]:
        digest = blob["digest"]
        if not re.fullmatch("sha256:[a-f0-9]{64}", digest):
            raise ValueError("Invalid blob digest")
        if digest in seen:
            continue
        seen.add(digest)
        media = blob["mediaType"]
        suffix = (
            ".json"
            if "config" in media
            else ".tar.gz"
            if "gzip" in media
            else ".tar.zst"
            if "zstd" in media
            else ".tar"
        )
        files.append((f"{base}/blobs/{digest}", digest[7:] + suffix, digest[7:], None))
    return (
        f"{image['os']}/{image['architecture']}",
        {"tag": hub, "manifest": manifest},
        files,
    )


def gather(registry, name, version, timeout, source_url):
    qname = urllib.parse.quote(name, safe="")
    readme = ""
    raw = {}
    files = []
    if registry == "pypi":
        url = (
            f"https://pypi.org/pypi/{qname}/"
            + (urllib.parse.quote(version, safe="") + "/" if version else "")
            + "json"
        )
        raw = json_url(url, timeout)
        info = raw["info"]
        version = info["version"]
        description = info.get("summary") or ""
        readme = info.get("description") or ""
        for item in raw.get("urls", []):
            files.append(
                (
                    item["url"],
                    item["filename"],
                    item.get("digests", {}).get("sha256"),
                    None,
                ),
            )
    elif registry == "npm":
        raw = json_url(f"https://registry.npmjs.org/{qname}", timeout)
        version = version or raw["dist-tags"]["latest"]
        info = raw["versions"][version]
        description = info.get("description") or ""
        readme = raw.get("readme") or ""
        dist = info["dist"]
        files.append(
            (
                dist["tarball"],
                f"{name.split('/')[-1]}-{version}.tgz",
                dist.get("shasum"),
                dist.get("integrity"),
            ),
        )
    elif registry == "crates":
        raw = json_url(f"https://crates.io/api/v1/crates/{qname}", timeout)
        version = (
            version or raw["crate"]["max_stable_version"] or raw["crate"]["max_version"]
        )
        info = next(item for item in raw["versions"] if item["num"] == version)
        description = raw["crate"].get("description") or ""
        readme = ""
        files.append(
            (
                f"https://crates.io/api/v1/crates/{qname}/{urllib.parse.quote(version, safe='')}/download",
                f"{name}-{version}.crate",
                info.get("checksum"),
                None,
            ),
        )
    elif registry == "go":
        # The module proxy encodes uppercase letters for case-insensitive filesystems.
        module = re.sub("[A-Z]", lambda m: "!" + m[0].lower(), name)
        base = f"https://proxy.golang.org/{module}"
        raw = json_url(
            f"{base}/@v/{version}.info" if version else f"{base}/@latest",
            timeout,
        )
        version = raw["Version"]
        description = raw.get("Origin", {}).get("URL", "")
        for ext in ("mod", "zip"):
            files.append(
                (
                    f"{base}/@v/{version}.{ext}",
                    f"{name.split('/')[-1]}-{version}.{ext}",
                    None,
                    None,
                ),
            )
    elif registry == "nuget":
        package = name.lower()
        base = f"https://api.nuget.org/v3-flatcontainer/{package}"
        if not version:
            versions = json_url(f"{base}/index.json", timeout)["versions"]
            version = next(
                (v for v in reversed(versions) if "-" not in v),
                versions[-1],
            )
        base += f"/{version.lower()}/{package}"
        xml = read_url(base + ".nuspec", timeout)
        description = ET.fromstring(xml).findtext(".//{*}description", "")
        raw = {"nuspec": xml.decode("utf-8-sig")}
        filename = f"{package}.{version.lower()}.nupkg"
        files.append((f"{base}.{version.lower()}.nupkg", filename, None, None))
    elif registry in ("maven", "clojars"):
        if registry == "maven":
            group, artifact = name.split("/")
            base = f"https://repo.maven.apache.org/maven2/{group.replace('.', '/')}/{artifact}"
            if not version:
                meta = ET.fromstring(read_url(base + "/maven-metadata.xml", timeout))
                version = meta.findtext("versioning/release") or meta.findtext(
                    "versioning/latest",
                )
        else:
            raw = json_url(f"https://clojars.org/api/artifacts/{name}", timeout)
            group, artifact = raw["group_name"], raw["jar_name"]
            version = version or raw["latest_release"] or raw["latest_version"]
            base = f"https://repo.clojars.org/{group.replace('.', '/')}/{artifact}"
        filename = f"{artifact}-{version}"
        prefix = f"{base}/{version}/{filename}"
        pom = read_url(prefix + ".pom", timeout)
        doc = ET.fromstring(pom)
        raw["pom"] = pom.decode("utf-8-sig")
        description = doc.findtext("{*}description") or raw.get("description", "")
        packaging = doc.findtext("{*}packaging", "jar")
        ext = packaging if packaging in ("pom", "aar", "war", "ear", "zip") else "jar"
        url = prefix + "." + ext
        checksum = read_url(url + ".sha1", timeout).decode().split()[0]
        files.append((url, filename + "." + ext, checksum, None))
    elif registry == "packagist":
        raw = json_url(f"https://packagist.org/packages/{name}.json", timeout)
        versions = raw["package"]["versions"]
        if not version:
            stable = [v for v in versions if re.fullmatch(r"v?\d+(?:\.\d+)*", v)]
            version = max(
                stable,
                key=lambda v: tuple(map(int, v.lstrip("v").split("."))),
                default=next(iter(versions)),
            )
        if version not in versions and "v" + version in versions:
            version = "v" + version
        release = versions[version]
        description = release.get("description", "")
        dist = release.get("dist")
        if dist:
            url = dist["url"]
            if re.fullmatch(
                r"https://api\.github\.com/repos/[\w.-]+/[\w.-]+/zipball/[a-fA-F0-9]+",
                url,
            ):
                files.append(
                    (
                        url,
                        f"{name.split('/')[-1]}-{version}.zip",
                        dist.get("shasum") or None,
                        None,
                    ),
                )
    elif registry == "cocoapods":
        raw = json_url(
            f"https://trunk.cocoapods.org/api/v1/pods/{qname}/specs/latest",
            timeout,
        )
        version = raw["version"]
        description = raw.get("summary", "")
        source = raw["source"]
        if source.get("git"):
            url = github_zip(source["git"], source.get("commit") or source.get("tag"))
            files.append((url, f"{name}-{version}.zip", None, None))
    elif registry == "pub":
        base = f"https://pub.dev/api/packages/{qname}"
        raw = json_url(f"{base}/versions/{version}" if version else base, timeout)
        release = raw.get("latest", raw)
        version = release["version"]
        description = release["pubspec"].get("description", "")
        files.append(
            (
                f"https://pub.dev/api/archives/{qname}-{version}.tar.gz",
                f"{name}-{version}.tar.gz",
                release["archive_sha256"],
                None,
            ),
        )
    elif registry == "metacpan":
        raw = json_url(f"https://fastapi.metacpan.org/v1/release/{name}", timeout)
        release = raw.get("release", raw)
        version = release["version"]
        description = release.get("abstract", "")
        url = release["download_url"]
        if not url.startswith("https://cpan.metacpan.org/"):
            raise ValueError("Invalid CPAN release URL")
        files.append((url, release["archive"], release["checksum_sha256"], None))
    elif registry == "cran":
        base = f"https://crandb.r-pkg.org/{qname}"
        if version:
            history = json_url(base + "/all", timeout)
            raw = history["versions"][version]
            archived = history["latest"] != version
        else:
            raw = json_url(base, timeout)
            archived = False
        version = raw["Version"]
        description = raw.get("Title", "")
        filename = f"{name}_{version}.tar.gz"
        folder = f"Archive/{qname}/" if archived else ""
        files.append(
            (
                f"https://cran.r-project.org/src/contrib/{folder}{filename}",
                filename,
                raw.get("MD5sum"),
                None,
            ),
        )
    elif registry == "hex":
        base = f"https://hex.pm/api/packages/{qname}"
        raw = json_url(base, timeout)
        version = version or raw["latest_stable_version"] or raw["latest_version"]
        release = json_url(f"{base}/releases/{version}", timeout)
        description = raw["meta"].get("description", "")
        raw = {"package": raw, "release": release}
        filename = f"{name}-{version}.tar"
        files.append(
            (
                f"https://repo.hex.pm/tarballs/{filename}",
                filename,
                release["checksum"],
                None,
            ),
        )
    elif registry == "dockerhub":
        match = re.search(
            r"/images/(sha256[:-][a-f0-9]{64})/?$",
            urllib.parse.unquote(urllib.parse.urlsplit(source_url).path),
        )
        digest = match[1].replace("sha256-", "sha256:") if match else None
        description, raw, files = docker_image(name, version, timeout, digest)
    else:
        raw = json_url(f"https://rubygems.org/api/v1/gems/{qname}.json", timeout)
        version = version or raw["version"]
        info = json_url(
            f"https://rubygems.org/api/v2/rubygems/{qname}/versions/{urllib.parse.quote(version, safe='')}.json",
            timeout,
        )
        raw = {"gem": raw, "version": info}
        description = info.get("info") or ""
        readme = ""
        files.append(
            (
                f"https://rubygems.org/downloads/{qname}-{urllib.parse.quote(version, safe='')}.gem",
                f"{name}-{version}.gem",
                info.get("sha"),
                None,
            ),
        )
    return version, description, readme, raw, files


def download(url, filename, checksum, integrity, directory, timeout, remaining):
    if Path(filename).name != filename or filename in (
        "",
        ".",
        "..",
        "metadata.json",
        "registry.json",
    ):
        raise ValueError("Invalid distribution filename")
    algorithm = (
        {32: "md5", 40: "sha1", 64: "sha256"}[len(checksum)] if checksum else "sha256"
    )
    digest = hashlib.new(algorithm, usedforsecurity=False)
    sri = None
    if integrity:
        candidates = [part.split("-", 1) for part in integrity.split() if "-" in part]
        for algorithm, value in candidates:
            if algorithm in ("sha512", "sha384", "sha256"):
                sri = (hashlib.new(algorithm), value)
                break
    size = 0
    with request(url, timeout) as response, (directory / filename).open("wb") as out:
        while chunk := response.read(1024 * 1024):
            size += len(chunk)
            if size > remaining:
                raise ValueError(
                    "Distribution downloads exceed PACKAGEREGISTRY_MAX_BYTES",
                )
            digest.update(chunk)
            if sri:
                sri[0].update(chunk)
            out.write(chunk)
    if checksum and digest.hexdigest().lower() != checksum.lower():
        raise ValueError(f"Checksum mismatch for {filename}")
    if sri and base64.b64encode(sri[0].digest()).decode() != sri[1]:
        raise ValueError(f"Integrity mismatch for {filename}")
    return size


@click.command(
    context_settings={"ignore_unknown_options": True, "allow_extra_args": True},
)
@click.option("--url", required=True)
def main(url):
    if not CONFIG.PACKAGEREGISTRY_ENABLED:
        emit_archive_result_record("skipped", "PACKAGEREGISTRY_ENABLED=False")
        return
    target = identify(url)
    if not target:
        emit_archive_result_record("noresults", "Not a supported package registry URL")
        return
    output = Path(CONFIG.SNAP_DIR or ".").resolve() / "packageregistry"
    output.mkdir(parents=True, exist_ok=True)
    try:
        registry, name, requested_version = target
        if (
            any(part in ("", ".", "..") for part in name.split("/"))
            or requested_version in (".", "..")
            or not re.fullmatch(r"[A-Za-z0-9@._+/-]+", name)
            or (
                requested_version
                and not re.fullmatch(r"[A-Za-z0-9._+-]+", requested_version)
            )
        ):
            raise ValueError("Invalid package name or version")
        version, description, readme, raw, files = gather(
            registry,
            name,
            requested_version,
            int(CONFIG.PACKAGEREGISTRY_TIMEOUT),
            url,
        )
        if registry == "metacpan":
            name = raw.get("release", raw)["distribution"]
        if not files:
            emit_archive_result_record(
                "noresults",
                "No distributions available for release",
            )
            return
        with tempfile.TemporaryDirectory(prefix=".capture-", dir=output) as temporary:
            stage = Path(temporary)
            remaining = int(CONFIG.PACKAGEREGISTRY_MAX_BYTES)
            captured = []
            for file_url, filename, checksum, integrity in files:
                size = download(
                    file_url,
                    filename,
                    checksum,
                    integrity,
                    stage,
                    int(CONFIG.PACKAGEREGISTRY_TIMEOUT),
                    remaining,
                )
                remaining -= size
                captured.append(
                    {
                        "filename": filename,
                        "url": file_url,
                        "size": size,
                        "checksum": checksum,
                        "integrity": integrity,
                    },
                )
            manifest = {
                "registry": registry,
                "name": name,
                "version": version,
                "source_url": url,
                "description": description,
                "readme": readme,
                "files": captured,
            }
            (stage / "registry.json").write_text(
                json.dumps(raw, ensure_ascii=False, indent=2) + "\n",
            )
            (stage / "metadata.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            )
            # Retire only files listed by the old release. Other outputs and
            # logs in the plugin directory belong to the runner.
            previous = set()
            manifest_path = output / "metadata.json"
            if manifest_path.is_file():
                try:
                    old = json.loads(manifest_path.read_bytes())
                    previous = {
                        item["filename"]
                        for item in old["files"]
                        if isinstance(item["filename"], str)
                        and Path(item["filename"]).name == item["filename"]
                    }
                except (ValueError, TypeError, KeyError):
                    pass
            for path in stage.iterdir():
                if path.name != manifest_path.name:
                    path.replace(output / path.name)
            (stage / manifest_path.name).replace(manifest_path)
            for obsolete in (
                previous
                - {item["filename"] for item in captured}
                - {"metadata.json", "registry.json"}
            ):
                (output / obsolete).unlink(missing_ok=True)
        emit_archive_result_record("succeeded", "packageregistry/metadata.json")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            emit_archive_result_record("noresults", "Package or release not found")
            return
        print(f"Package registry request failed: {exc}", file=sys.stderr)
        emit_archive_result_record("failed", str(exc))
        raise SystemExit(1)
    except Exception as exc:
        print(f"Package registry capture failed: {exc}", file=sys.stderr)
        emit_archive_result_record("failed", str(exc))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
