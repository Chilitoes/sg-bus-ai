# Publishing SG Bus AI on Google Play

The Play app is a **Trusted Web Activity (TWA)**: a small Android shell that
opens https://alstonshi.com/bus/ full-screen in Chrome. Website updates reach
Play users instantly; you only re-upload when the shell itself changes.

Already done (in the repos):
- `alstonshi.com/bus/privacy.html`: privacy policy
- `alstonshi.com/bus/delete-account.html` + in-app **Account › Delete account**
  (Play requires both for apps with sign-up)
- `alstonshi.com/.well-known/assetlinks.json`: proves you own the site, so the
  app opens without a browser bar. **Has a placeholder fingerprint until step 4.**
- Manifest: id, categories, updated description
- Store text: `listing.md` · App content and Data safety answers: `app-content.md`
- Graphics: `icon-512.png`, `feature-graphic.png`, `screenshots/` (6 × 1080×1920)

## 1. Create the Play developer account (you)
1. https://play.google.com/console/signup, **Personal** account, pay **US$25** once.
2. Verify your identity (government ID) and phone number. This can take a few days.

## 2. Build the Android package with PWABuilder (about 10 minutes)
1. Open https://www.pwabuilder.com, enter `https://alstonshi.com/bus/`, then **Start**.
2. **Package for stores › Android › Generate package**, then **Options**:
   | Field | Value |
   |---|---|
   | Package ID | `com.alstonshi.sgbus` (must match assetlinks.json; can never change) |
   | App name | `SG Bus AI` |
   | Launcher name | `SG Bus` |
   | App version / version code | `1.0.0` / `1` |
   | Host | `alstonshi.com` |
   | Start URL | `/bus/` |
   | Theme / background colour | `#0d0e10` |
   | Display mode | Standalone |
   | Notification delegation | **On** (bus alerts) |
   | Location delegation | **On** (nearby stops) |
   | Google Play billing | Off |
   | Signing key | **Create new** (fill in your name / "Alston Shi" / SG) |
3. Download the zip. It has `*.aab` (upload this), `*.apk` (to test on your phone),
   `signing.keystore` and `signing-key-info.txt`.
4. **Back up `signing.keystore` and `signing-key-info.txt` somewhere safe**
   (password manager / Kopia). Without them you can't publish updates to the shell.
   Don't commit them to git.

## 3. Create the app in Play Console
1. **Create app**: name `SG Bus AI`, English (Singapore) or English (UK), **App**, **Free**.
2. Fill **App content** from `app-content.md` and **Main store listing** from `listing.md`
   (upload the graphics from this folder).
3. **Testing › Closed testing › Create track**, upload the `.aab`.
   Leave **Play App Signing** on (default). Add testers by email.

## 4. Finish the site ownership file (send me the fingerprints)
Play re-signs the app with its own key, so the site must trust that key:
1. Play Console › your app › **Test and release › App integrity › App signing**.
2. Copy both **SHA-256 certificate fingerprints**: *App signing key* and *Upload key*.
3. Send them to Claude. They go into `main-portfolio/.well-known/assetlinks.json`
   (replacing `REPLACE_WITH_APP_SIGNING_KEY_SHA256_FROM_PLAY_CONSOLE`).
4. Check it: https://alstonshi.com/.well-known/assetlinks.json shows them. Reinstall
   the test app and the browser address bar is gone.

## 5. Closed test, then production
New personal accounts must run a closed test with **at least 12 testers for 14
days in a row** before applying for production. (This was the rule at the time
of writing; Play Console shows the current requirement on the Dashboard.)
Testers join via the opt-in link, install from Play, and keep it installed.
Then Dashboard › **Apply for production**, and a review (usually a few days).

## Updating later
- Website changes (almost everything): just push `main-portfolio`. No Play update.
- Shell changes (icon, name, package options): rebuild in PWABuilder **with the same
  keystore**, bump the version code, upload to a new release.
