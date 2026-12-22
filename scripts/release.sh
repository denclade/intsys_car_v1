#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Dennis Burgermeister
# SPDX-License-Identifier: GPL-3.0-or-later

# Releases of this repository. The same file in every intsys repository; what
# differs is in scripts/release.conf.
#
#   scripts/release.sh prepare <patch|minor|major|X.Y.Z> [--dry-run]
#       set the version, run the checks, commit, tag v<version>; pushes nothing
#   scripts/release.sh check
#       the checks that run before every tag
#   scripts/release.sh verify <tag>
#       the tag matches the version and sits on the checked-out commit
#   scripts/release.sh publish <tag> [file...]
#       attach the files and their SHA256SUMS to the Forgejo release
#
# check, verify and publish run in .forgejo/workflows/release.yml. publish is
# repeatable: a complete release stays as it is, after a broken upload all
# files are replaced. It needs FORGEJO_TOKEN, FORGEJO_API, FORGEJO_REPOSITORY.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

die() {
    echo "release: $*" >&2
    exit 1
}

# APP            name in commits, tags and releases
# BRANCH         releases are tagged here
# VERSION_FILE   the only place that names the version
# VERSION_LINE   extended regular expression of its line, three groups:
#                before, version, after
# SYNC           optional command that carries the version into a lock file
# SYNC_FILE      that lock file
# CHECK          command that must pass before the tag
SYNC=""
SYNC_FILE=""
# shellcheck source=/dev/null
source scripts/release.conf

current_version() {
    local version
    version="$(sed -nE "s/$VERSION_LINE/\\2/p" "$VERSION_FILE" | head -n1)"
    [[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "no version X.Y.Z in $VERSION_FILE"
    echo "$version"
}

# next_version REQUESTED CURRENT: patch, minor and major count up from CURRENT.
next_version() {
    local major minor patch
    IFS=. read -r major minor patch <<<"$2"
    case "$1" in
        major) echo "$((major + 1)).0.0" ;;
        minor) echo "$major.$((minor + 1)).0" ;;
        patch) echo "$major.$minor.$((patch + 1))" ;;
        *) echo "${1#v}" ;;
    esac
}

last_tag() {
    git describe --tags --abbrev=0 --match 'v[0-9]*' "${1:-HEAD}" 2>/dev/null || true
}

# The remote whose push starts the workflow is the one on git.dencla.de; its name differs.
release_remote() {
    git remote -v | awk '$3 == "(push)" && $2 ~ /git\.dencla\.de/ { if ($2 ~ /^ssh/) { print $1; found = 1; exit } if (!https) https = $1 }
        END { if (!found && https) print https }'
}

prepare() {
    local dry_run=0 current version tag last remote
    if [[ ${2:-} == --dry-run ]]; then
        dry_run=1
        set -- "$1"
    fi
    [[ $# -eq 1 ]] || die "give the version, as in: mise run release:prepare patch (or minor, major, X.Y.Z; --dry-run after it only shows the release)"
    current="$(current_version)"
    version="$(next_version "$1" "$current")"
    tag="v$version"
    [[ $version =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || die "'$1' is neither patch, minor, major nor X.Y.Z"
    # The current version may still be released if it has no tag yet.
    [[ $(printf '%s\n' "$current" "$version" | sort -V | tail -n1) == "$version" ]] || die "$version is lower than $current"
    if git rev-parse -q --verify "refs/tags/$tag" >/dev/null; then die "the tag $tag exists already"; fi

    if [[ $dry_run == 1 ]]; then
        echo "$current -> $version ($tag)"
        last="$(last_tag)"
        if [[ -n $last ]]; then git log --no-merges --format='- %s' "$last..HEAD"; else echo "(first tag)"; fi
        return
    fi

    [[ $(git branch --show-current) == "$BRANCH" ]] || die "releases are tagged on $BRANCH; switch to it first"
    [[ -z $(git status --porcelain --ignore-submodules=none) ]] || die "the working tree is not clean; commit or stash first"
    if git submodule status --recursive | grep -qv '^ '; then
        die "a submodule is missing or not at its recorded commit; run 'git submodule update --init --recursive'"
    fi
    if [[ $current != "$version" ]]; then
        sed -i -E "0,/$VERSION_LINE/s//\\1$version\\3/" "$VERSION_FILE"
        if [[ -n $SYNC ]] && ! bash -c "$SYNC"; then
            git checkout -q -- "$VERSION_FILE" "$SYNC_FILE"
            die "'$SYNC' failed; the version is unchanged"
        fi
    fi
    check || die "the checks failed; the version change is left uncommitted to look at"
    if [[ -n $(git status --porcelain) ]]; then
        # shellcheck disable=SC2086  # empty without a lock file
        git add -- "$VERSION_FILE" $SYNC_FILE
        git commit -q -m "(c) Version $version"
    fi
    [[ -z $(git status --porcelain) ]] || die "the checks changed files; the version is committed but not tagged, see git status"
    git tag -a "$tag" -m "$APP $version"

    remote="$(release_remote)"
    echo "Tagged $(git rev-parse --short HEAD) as $tag. This push starts the release workflow:"
    echo "  git push ${remote:-dencla} $BRANCH $tag"
    [[ -n $remote ]] || echo "No remote on git.dencla.de yet: git remote add dencla ssh://git.dencla.de/intsys/$APP.git"
}

check() {
    bash -c "$CHECK"
}

verify() {
    [[ $# -eq 1 ]] || die "usage: $0 verify <tag>"
    local version
    version="$(current_version)"
    [[ $1 == "v$version" ]] || die "the tag $1 does not match the version $version in $VERSION_FILE; tag with: mise run release:prepare patch"
    git tag --points-at HEAD | grep -Fxq "$1" || die "the tag $1 is not on the checked-out commit"
    echo "ok: $1 matches $VERSION_FILE"
}

publish() {
    [[ $# -ge 1 ]] || die "usage: $0 publish <tag> [file...]"
    local tag="$1" file name last notes="" releases id asset work status
    local -a files=() stale=()
    shift
    [[ $tag =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "'$tag' is no release tag v<X.Y.Z>"
    : "${FORGEJO_TOKEN:?}" "${FORGEJO_API:?}" "${FORGEJO_REPOSITORY:?}"
    for file in "$@"; do [[ -f $file ]] || die "$file is missing"; done

    work="$(mktemp -d)"
    # shellcheck disable=SC2064  # the path is fixed now
    trap "rm -rf -- '$work'" EXIT
    # The token reaches curl through a private file, never through its command line.
    (umask 077 && printf 'Authorization: token %s\n' "$FORGEJO_TOKEN" >"$work/auth")
    # The body lands in $work/body, the HTTP status in $status.
    request() {
        local method="$1" url="$2"
        shift 2
        status="$(curl -sS -H "@$work/auth" -o "$work/body" -w '%{http_code}' -X "$method" "$url" "$@")" \
            || die "$method $url failed: no answer"
    }

    files=("$@")
    if [[ $# -gt 0 ]]; then
        for file in "$@"; do (cd "$(dirname "$file")" && sha256sum "$(basename "$file")"); done >"$work/SHA256SUMS"
        files+=("$work/SHA256SUMS")
    fi

    releases="$FORGEJO_API/repos/$FORGEJO_REPOSITORY/releases"
    request GET "$releases/tags/$tag"
    if [[ $status == 404 ]]; then
        last="$(last_tag "$tag^")"
        [[ -z $last ]] || notes="$(git log --no-merges --format='- %s' "$last..$tag" | grep -v '^- (c) Version ' || true)"
        python3 -c 'import json, sys; print(json.dumps(dict(zip(("tag_name", "name", "body"), sys.argv[1:]))))' \
            "$tag" "$APP ${tag#v}" "$notes" >"$work/release.json"
        request POST "$releases" -H 'Content-Type: application/json' --data "@$work/release.json"
        [[ $status == 201 ]] || die "creating the release $tag failed (HTTP $status): $(cat "$work/body")"
        echo "created release $tag"
    elif [[ $status != 200 ]]; then
        die "looking up the release $tag failed (HTTP $status): $(cat "$work/body")"
    fi
    python3 -c 'import json, sys
release = json.load(open(sys.argv[1]))
print(release["id"])
for asset in release.get("assets") or []: print(asset["id"], asset["name"])' "$work/body" >"$work/present"
    id="$(head -n1 "$work/present")"

    for file in "${files[@]}"; do
        name="${file##*/}"
        asset="$(sed 1d "$work/present" | awk -v name="$name" '{ id = $1; sub(/^[0-9]+ /, "") } $0 == name { print id }')"
        [[ -z $asset ]] || stale+=("$asset")
    done
    if [[ ${#stale[@]} -eq ${#files[@]} ]]; then
        echo "release $tag is complete"
        return
    fi
    for asset in "${stale[@]}"; do
        request DELETE "$releases/$id/assets/$asset"
        [[ $status == 204 ]] || die "removing the incomplete upload failed (HTTP $status)"
    done
    # SHA256SUMS comes last: where it is, everything is.
    for file in "${files[@]}"; do
        name="${file##*/}"
        request POST "$releases/$id/assets?name=$name" -F "attachment=@$file"
        [[ $status == 201 ]] || die "attaching $name failed (HTTP $status): $(cat "$work/body")"
        echo "attached $name"
    done
}

command="${1:-}"
[[ $# -eq 0 ]] || shift
case "$command" in
    prepare | check | verify | publish) "$command" "$@" ;;
    *)
        sed -n '5,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
        [[ $command == -h || $command == --help ]] || exit 2
        ;;
esac
