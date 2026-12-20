//! Finds the Python interpreter that runs the server.
//!
//! Resolution order (first match wins):
//!   1. `WARDEX_PYTHON_OVERRIDE`, for development: any interpreter that can
//!      `import wardex`.
//!   2. `<bundle>/Contents/Resources/Python/cpython-3.11/bin/python3`, the
//!      layout `scripts/build.sh` copies from the venvstacks export.
//!   3. Older layouts under `Contents/Python` and `Contents/Frameworks`.

use std::collections::HashMap;
use std::path::{Path, PathBuf};

pub const PYTHON_OVERRIDE_ENV: &str = "WARDEX_PYTHON_OVERRIDE";
const CPYTHON_DIR: &str = "cpython-3.11";
const FRAMEWORK_SITE: &str = "framework-mlx-base/lib/python3.11/site-packages";
/// Homebrew folders a Finder launch does not have on `PATH`; the server
/// needs them for tools such as ffmpeg.
const EXTRA_PATHS: [&str; 3] = ["/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin"];

#[derive(Clone, Debug, PartialEq)]
pub struct PythonRuntime {
    pub executable: PathBuf,
    /// Entries to put in front of `PYTHONPATH`. Empty for an override.
    pub python_path: Vec<PathBuf>,
    /// `PYTHONHOME`, the root of the bundled interpreter.
    pub python_home: Option<PathBuf>,
}

/// The `.app` folder this executable runs from, if it runs from one.
pub fn bundle_root() -> Option<PathBuf> {
    let exe = std::env::current_exe().ok()?;
    let exe = exe.canonicalize().unwrap_or(exe);
    bundle_root_of(&exe)
}

pub fn bundle_root_of(exe: &Path) -> Option<PathBuf> {
    let macos = exe.parent()?;
    let contents = macos.parent()?;
    let bundle = contents.parent()?;
    let is_bundle = macos.file_name()? == "MacOS"
        && contents.file_name()? == "Contents"
        && bundle.extension().is_some_and(|ext| ext == "app");
    is_bundle.then(|| bundle.to_path_buf())
}

impl PythonRuntime {
    pub fn resolve() -> Result<Self, String> {
        Self::resolve_with(
            std::env::var(PYTHON_OVERRIDE_ENV).ok().as_deref(),
            bundle_root().as_deref(),
        )
    }

    pub fn resolve_with(override_path: Option<&str>, bundle: Option<&Path>) -> Result<Self, String> {
        let mut tried: Vec<String> = Vec::new();

        if let Some(path) = override_path.filter(|p| !p.is_empty()) {
            tried.push(path.to_owned());
            if is_executable(Path::new(path)) {
                return Ok(Self {
                    executable: PathBuf::from(path),
                    python_path: Vec::new(),
                    python_home: None,
                });
            }
        }

        if let Some(bundle) = bundle {
            let resources = bundle.join("Contents/Resources");
            let roots = [
                resources.join("Python"),
                bundle.join("Contents/Python"),
                bundle.join("Contents/Frameworks"),
            ];
            for root in roots {
                let cpython = root.join(CPYTHON_DIR);
                let python = cpython.join("bin/python3");
                tried.push(python.display().to_string());
                if is_executable(&python) {
                    return Ok(Self {
                        executable: python,
                        // `wardex` and `wardex_web` ship as source trees in
                        // Resources; the wheels are in the framework layer.
                        python_path: vec![resources.clone(), root.join(FRAMEWORK_SITE)],
                        python_home: Some(cpython),
                    });
                }
            }
        }

        if tried.is_empty() {
            Err(format!(
                "Python runtime not found: the app is not running from an app bundle. \
                 Set {PYTHON_OVERRIDE_ENV} to a Python that can import wardex."
            ))
        } else {
            Err(format!("Python runtime not found. Tried: {}", tried.join(", ")))
        }
    }

    /// The child's environment: the parent's, plus the supervisor marker,
    /// the Homebrew folders and, for the bundled interpreter, its paths.
    pub fn environment(&self, parent: impl Iterator<Item = (String, String)>) -> HashMap<String, String> {
        let mut env: HashMap<String, String> = parent.collect();
        // Tells the admin restart endpoint that a parent will start the
        // server again after it exits (wardex/admin/routes.py).
        env.insert("WARDEX_SUPERVISED".into(), "menubar".into());
        // Without this, macOS malloc keeps large empty arenas resident after
        // models are loaded and unloaded. It has to be set before Python
        // starts.
        env.entry("MallocSpaceEfficient".into())
            .or_insert_with(|| "1".into());

        let mut path = env.get("PATH").cloned().unwrap_or_default();
        for prefix in EXTRA_PATHS.iter().rev() {
            if !path.split(':').any(|part| part == *prefix) {
                path = if path.is_empty() {
                    (*prefix).to_owned()
                } else {
                    format!("{prefix}:{path}")
                };
            }
        }
        env.insert("PATH".into(), path);

        if !self.python_path.is_empty() {
            let mut joined = self
                .python_path
                .iter()
                .map(|p| p.display().to_string())
                .collect::<Vec<_>>()
                .join(":");
            if let Some(existing) = env.get("PYTHONPATH").filter(|v| !v.is_empty()) {
                joined = format!("{joined}:{existing}");
            }
            env.insert("PYTHONPATH".into(), joined);
        }

        if let Some(home) = &self.python_home {
            env.insert("PYTHONHOME".into(), home.display().to_string());
            // The app bundle is read-only; do not write .pyc files into it.
            env.insert("PYTHONDONTWRITEBYTECODE".into(), "1".into());
        }
        env
    }
}

#[cfg(unix)]
pub fn is_executable(path: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;
    std::fs::metadata(path)
        .map(|meta| meta.is_file() && meta.permissions().mode() & 0o111 != 0)
        .unwrap_or(false)
}

#[cfg(not(unix))]
pub fn is_executable(path: &Path) -> bool {
    path.is_file()
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::fs;
    use std::os::unix::fs::PermissionsExt;

    fn touch_executable(path: &Path) {
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, "#!/bin/sh\n").unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
    }

    #[test]
    fn bundle_root_needs_the_app_layout() {
        assert_eq!(
            bundle_root_of(Path::new("/Applications/Wardex.app/Contents/MacOS/Wardex")),
            Some(PathBuf::from("/Applications/Wardex.app"))
        );
        assert_eq!(bundle_root_of(Path::new("/repo/target/debug/Wardex")), None);
        assert_eq!(bundle_root_of(Path::new("/x/Contents/MacOS/Wardex")), None);
    }

    #[test]
    fn override_wins_and_a_missing_override_falls_through() {
        let dir = tempfile::tempdir().unwrap();
        let python = dir.path().join("venv/bin/python");
        touch_executable(&python);
        let runtime =
            PythonRuntime::resolve_with(Some(python.to_str().unwrap()), None).unwrap();
        assert_eq!(runtime.executable, python);
        assert!(runtime.python_path.is_empty());
        assert_eq!(runtime.python_home, None);

        let err = PythonRuntime::resolve_with(Some("/nope/python"), None).unwrap_err();
        assert!(err.contains("/nope/python"), "{err}");
        let err = PythonRuntime::resolve_with(None, None).unwrap_err();
        assert!(err.contains(PYTHON_OVERRIDE_ENV), "{err}");
    }

    #[test]
    fn bundled_runtime_sets_home_and_path() {
        let dir = tempfile::tempdir().unwrap();
        let bundle = dir.path().join("Wardex.app");
        let cpython = bundle.join("Contents/Resources/Python/cpython-3.11");
        touch_executable(&cpython.join("bin/python3"));

        let runtime = PythonRuntime::resolve_with(None, Some(&bundle)).unwrap();
        assert_eq!(runtime.python_home.as_deref(), Some(cpython.as_path()));

        let parent = vec![
            ("PATH".to_owned(), "/usr/bin:/opt/homebrew/bin".to_owned()),
            ("PYTHONPATH".to_owned(), "/extra".to_owned()),
        ];
        let env = runtime.environment(parent.into_iter());
        assert_eq!(env["WARDEX_SUPERVISED"], "menubar");
        assert_eq!(env["MallocSpaceEfficient"], "1");
        assert_eq!(env["PYTHONDONTWRITEBYTECODE"], "1");
        assert_eq!(env["PYTHONHOME"], cpython.display().to_string());
        assert_eq!(env["PATH"], "/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/opt/homebrew/bin");
        let resources = bundle.join("Contents/Resources");
        assert_eq!(
            env["PYTHONPATH"],
            format!(
                "{}:{}:/extra",
                resources.display(),
                resources.join("Python").join(FRAMEWORK_SITE).display()
            )
        );
    }
}
