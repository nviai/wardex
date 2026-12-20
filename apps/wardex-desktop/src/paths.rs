//! Where the shell keeps its files.
//!
//! Base path resolution (first match wins):
//!   1. `WARDEX_BASE_PATH`. A Finder or Dock launch only inherits the launchd
//!      environment, so this mostly matters when the app is started from a
//!      terminal.
//!   2. `<app support>/base-path`, a one-line file. The CLI shim reads the
//!      same file, so the app and `wardex` in a terminal agree on the data
//!      root without editing shell files.
//!   3. `~/.wardex`.
//!
//! Everything else (host, port, API key, model folders) lives in
//! `<base>/settings.json`, which the Python server owns.

use std::fs;
use std::io;
use std::path::{Component, Path, PathBuf};

pub const BASE_PATH_ENV: &str = "WARDEX_BASE_PATH";

#[derive(Clone, Debug)]
pub struct Paths {
    pub home: PathBuf,
    pub app_support: PathBuf,
}

impl Paths {
    pub fn from_env() -> Self {
        let home = std::env::var_os("HOME")
            .or_else(|| std::env::var_os("USERPROFILE"))
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("/"));
        Self::with_home(home)
    }

    pub fn with_home(home: PathBuf) -> Self {
        let app_support = app_support_dir(&home);
        Self { home, app_support }
    }

    pub fn default_base_path(&self) -> PathBuf {
        self.home.join(".wardex")
    }

    pub fn bootstrap_file(&self) -> PathBuf {
        self.app_support.join("base-path")
    }

    /// The base path stored in the bootstrap file, or `None` when the file
    /// is missing or empty.
    pub fn read_bootstrap_base_path(&self) -> Option<PathBuf> {
        let raw = fs::read_to_string(self.bootstrap_file()).ok()?;
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            None
        } else {
            Some(self.normalize(trimmed))
        }
    }

    /// Store the base path for later launches. `None` removes the file,
    /// which is how a default install stays free of overrides.
    pub fn write_bootstrap_base_path(&self, value: Option<&Path>) -> io::Result<()> {
        let file = self.bootstrap_file();
        match value {
            Some(path) => {
                fs::create_dir_all(&self.app_support)?;
                write_atomic(&file, format!("{}\n", path.display()).as_bytes())
            }
            None => match fs::remove_file(&file) {
                Err(err) if err.kind() != io::ErrorKind::NotFound => Err(err),
                _ => Ok(()),
            },
        }
    }

    pub fn current_base_path(&self) -> PathBuf {
        self.base_path_with_env(std::env::var(BASE_PATH_ENV).ok().as_deref())
    }

    pub fn base_path_with_env(&self, env_value: Option<&str>) -> PathBuf {
        if let Some(value) = env_value.map(str::trim).filter(|v| !v.is_empty()) {
            return self.normalize(value);
        }
        self.read_bootstrap_base_path()
            .unwrap_or_else(|| self.default_base_path())
    }

    pub fn logs_dir(&self) -> PathBuf {
        self.app_support.join("logs")
    }

    /// stdout and stderr of the Python server.
    pub fn server_log(&self) -> PathBuf {
        self.logs_dir().join("server.log")
    }

    /// The shell's own log.
    pub fn shell_log(&self) -> PathBuf {
        self.logs_dir().join("desktop.log")
    }

    /// `wardex start|stop|restart|status` in a terminal talks to the running
    /// app through this socket (wardex/cli.py `_app_control_socket_path`).
    pub fn control_socket(&self) -> PathBuf {
        self.app_support.join("control.sock")
    }

    pub fn cli_path_prefs(&self) -> PathBuf {
        self.app_support.join("cli-path-prefs.json")
    }

    /// Expand a leading `~` and fold `.` and `..` without touching the disk.
    pub fn normalize(&self, raw: &str) -> PathBuf {
        let expanded = if raw == "~" {
            self.home.clone()
        } else if let Some(rest) = raw.strip_prefix("~/") {
            self.home.join(rest)
        } else {
            PathBuf::from(raw)
        };
        let absolute = if expanded.is_absolute() {
            expanded
        } else {
            std::env::current_dir()
                .unwrap_or_else(|_| self.home.clone())
                .join(expanded)
        };
        let mut out = PathBuf::new();
        for part in absolute.components() {
            match part {
                Component::CurDir => {}
                Component::ParentDir => {
                    out.pop();
                }
                other => out.push(other.as_os_str()),
            }
        }
        out
    }
}

pub fn settings_file(base: &Path) -> PathBuf {
    base.join("settings.json")
}

#[cfg(target_os = "macos")]
fn app_support_dir(home: &Path) -> PathBuf {
    home.join("Library/Application Support/Wardex")
}

#[cfg(windows)]
fn app_support_dir(home: &Path) -> PathBuf {
    std::env::var_os("APPDATA")
        .map(PathBuf::from)
        .unwrap_or_else(|| home.join("AppData/Roaming"))
        .join("Wardex")
}

#[cfg(all(unix, not(target_os = "macos")))]
fn app_support_dir(home: &Path) -> PathBuf {
    std::env::var_os("XDG_DATA_HOME")
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .unwrap_or_else(|| home.join(".local/share"))
        .join("Wardex")
}

/// Write through a temporary file in the same folder, so a crash never
/// leaves a half-written file behind.
pub fn write_atomic(path: &Path, bytes: &[u8]) -> io::Result<()> {
    let dir = path.parent().unwrap_or_else(|| Path::new("."));
    fs::create_dir_all(dir)?;
    let name = path
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_else(|| "file".into());
    let tmp = dir.join(format!(".{name}.{}.tmp", std::process::id()));
    fs::write(&tmp, bytes)?;
    match fs::rename(&tmp, path) {
        Ok(()) => Ok(()),
        Err(err) => {
            let _ = fs::remove_file(&tmp);
            Err(err)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn paths() -> (tempfile::TempDir, Paths) {
        let dir = tempfile::tempdir().unwrap();
        let paths = Paths::with_home(dir.path().to_path_buf());
        (dir, paths)
    }

    #[test]
    fn base_path_prefers_env_then_bootstrap_then_default() {
        let (_dir, paths) = paths();
        assert_eq!(paths.base_path_with_env(None), paths.home.join(".wardex"));

        paths
            .write_bootstrap_base_path(Some(Path::new("/data/wardex")))
            .unwrap();
        assert_eq!(paths.base_path_with_env(None), PathBuf::from("/data/wardex"));
        assert_eq!(paths.base_path_with_env(Some("  ")), PathBuf::from("/data/wardex"));
        assert_eq!(
            paths.base_path_with_env(Some("/from/env")),
            PathBuf::from("/from/env")
        );

        paths.write_bootstrap_base_path(None).unwrap();
        assert_eq!(paths.base_path_with_env(None), paths.home.join(".wardex"));
        // Removing a file that is already gone is not an error.
        paths.write_bootstrap_base_path(None).unwrap();
    }

    #[test]
    fn normalize_expands_tilde_and_folds_dots() {
        let (_dir, paths) = paths();
        assert_eq!(paths.normalize("~"), paths.home);
        assert_eq!(paths.normalize("~/x/../y/./z"), paths.home.join("y/z"));
        assert_eq!(paths.normalize("/a/b/../c/"), PathBuf::from("/a/c"));
    }

    #[test]
    fn write_atomic_replaces_the_file_and_leaves_no_temp_file() {
        let (dir, _paths) = paths();
        let file = dir.path().join("nested/out.txt");
        write_atomic(&file, b"one").unwrap();
        write_atomic(&file, b"two").unwrap();
        assert_eq!(fs::read_to_string(&file).unwrap(), "two");
        let names: Vec<_> = fs::read_dir(file.parent().unwrap())
            .unwrap()
            .map(|e| e.unwrap().file_name())
            .collect();
        assert_eq!(names.len(), 1);
    }
}
