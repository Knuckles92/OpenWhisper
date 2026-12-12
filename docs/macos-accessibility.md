# macOS installer auto-paste

Auto-paste sends Cmd+V from the running OpenWhisper process. It requires
Accessibility permission for that installed copy. Microphone, Input Monitoring,
and Screen & System Audio Recording are separate permissions; granting them
does not authorize auto-paste.

## User recovery

1. Check that automatic paste is on in OpenWhisper. Choose **Enable Accessibility**
   in Guided setup or **Settings → Home → Set up auto-paste…**. The signing
   notice also offers setup when automatic paste is on and access is missing.
2. Open Accessibility Settings and turn on OpenWhisper. Check the app path shown
   in setup if multiple copies are installed.
3. Return to OpenWhisper. Setup checks the running process every second and
   reports when access is enabled.
4. An enabled switch can belong to an older build. If OpenWhisper still
   reports no access, expand
   **Already enabled or missing from the list?** and choose
   **Repair old Accessibility entry…**. This resets only Accessibility for
   OpenWhisper’s bundle identifier, which can cover multiple installations.
   If repair fails, follow the manual removal steps in setup.
5. Turn on OpenWhisper in **System Settings → Privacy & Security → Accessibility**.
   If the row disappeared, click **+**, authenticate if asked, select the app
   shown in setup (usually `/Applications/OpenWhisper.app`) and click **Open**.
   Check that the switch is on.

   With multiple copies, use **Copy App Path** after repair to put the running
   app’s path on the clipboard. In the file picker, press **Shift–Command–G**,
   paste with **Command–V** and press **Return** to select that exact copy.
   Quit and reopen the installed app if macOS still does not detect access.

6. Try dictating into a blank TextEdit document. A transcript in the Guided
   setup test box confirms dictation. The box can fill itself even when
   macOS blocks automatic paste into other apps.

![OpenWhisper shows the running app path and how to add it after repair](screenshots/macos-repair-after.png)

Opening Settings never resets permissions. Repair is explicit, unavailable
while access is working, and runs at most once successfully per setup window.
Development launches must not reset Python.app's shared entry. Clipboard paste
remains available while access is missing.

Home checks permission while visible, so its warning and setup link update
after access is granted or revoked without reopening Settings. This check only
reads Accessibility status; it does not refresh devices or models.

## Signed releases

Starting with 2.9.11, both Mac editions use Developer ID signing and Apple
notarization. macOS may ask again when you replace a previous ad-hoc build.
Keep your existing permissions if everything works. Later updates with a
compatible signing identity should retain your choices.

If the microphone test fails or stays silent, use **Open Microphone Settings**
to check **System Settings → Privacy & Security → Microphone**. Check the input
device and mute switch too. Test again before moving on.

### Earlier ad-hoc builds

The installed copy inspected on November 15, 2026 was ad-hoc signed, with no Team
Identifier and a designated requirement consisting of a specific code hash.
Its Accessibility switch was off and OpenWhisper reported no access. This
confirms the immediate permission problem; it does not establish why the switch
became off.

After the user approved the macOS authentication prompt, the installed setup
dialog detected access without restarting. Home retained its old warning;
the source fix adds a lightweight permission refresh to that page.

The user confirmed that the physical Control+Option+R recording test pasted
successfully after the installed app was relaunched. Computer-use simulated
shortcuts did not trigger the Carbon hotkey; earlier button-driven tests
transcribed the generated sample and reported a paste, but insertion into the
tool's TextEdit window was not observed. The successful physical check is
user-confirmed, not independently observed through the tool. This does not
establish that relaunch was necessary. Update-to-update permission continuity
has not been tested in this session.

Ad-hoc signing also explains why permission may need granting again after an
update: its designated requirement identifies one build. Apple explains how
compatible designated requirements preserve access to privacy-protected
resources in [TN3127](https://developer.apple.com/documentation/technotes/tn3127-inside-code-signing-requirements/).

### Maintaining the signing identity

For distributed releases, use the existing Developer ID signing path in
`scripts/build_installer_macos.sh` and `.github/workflows/build-installers.yml`:
configure `OPENWHISPER_MACOS_CODESIGN_IDENTITY` and the corresponding notary
credentials. Keep the bundle identifier `tech.fiorilabs.openwhisper` and the
Developer ID team consistent between versions. Notarization supports trusted
distribution; compatible signing identity is what matters for permission
continuity. Moving from ad-hoc to Developer ID can itself require a new grant.
Do not weaken the designated requirement to a bundle identifier alone.

### Configure GitHub Actions for direct DMG distribution

Use a [Developer ID Application certificate](https://developer.apple.com/help/account/certificates/create-developer-id-certificates)
for the app and disk image. Keep the private key that created the certificate
request. Export it with the issued certificate in a password-protected PKCS#12
file. For notarization, use a dedicated [App Store Connect team API key](https://developer.apple.com/help/app-store-connect/get-started/app-store-connect-api/)
with the Developer role. Download the private key when Apple offers it and
back it up securely outside the checkout.

Create the `macos-signing` GitHub environment **before** adding credentials.
Restrict it to the branch `main`, require a trusted reviewer and disable
administrator bypass. A sole maintainer must allow self-review to approve
their own dispatches. Store the five secrets only in that environment.

| Environment secret | Value |
| --- | --- |
| `MACOS_CERTIFICATE_P12` | Single-line base64 of the complete PKCS#12 file |
| `MACOS_CERTIFICATE_PASSWORD` | Password used for the export |
| `MACOS_NOTARY_KEY_P8` | Single-line base64 of the complete downloaded .p8 file |
| `MACOS_NOTARY_KEY_ID` | Team key's Key ID |
| `MACOS_NOTARY_ISSUER` | App Store Connect Issuer ID (UUID) |

Dispatch **Build native installers** from `main`. Leave the tag blank for a
test. A release tag must point to the exact main commit at dispatch. The
workflow freezes and tests both apps on a runner without signing credentials.
Before approving the environment, check the job's commit and review changes to
the workflow, signing scripts, entitlements and dependencies. Any workflow on
an allowed ref can request this environment, so decline unexpected requests.

The signing runner checks the identity and calls `notarytool history`, signs
nested binaries and then each app, and notarizes and staples both apps and
DMGs. It never launches the frozen apps. A fresh runner checks Gatekeeper
and tests the installed apps. The separate release qualification workflow
controls draft uploads.

After configuring credentials, set the repository's Actions variable
`MACOS_REQUIRE_SIGNING` to `true`. With that variable set, missing credentials
also fail the build, so a later configuration change cannot accidentally
replace a signed release with an ad-hoc build. With no credentials and no
requirement, preview builds remain available and emit an explicit warning
about permission loss across updates.

## Validation

On macOS 26.7.3, the notarized 2.9.11 app reported no access despite an
enabled switch. A live dictation left a blank TextEdit document empty.
Repair removed the row and requesting access again did not repopulate it.
Adding the installed bundle with **+** restored access without a restart.
TextEdit received the next dictation and a different dictation in a fresh
document after relaunch. The old entry’s build could not be identified.
This test used the released app and does not establish permission continuity
between two Developer ID releases.

Automated coverage: `tests/test_accessibility_setup.py` checks permission polling,
startup recovery, opening Settings without a reset, explicit repair, successful
repair running once, failed repair remaining retryable, and preserving working
access. It also checks wrapped guidance layout with a long development path.
`tests/test_settings_unified.py` checks that Home updates after access changes
and stops polling when hidden.

For release qualification, test the actual installed bundle:

1. With Accessibility off, dictate into a disposable text document. Confirm a
   clipboard fallback and no claim that auto-paste succeeded.
2. Enable access through setup and confirm it detects the change.
3. Dictate with the text document focused. Confirm the transcript appears there.
4. Quit and relaunch; repeat the paste check.
5. Update between two builds signed with the same Developer ID team. Repeat
   without re-granting permission. Separately exercise ad-hoc update recovery.

Permission status alone is not an end-to-end paste test. Record actual text
insertion separately from the permission check.
