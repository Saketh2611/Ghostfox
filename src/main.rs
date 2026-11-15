use anyhow::{Context, Result, bail};
use clap::{Parser, Subcommand};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    fs,
    path::{Path, PathBuf},
    process::{Child, Command},
};

const BLOCK_THIRD_PARTY_COOKIE_MODE: i64 = 1;

#[derive(Parser)]
#[command(
    name = "ghostfox",
    version = "0.1.0",
    about = "A local Rust-powered Chromium profile manager"
)]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    Create {
        name: String,
    },
    List,
    #[command(
        about = "Launch with third-party-cookie protection enabled by default (may affect sign-in and embedded content)"
    )]
    Launch {
        name: String,

        #[arg(short, long, default_value = "https://example.com")]
        url: String,

        #[arg(long)]
        proxy: Option<String>,
    },
}

#[derive(Serialize, Deserialize)]
struct Profile {
    name: String,
    created_at: String,
}

fn app_dir() -> Result<PathBuf> {
    let base = dirs::data_local_dir().context("Could not locate LOCALAPPDATA")?;

    Ok(base.join("GhostFox"))
}

fn profiles_dir() -> Result<PathBuf> {
    Ok(app_dir()?.join("profiles"))
}

fn validate_name(name: &str) -> Result<()> {
    if name.is_empty()
        || name.len() > 40
        || !name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
    {
        bail!("Invalid profile name. Use letters, numbers, - or _.");
    }

    Ok(())
}

fn profile_path(name: &str) -> Result<PathBuf> {
    validate_name(name)?;
    Ok(profiles_dir()?.join(name))
}

fn create_profile(name: &str) -> Result<()> {
    let path = profile_path(name)?;

    if path.exists() {
        bail!("Profile already exists: {name}");
    }

    fs::create_dir_all(&path)?;

    let profile = Profile {
        name: name.to_string(),
        created_at: format!("{:?}", std::time::SystemTime::now()),
    };

    let json = serde_json::to_string_pretty(&profile)?;

    fs::write(path.join("profile.json"), json)?;

    println!("Created profile: {name}");
    println!("Location: {}", path.display());

    Ok(())
}

fn list_profiles() -> Result<()> {
    let root = profiles_dir()?;

    fs::create_dir_all(&root)?;

    println!("\n       GHOSTFOX PROFILES");
    println!("--------------------------------");

    for entry in fs::read_dir(root)? {
        let entry = entry?;
        if entry.file_type()?.is_dir() {
            println!("  {}", entry.file_name().to_string_lossy());
        }
    }

    println!("--------------------------------");

    Ok(())
}

fn find_chromium() -> Result<PathBuf> {
    if let Ok(path) = std::env::var("CHROME_PATH") {
        let path = PathBuf::from(path);

        if path.is_file() {
            return Ok(path);
        }

        bail!("CHROME_PATH does not point to a file");
    }

    let mut candidates = Vec::new();

    if let Some(program_files) = std::env::var_os("PROGRAMFILES") {
        candidates.push(PathBuf::from(program_files).join("Google/Chrome/Application/chrome.exe"));
    }

    if let Some(program_files_x86) = std::env::var_os("PROGRAMFILES(X86)") {
        candidates
            .push(PathBuf::from(program_files_x86).join("Google/Chrome/Application/chrome.exe"));
    }

    if let Some(local) = std::env::var_os("LOCALAPPDATA") {
        candidates.push(PathBuf::from(&local).join("Google/Chrome/Application/chrome.exe"));

        candidates.push(PathBuf::from(local).join("Chromium/Application/chrome.exe"));
    }

    candidates
        .into_iter()
        .find(|p| p.is_file())
        .context("Chromium/Chrome not found. Set CHROME_PATH to chrome.exe")
}

fn launch_profile(name: &str, url: &str, proxy: Option<&str>) -> Result<Child> {
    let profile = profile_path(name)?;

    if !profile.is_dir() {
        bail!("Profile does not exist. Run: ghostfox create {name}");
    }

    let chrome = find_chromium()?;
    if !ensure_cookie_protection(&profile)? {
        eprintln!(
            "Warning: profile is already open; its cookie protection preference was not changed."
        );
    }
    let args = launch_args(&profile, url, proxy)?;

    let mut command = Command::new(chrome);
    command.args(args);

    let child = command.spawn().context("Failed to launch Chromium")?;

    println!("GhostFox launched!");
    println!("Profile: {name}");
    println!("URL: {url}");
    println!("PID: {}", child.id());

    Ok(child)
}

fn ensure_cookie_protection(profile: &Path) -> Result<bool> {
    let preferences_path = profile.join("Default").join("Preferences");
    let mut preferences = if preferences_path.exists() {
        let contents = fs::read(&preferences_path)
            .with_context(|| format!("Failed to read {}", preferences_path.display()))?;
        serde_json::from_slice(&contents).with_context(|| {
            format!(
                "Invalid Chromium preferences at {}",
                preferences_path.display()
            )
        })?
    } else {
        json!({})
    };

    if !apply_default_cookie_controls(&mut preferences)? {
        return Ok(true);
    }

    if profile.join("SingletonLock").exists() {
        return Ok(false);
    }

    fs::create_dir_all(
        preferences_path
            .parent()
            .context("Chromium preferences directory has no parent")?,
    )?;
    let contents = serde_json::to_vec_pretty(&preferences)?;
    fs::write(&preferences_path, contents)
        .with_context(|| format!("Failed to write {}", preferences_path.display()))?;

    Ok(true)
}

fn apply_default_cookie_controls(preferences: &mut Value) -> Result<bool> {
    let root = preferences
        .as_object_mut()
        .context("Chromium preferences must contain a JSON object")?;
    let profile = root.entry("profile").or_insert_with(|| json!({}));
    let profile = profile
        .as_object_mut()
        .context("Chromium profile preferences must contain a JSON object")?;

    if profile.contains_key("cookie_controls_mode") {
        return Ok(false);
    }

    profile.insert(
        "cookie_controls_mode".to_string(),
        json!(BLOCK_THIRD_PARTY_COOKIE_MODE),
    );
    Ok(true)
}

fn launch_args(profile: &Path, url: &str, proxy: Option<&str>) -> Result<Vec<String>> {
    let mut args = vec![
        format!("--user-data-dir={}", profile.display()),
        "--no-first-run".to_string(),
        "--no-default-browser-check".to_string(),
        "--new-window".to_string(),
        url.to_string(),
    ];

    if let Some(proxy) = proxy {
        if !proxy.starts_with("http://")
            && !proxy.starts_with("https://")
            && !proxy.starts_with("socks5://")
        {
            bail!("Proxy must use http://, https:// or socks5://");
        }

        args.push(format!("--proxy-server={proxy}"));
    }

    Ok(args)
}

fn main() -> Result<()> {
    let cli = Cli::parse();

    fs::create_dir_all(profiles_dir()?)?;

    match cli.command {
        Commands::Create { name } => {
            create_profile(&name)?;
        }

        Commands::List => {
            list_profiles()?;
        }

        Commands::Launch { name, url, proxy } => {
            launch_profile(&name, &url, proxy.as_deref())?;
        }
    }

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::{
        BLOCK_THIRD_PARTY_COOKIE_MODE, apply_default_cookie_controls, ensure_cookie_protection,
        launch_args,
    };
    use serde_json::json;
    use std::{
        fs,
        path::{Path, PathBuf},
        time::{SystemTime, UNIX_EPOCH},
    };

    fn temporary_profile() -> PathBuf {
        let timestamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("system clock should be after UNIX epoch")
            .as_nanos();

        std::env::temp_dir().join(format!("ghostfox-test-{}-{timestamp}", std::process::id()))
    }

    #[test]
    fn cookie_protection_initializes_chromium_preferences() {
        let profile = temporary_profile();

        assert!(ensure_cookie_protection(&profile).unwrap());

        let contents = fs::read(profile.join("Default").join("Preferences")).unwrap();
        let preferences: serde_json::Value = serde_json::from_slice(&contents).unwrap();
        assert_eq!(
            preferences["profile"]["cookie_controls_mode"],
            BLOCK_THIRD_PARTY_COOKIE_MODE
        );

        fs::remove_dir_all(profile).unwrap();
    }

    #[test]
    fn cookie_protection_does_not_rewrite_an_open_profile() {
        let profile = temporary_profile();
        fs::create_dir_all(&profile).unwrap();
        fs::write(profile.join("SingletonLock"), b"").unwrap();

        assert!(!ensure_cookie_protection(&profile).unwrap());
        assert!(!profile.join("Default").join("Preferences").exists());

        fs::remove_dir_all(profile).unwrap();
    }

    #[test]
    fn default_cookie_controls_are_added_without_discarding_preferences() {
        let mut preferences = json!({"homepage": "https://example.com"});

        assert!(apply_default_cookie_controls(&mut preferences).unwrap());
        assert_eq!(
            preferences["profile"]["cookie_controls_mode"],
            BLOCK_THIRD_PARTY_COOKIE_MODE
        );
        assert_eq!(preferences["homepage"], "https://example.com");
    }

    #[test]
    fn existing_cookie_controls_choice_is_preserved() {
        let mut preferences = json!({"profile": {"cookie_controls_mode": 0}});

        assert!(!apply_default_cookie_controls(&mut preferences).unwrap());
        assert_eq!(preferences["profile"]["cookie_controls_mode"], 0);
    }

    #[test]
    fn launch_args_preserve_valid_proxy() {
        let args = launch_args(
            Path::new("profile"),
            "https://example.com",
            Some("socks5://127.0.0.1:9050"),
        )
        .expect("valid proxy should be accepted");

        assert!(args.contains(&"--proxy-server=socks5://127.0.0.1:9050".to_string()));
    }

    #[test]
    fn launch_args_reject_unsupported_proxy_scheme() {
        let result = launch_args(
            Path::new("profile"),
            "https://example.com",
            Some("ftp://proxy.example"),
        );

        assert!(result.is_err());
    }
}
