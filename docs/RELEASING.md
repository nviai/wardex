# Releasing Wardex

DMGs are built and notarized on a maintainer's Mac. GitHub Actions adds the pip wheels and updates the Homebrew formula once the release is published.

## One-time setup

- A `Developer ID Application` certificate in the login keychain.
- A notarytool profile: `xcrun notarytool store-credentials wardex-notary` (asks for the Apple ID, the team ID and an app-specific password).
- Full Xcode with the Metal toolchain, Rust, and `make dev`.
- In the GitHub repository: enable Discussions and private vulnerability reporting (the issue templates and `SECURITY.md` link to them), and let GitHub Actions push to `main` (`update-formula.yml` commits the new checksum).

## Steps

1. Set the version. Python uses `1.0.0rc1`; Cargo needs the same version as `1.0.0-rc1`. The build stops when they differ.
   - `wardex/_version.py`
   - `apps/wardex-desktop/Cargo.toml` and `Cargo.lock`
   - `apps/wardex-desktop/tauri.conf.json`
2. Date the entry in `CHANGELOG.md`, commit, push `main`, and wait for CI.
3. Build the DMGs from that clean commit:

   ```bash
   WARDEX_NOTARY_PROFILE=wardex-notary make dmg
   ```

   This makes `Wardex-<version>-macos15.dmg` (macOS 15.0+) and `Wardex-<version>-macos26.dmg` (macOS 26.2+) in `apps/wardex-desktop/build/dmg/`. It checks the signature, the minimum macOS of every native file, and that MLX, the native kernels and numba load under the hardened runtime.
4. Install each DMG on a Mac that has never run Wardex. Download it with a browser, so that Gatekeeper checks it. Go through first-run setup, download a model and chat with it.
5. Tag and publish. Push only the new tag: the `v0.*` tags are oMLX's.

   ```bash
   git tag v1.0.0rc1 && git push origin v1.0.0rc1
   cd apps/wardex-desktop/build/dmg
   gh release create v1.0.0rc1 --prerelease --title "Wardex 1.0.0rc1" \
     --notes-file <release-notes.md> Wardex-1.0.0rc1-macos*.dmg SHA256SUMS
   ```

   Leave out `--prerelease` for a final version.
6. Check that `build-wheels` attached three wheels and that `update-formula` committed the formula. Then try the Homebrew commands from the README.
