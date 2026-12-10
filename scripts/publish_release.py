"""Publish a tested archive from an explicitly selected release branch."""

import json
import os
import re
import subprocess
from pathlib import Path
from zipfile import ZipFile


def release_flags(branch, version, confirmed_version):
    if version != confirmed_version:
        raise ValueError("The requested version must match the integration manifest.")
    stable = r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    if branch == "beta" and re.fullmatch(stable + r"b[1-9][0-9]*", version):
        return ["--prerelease", "--latest=false"]
    if branch == "latest" and re.fullmatch(stable, version):
        return ["--latest"]
    raise ValueError("Use X.Y.ZbN on beta or a confirmed X.Y.Z on latest.")


def main():
    branch = os.environ["GITHUB_REF_NAME"]
    sha = os.environ["GITHUB_SHA"]
    repo = os.environ["GH_REPO"]
    archive = Path("dist/aosmith_ble.zip")
    manifest = "custom_components/aosmith_ble/manifest.json"
    version = json.loads(Path(manifest).read_text())["version"]
    flags = release_flags(branch, version, os.environ["CONFIRMED_VERSION"])
    with ZipFile(archive) as artifact:
        if artifact.read(manifest) != Path(manifest).read_bytes() or artifact.testzip():
            raise ValueError("The tested archive must match this commit.")
    head = subprocess.check_output(
        ["gh", "api", f"repos/{repo}/branches/{branch}", "--jq", ".commit.sha"], text=True
    ).strip()
    if head != sha:
        raise ValueError("The branch moved after testing. Run the workflow on its new head.")
    tag = f"v{version}"
    refs = json.loads(subprocess.check_output(["gh", "api", f"repos/{repo}/git/matching-refs/tags/{tag}"]))
    if any(ref["ref"] == f"refs/tags/{tag}" for ref in refs):
        raise ValueError(f"{tag} already exists. Use a new version.")
    if branch == "latest":
        current = subprocess.check_output(
            ["gh", "api", f"repos/{repo}/releases/latest", "--jq", ".tag_name"], text=True
        ).strip()
        if tuple(map(int, version.split("."))) <= tuple(map(int, current.removeprefix("v").split("."))):
            raise ValueError(f"The confirmed release must be newer than {current}.")
    subprocess.run(
        [
            "gh",
            "release",
            "create",
            tag,
            str(archive),
            "--target",
            sha,
            "--title",
            f"AO Smith Local BLE {version}",
            "--notes-file",
            "RELEASE_NOTES.md",
            *flags,
        ],
        check=True,
    )


if __name__ == "__main__":
    main()
