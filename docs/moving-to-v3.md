# Moving to version 3

Version 3 is a separate application (RustyWhisper) with its own installer and
data folder. Installing it over version 2 would leave a broken mix of both, so
it never arrives as an ordinary update.

## What the app does today

- A release numbered 3.0.0 or higher in this repository has no installable
  files as far as the updater is concerned, whatever they are called. Copies on
  the regular track are told about it and given the link. Copies on the beta
  track pass over it and are offered the newest version 2 release. When nothing
  on the list of recent releases is usable, they check the one marked latest.
  If that is version 3 as well, they report that they are up to date.
- Each update check by an installed copy also reads the move file described
  below. The result is only recorded on the check (`UpdateCheckResult.move_offer`).
  **Nothing is shown or downloaded yet.** The screen that uses it comes in a later
  release.
- A missing, unreachable or invalid move file never affects the update check.

Copies older than the release that added this do not have these protections.
Never publish version 3 here under the `OpenWhisper-…` file names, and never
rename this repository: every version 2 copy only accepts downloads from its
current address.

## The move file

The app reads one fixed address:

```
https://github.com/Knuckles92/OpenWhisper/releases/download/v3-move/move.json
```

That is the asset `move.json` on a release tagged `v3-move`. Publish that
release as a **prerelease**, so GitHub never reports it as the latest release.
Its tag is not a version number, so the beta track ignores it.

```json
{
  "schema_version": 1,
  "version": "3.0.0",
  "repo": "Knuckles92/RustyWhisper",
  "tag": "v3.0.0",
  "audience": "beta",
  "packages": {
    "full": {
      "windows": {"name": "RustyWhisper-Setup-3.0.0.exe", "size": 41377301, "sha256": "<64 lowercase hex digits>"},
      "macos": {"name": "RustyWhisper-3.0.0-macos-arm64.dmg", "size": 50000000, "sha256": "<64 lowercase hex digits>"}
    },
    "client": {}
  }
}
```

| Field | Meaning |
| --- | --- |
| `repo` | Where version 3 is published: `Knuckles92/OpenWhisper` or `Knuckles92/RustyWhisper`. Both are built into the app and anything else is refused. |
| `tag` | The version 3 release's tag. In this repository use one that is not a plain version, such as `rusty-v3.0.0`, so older copies on the beta track pass over it. |
| `audience` | `beta` offers the move only to copies with **Get beta updates** on. `everyone` offers it to all. |
| `packages` | Installers by edition and platform. Leave out a platform to give it only the release page. Linux always gets the page. |

One mistake anywhere makes every copy refuse the whole file. Delete the file to
withdraw the offer.
