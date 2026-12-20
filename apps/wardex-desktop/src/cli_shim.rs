//! The `wardex` command for people who only installed the app.
//!
//! The shell writes under `~/.wardex/bin` only. It never writes to shared
//! folders such as `/opt/homebrew/bin`, which package managers own. Editing
//! a shell init file, or removing a link an older app version left behind,
//! happens only after the user agrees to a prompt.

use std::fs;
use std::io;
use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use crate::paths::{write_atomic, Paths, BASE_PATH_ENV};
use crate::runtime::is_executable;

const BEGIN_MARKER: &str = "# Wardex: CLI shim path begin";
const END_MARKER: &str = "# Wardex: CLI shim path end";
/// Read only. A Homebrew cask can link the bundle's CLI here, and older app
/// versions linked the shim here.
const PUBLIC_BIN_DIRS: [&str; 2] = ["/opt/homebrew/bin", "/usr/local/bin"];
const RC_FILES: [&str; 6] = [
    ".zshrc",
    ".zprofile",
    ".zshenv",
    ".bashrc",
    ".bash_profile",
    ".profile",
];

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum CliSetup {
    /// `wardex` already resolves to this app.
    Ready { path: PathBuf },
    /// The shim exists but its folder is not on `PATH`. `reason` lists other
    /// `wardex` installs found on the way, one per line.
    NeedsShellPath { reason: String },
    /// An older app version left a link in a shared folder.
    LegacyPublicLink { path: PathBuf, shell_path_installed: bool },
}

pub struct CliShim {
    pub paths: Paths,
    /// `$SHELL`, to pick the init file.
    pub shell: String,
    /// `$PATH` of this process.
    pub path_env: String,
    pub public_bin_dirs: Vec<PathBuf>,
}

impl CliShim {
    pub fn from_env(paths: Paths) -> Self {
        Self {
            paths,
            shell: std::env::var("SHELL").unwrap_or_default(),
            path_env: std::env::var("PATH").unwrap_or_default(),
            public_bin_dirs: PUBLIC_BIN_DIRS.iter().map(PathBuf::from).collect(),
        }
    }

    fn shim_dir(&self) -> PathBuf {
        self.paths.home.join(".wardex/bin")
    }

    pub fn shim_path(&self) -> PathBuf {
        self.shim_dir().join("wardex")
    }

    /// Install or refresh `~/.wardex/bin/wardex`, then report whether the
    /// command is reachable from a terminal.
    pub fn ensure(&self, bundle: &Path) -> io::Result<CliSetup> {
        let bundle_cli = bundle.join("Contents/MacOS/wardex-cli");
        if !is_executable(&bundle_cli) {
            return Err(io::Error::new(
                io::ErrorKind::NotFound,
                format!("app-bundle CLI wrapper is not executable: {}", bundle_cli.display()),
            ));
        }
        let shim = self.shim_path();
        self.write_launcher(&shim, &bundle_cli)?;

        // Another Mac's cluster coordinator finds this node by running
        // `~/.wardex/bin/wardex-cluster-python -c 'import wardex'` over SSH.
        // The CLI wrapper cannot answer that, so publish the bundle's plain
        // interpreter under the name discovery looks for. Best effort.
        let cluster_python = bundle.join("Contents/MacOS/wardex-cluster-python");
        if is_executable(&cluster_python) {
            let _ = self.write_launcher(
                &self.shim_dir().join("wardex-cluster-python"),
                &cluster_python,
            );
        }

        for dir in &self.public_bin_dirs {
            let link = dir.join("wardex");
            if self.is_legacy_public_link(&link) {
                return Ok(CliSetup::LegacyPublicLink {
                    path: link,
                    shell_path_installed: self.shell_path_installed(),
                });
            }
        }

        let ours = [shim.clone(), bundle_cli];
        if let Some(found) = self.first_on_path() {
            if is_one_of(&found, &ours) {
                return Ok(CliSetup::Ready { path: found });
            }
        }

        // A Finder launch only has the launchd PATH, so look in the shared
        // folders directly for a cask link.
        let mut conflicts = Vec::new();
        for dir in &self.public_bin_dirs {
            let link = dir.join("wardex");
            if !is_executable(&link) {
                continue;
            }
            if is_one_of(&link, &ours) {
                return Ok(CliSetup::Ready { path: link });
            }
            conflicts.push(format!("{} is a different wardex install.", link.display()));
        }

        // The marker in a shell file is the only sign that the PATH block
        // was already added.
        if self.shell_path_installed() {
            return Ok(CliSetup::Ready { path: shim });
        }
        Ok(CliSetup::NeedsShellPath {
            reason: conflicts.join("\n"),
        })
    }

    /// Remove `path` only if it is still the link an older app version made.
    pub fn remove_legacy_public_link(&self, path: &Path) -> io::Result<()> {
        if self.is_legacy_public_link(path) {
            fs::remove_file(path)?;
        }
        Ok(())
    }

    pub fn prompt_suppressed(&self) -> bool {
        fs::read(self.paths.cli_path_prefs())
            .ok()
            .and_then(|raw| serde_json::from_slice::<Value>(&raw).ok())
            .and_then(|prefs| prefs.get("suppressShellPathPrompt")?.as_bool())
            .unwrap_or(false)
    }

    pub fn suppress_prompt_forever(&self) {
        let body = json!({ "suppressShellPathPrompt": true });
        let _ = write_atomic(&self.paths.cli_path_prefs(), body.to_string().as_bytes());
    }

    /// Append the PATH block to the user's shell init file, once.
    pub fn ensure_shell_path_export(&self) -> io::Result<PathBuf> {
        let candidates: Vec<PathBuf> = RC_FILES.iter().map(|n| self.paths.home.join(n)).collect();
        if let Some(done) = candidates.iter().find(|f| has_marker(f)) {
            return Ok(done.clone());
        }
        let target = self
            .primary_rc_file()
            .or_else(|| candidates.iter().find(|f| f.exists()).cloned())
            .unwrap_or_else(|| candidates[0].clone());

        let block = format!(
            "{BEGIN_MARKER}\ncase \":$PATH:\" in\n  *\":$HOME/.wardex/bin:\"*) ;;\n  *) export PATH=\"$HOME/.wardex/bin:$PATH\" ;;\nesac\n{END_MARKER}\n"
        );
        let mut text = fs::read_to_string(&target).unwrap_or_default();
        if !text.is_empty() && !text.ends_with('\n') {
            text.push('\n');
        }
        text.push_str(&block);
        write_atomic(&target, text.as_bytes())?;
        Ok(target)
    }

    /// zsh users get `.zshrc`; bash users `.bash_profile` when it exists
    /// (terminals on macOS start login shells), else `.bashrc`.
    fn primary_rc_file(&self) -> Option<PathBuf> {
        let home = &self.paths.home;
        if self.shell.contains("zsh") {
            Some(home.join(".zshrc"))
        } else if self.shell.contains("bash") {
            let profile = home.join(".bash_profile");
            Some(if profile.exists() { profile } else { home.join(".bashrc") })
        } else {
            None
        }
    }

    fn shell_path_installed(&self) -> bool {
        RC_FILES.iter().any(|name| has_marker(&self.paths.home.join(name)))
    }

    /// A `/bin/sh` launcher that restores `WARDEX_BASE_PATH` from the app's
    /// bootstrap file, then hands its arguments to a bundle executable.
    fn write_launcher(&self, shim: &Path, target: &Path) -> io::Result<()> {
        let bootstrap = self.paths.bootstrap_file();
        let bootstrap = bootstrap
            .strip_prefix(&self.paths.home)
            .map(|rest| format!("$HOME/{}", rest.display()))
            .unwrap_or_else(|_| bootstrap.display().to_string());
        let script = format!(
            "#!/bin/sh\nBOOTSTRAP=\"{bootstrap}\"\nif [ -r \"$BOOTSTRAP\" ]; then\n    IFS= read -r {var} < \"$BOOTSTRAP\" || {var}=\"\"\n    if [ -n \"${var}\" ]; then\n        export {var}\n    fi\nfi\nexec {target} \"$@\"\n",
            var = BASE_PATH_ENV,
            target = shell_quote(&target.display().to_string()),
        );
        write_atomic(shim, script.as_bytes())?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(shim, fs::Permissions::from_mode(0o755))?;
        }
        Ok(())
    }

    /// Older app versions linked `<shared bin>/wardex` to the absolute shim
    /// path. Compare the raw link text so no other link matches.
    fn is_legacy_public_link(&self, link: &Path) -> bool {
        fs::read_link(link).is_ok_and(|target| target == self.shim_path())
    }

    fn first_on_path(&self) -> Option<PathBuf> {
        self.path_env
            .split(':')
            .filter(|part| !part.is_empty())
            .map(|part| Path::new(part).join("wardex"))
            .find(|candidate| is_executable(candidate))
    }
}

fn has_marker(file: &Path) -> bool {
    fs::read_to_string(file).is_ok_and(|text| text.contains(BEGIN_MARKER))
}

fn is_one_of(path: &Path, ours: &[PathBuf]) -> bool {
    let resolve = |p: &Path| p.canonicalize().unwrap_or_else(|_| p.to_path_buf());
    let resolved = resolve(path);
    ours.iter().any(|candidate| resolve(candidate) == resolved)
}

fn shell_quote(value: &str) -> String {
    if value.is_empty() {
        return "''".into();
    }
    format!("'{}'", value.replace('\'', "'\"'\"'"))
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::os::unix::fs::{symlink, PermissionsExt};
    use std::process::Command;

    struct Fixture {
        _dir: tempfile::TempDir,
        shim: CliShim,
        bundle: PathBuf,
        public_bin: PathBuf,
    }

    fn fixture(shell: &str) -> Fixture {
        let dir = tempfile::tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        let home = root.join("home");
        let bundle = root.join("My Apps/Wardex.app");
        let public_bin = root.join("public/bin");
        fs::create_dir_all(&home).unwrap();
        fs::create_dir_all(&public_bin).unwrap();
        // The stand-in CLI prints the base path it was given and its arguments.
        write_exe(
            &bundle.join("Contents/MacOS/wardex-cli"),
            "#!/bin/sh\necho \"base=${WARDEX_BASE_PATH:-unset} args=$*\"\n",
        );
        let shim = CliShim {
            paths: Paths::with_home(home),
            shell: shell.into(),
            path_env: "/usr/bin:/bin".into(),
            public_bin_dirs: vec![public_bin.clone()],
        };
        Fixture { _dir: dir, shim, bundle, public_bin }
    }

    fn write_exe(path: &Path, body: &str) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, body).unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
    }

    fn run(shim: &CliShim, args: &[&str]) -> String {
        let out = Command::new(shim.shim_path())
            .args(args)
            .env("HOME", &shim.paths.home)
            .env_remove(BASE_PATH_ENV)
            .output()
            .unwrap();
        String::from_utf8(out.stdout).unwrap().trim().to_owned()
    }

    #[test]
    fn the_shim_runs_the_bundle_cli_and_restores_the_base_path() {
        let f = fixture("/bin/zsh");
        assert_eq!(
            f.shim.ensure(&f.bundle).unwrap(),
            CliSetup::NeedsShellPath { reason: String::new() }
        );
        let mode = fs::metadata(f.shim.shim_path()).unwrap().permissions().mode();
        assert_eq!(mode & 0o777, 0o755);
        // The bundle path has a space in it; quoting has to hold.
        assert_eq!(run(&f.shim, &["serve", "--port", "1"]), "base=unset args=serve --port 1");

        f.shim
            .paths
            .write_bootstrap_base_path(Some(Path::new("/data/my wardex")))
            .unwrap();
        assert_eq!(run(&f.shim, &["status"]), "base=/data/my wardex args=status");
    }

    #[test]
    fn a_missing_bundle_cli_is_an_error_and_writes_nothing() {
        let f = fixture("/bin/zsh");
        fs::remove_file(f.bundle.join("Contents/MacOS/wardex-cli")).unwrap();
        assert!(f.shim.ensure(&f.bundle).is_err());
        assert!(!f.shim.shim_path().exists());
    }

    #[test]
    fn publishes_the_cluster_interpreter_when_the_bundle_has_one() {
        let f = fixture("/bin/zsh");
        write_exe(&f.bundle.join("Contents/MacOS/wardex-cluster-python"), "#!/bin/sh\necho py\n");
        f.shim.ensure(&f.bundle).unwrap();
        assert!(is_executable(&f.shim.shim_dir().join("wardex-cluster-python")));
    }

    #[test]
    fn ready_when_path_or_a_cask_link_already_reaches_the_app() {
        let mut f = fixture("/bin/zsh");
        f.shim.path_env = format!("/usr/bin:{}", f.shim.shim_dir().display());
        assert_eq!(
            f.shim.ensure(&f.bundle).unwrap(),
            CliSetup::Ready { path: f.shim.shim_path() }
        );

        f.shim.path_env = "/usr/bin".into();
        let link = f.public_bin.join("wardex");
        symlink(f.bundle.join("Contents/MacOS/wardex-cli"), &link).unwrap();
        assert_eq!(f.shim.ensure(&f.bundle).unwrap(), CliSetup::Ready { path: link });
    }

    #[test]
    fn another_install_is_named_and_never_touched() {
        let f = fixture("/bin/zsh");
        let other = f.public_bin.join("wardex");
        write_exe(&other, "#!/bin/sh\necho other\n");
        let CliSetup::NeedsShellPath { reason } = f.shim.ensure(&f.bundle).unwrap() else {
            panic!("expected a PATH prompt");
        };
        assert_eq!(reason, format!("{} is a different wardex install.", other.display()));
        f.shim.remove_legacy_public_link(&other).unwrap();
        assert!(other.exists());
    }

    #[test]
    fn a_legacy_link_is_reported_and_removed_only_on_request() {
        let f = fixture("/bin/zsh");
        let link = f.public_bin.join("wardex");
        symlink(f.shim.shim_path(), &link).unwrap();
        assert_eq!(
            f.shim.ensure(&f.bundle).unwrap(),
            CliSetup::LegacyPublicLink { path: link.clone(), shell_path_installed: false }
        );
        assert!(fs::symlink_metadata(&link).is_ok());
        f.shim.remove_legacy_public_link(&link).unwrap();
        assert!(fs::symlink_metadata(&link).is_err());
    }

    #[test]
    fn the_path_block_goes_into_the_right_file_once() {
        let f = fixture("/bin/zsh");
        let home = f.shim.paths.home.clone();
        fs::write(home.join(".zshrc"), "export FOO=1").unwrap();
        assert_eq!(f.shim.ensure_shell_path_export().unwrap(), home.join(".zshrc"));
        f.shim.ensure_shell_path_export().unwrap();
        let text = fs::read_to_string(home.join(".zshrc")).unwrap();
        assert!(text.starts_with("export FOO=1\n# Wardex: CLI shim path begin\n"), "{text}");
        assert!(text.ends_with("# Wardex: CLI shim path end\n"));
        assert_eq!(text.matches(BEGIN_MARKER).count(), 1);
        assert_eq!(
            f.shim.ensure(&f.bundle).unwrap(),
            CliSetup::Ready { path: f.shim.shim_path() }
        );

        // The block really puts the folder on PATH, and only once.
        let out = Command::new("/bin/sh")
            .arg("-c")
            .arg(". \"$HOME/.zshrc\"; . \"$HOME/.zshrc\"; printf %s \"$PATH\"")
            .env("HOME", &home)
            .env("PATH", "/usr/bin")
            .output()
            .unwrap();
        assert_eq!(
            String::from_utf8(out.stdout).unwrap(),
            format!("{}/.wardex/bin:/usr/bin", home.display())
        );
    }

    #[test]
    fn bash_prefers_bash_profile_when_it_exists() {
        let f = fixture("/bin/bash");
        let home = f.shim.paths.home.clone();
        assert_eq!(f.shim.ensure_shell_path_export().unwrap(), home.join(".bashrc"));

        let f = fixture("/bin/bash");
        let home = f.shim.paths.home.clone();
        fs::write(home.join(".bash_profile"), "").unwrap();
        assert_eq!(f.shim.ensure_shell_path_export().unwrap(), home.join(".bash_profile"));

        // An unknown shell falls back to the first init file that exists.
        let f = fixture("/usr/bin/fish");
        let home = f.shim.paths.home.clone();
        fs::write(home.join(".profile"), "").unwrap();
        assert_eq!(f.shim.ensure_shell_path_export().unwrap(), home.join(".profile"));
    }

    #[test]
    fn dont_ask_again_is_remembered() {
        let f = fixture("/bin/zsh");
        assert!(!f.shim.prompt_suppressed());
        f.shim.suppress_prompt_forever();
        assert!(f.shim.prompt_suppressed());
    }
}
