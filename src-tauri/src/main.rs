use anyhow::{Context, Result, bail};
use reqwest::blocking::{Client, Response};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    path::{Path, PathBuf},
    process::{Child, ChildStdin, ChildStdout, Command, Stdio},
    sync::{Arc, Mutex},
    thread,
    time::{Duration, Instant},
};
use tauri::{Manager, State};

const APP_NAME: &str = "GhostFox";
const MCP_SERVER_SOURCE: &str = include_str!("../../mcp_server.py");
const MCP_REQUIREMENTS: &str = include_str!("../../requirements.txt");
const GROQ_MODEL: &str = "openai/gpt-oss-120b";
const GEMINI_MODEL: &str = "gemini-2.5-flash";
const SYSTEM_PROMPT: &str = "You are GhostFox, a browser automation assistant. Use the connected browser tools to carry out the user's request. Work only on the user's requested task, describe meaningful results, and ask for confirmation before submitting purchases, sending messages, or making other consequential external changes.";
const MAX_TOOL_ROUNDS: usize = 8;

#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
struct McpConfig {
    command: String,
    args: Vec<String>,
    // Carries proxy credentials to the Selenium server without putting them on the command line.
    env: Vec<(String, String)>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
struct BrowserConfig {
    #[serde(default = "default_profile_name")]
    profile: String,
    #[serde(default)]
    proxy: String,
    #[serde(default)]
    proxy_username: String,
}

impl Default for BrowserConfig {
    fn default() -> Self {
        Self {
            profile: default_profile_name(),
            proxy: String::new(),
            proxy_username: String::new(),
        }
    }
}

fn default_profile_name() -> String {
    "default".to_string()
}

#[derive(Debug, Deserialize, Serialize)]
struct AppConfig {
    #[serde(default)]
    browser: BrowserConfig,
}

#[derive(Debug, Deserialize)]
struct Message {
    role: String,
    content: String,
}

#[derive(Debug, Deserialize)]
struct SettingsInput {
    groq_api_key: Option<String>,
    gemini_api_key: Option<String>,
    browser_profile: String,
    proxy: String,
    #[serde(default)]
    proxy_username: String,
    proxy_password: Option<String>,
}

#[derive(Debug, Serialize)]
struct SettingsView {
    groq_configured: bool,
    gemini_configured: bool,
    browser_profile: String,
    proxy: String,
    proxy_username: String,
    // The password itself is never sent back to the UI.
    proxy_password_configured: bool,
}

#[derive(Debug, Clone)]
struct McpTool {
    name: String,
    description: String,
    input_schema: Value,
}

struct McpClient {
    child: Child,
    stdin: ChildStdin,
    stdout: BufReader<ChildStdout>,
    config: McpConfig,
    next_id: u64,
}

impl Drop for McpClient {
    fn drop(&mut self) {
        let _ = self.notify("notifications/exit", json!({}));
        let deadline = Instant::now() + Duration::from_secs(3);
        while Instant::now() < deadline {
            match self.child.try_wait() {
                Ok(Some(_)) => return,
                Ok(None) => thread::sleep(Duration::from_millis(50)),
                Err(_) => break,
            }
        }
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

impl McpClient {
    fn launch(config: McpConfig) -> Result<Self> {
        if config.command.trim().is_empty() {
            bail!("The built-in Selenium MCP server command is missing.");
        }

        let mut child = Command::new(&config.command)
            .args(&config.args)
            .envs(config.env.iter().map(|(key, value)| (key.as_str(), value.as_str())))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit())
            .spawn()
            .with_context(|| format!("Failed to launch MCP server: {}", config.command))?;
        let stdin = child
            .stdin
            .take()
            .context("MCP server stdin was unavailable")?;
        let stdout = child
            .stdout
            .take()
            .context("MCP server stdout was unavailable")?;
        let mut client = Self {
            child,
            stdin,
            stdout: BufReader::new(stdout),
            config,
            next_id: 1,
        };

        client.request(
            "initialize",
            json!({
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "GhostFox", "version": env!("CARGO_PKG_VERSION")}
            }),
        )?;
        client.notify("notifications/initialized", json!({}))?;
        Ok(client)
    }

    fn is_running(&mut self) -> Result<bool> {
        Ok(self.child.try_wait()?.is_none())
    }

    fn matches_config(&self, config: &McpConfig) -> bool {
        &self.config == config
    }

    fn notify(&mut self, method: &str, params: Value) -> Result<()> {
        let message = json!({"jsonrpc": "2.0", "method": method, "params": params});
        serde_json::to_writer(&mut self.stdin, &message)?;
        self.stdin.write_all(b"\n")?;
        self.stdin.flush()?;
        Ok(())
    }

    fn request(&mut self, method: &str, params: Value) -> Result<Value> {
        let id = self.next_id;
        self.next_id += 1;
        let message = json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params
        });
        serde_json::to_writer(&mut self.stdin, &message)?;
        self.stdin.write_all(b"\n")?;
        self.stdin.flush()?;

        loop {
            let mut line = String::new();
            if self.stdout.read_line(&mut line)? == 0 {
                bail!("MCP server closed its output while handling {method}");
            }
            let response: Value = serde_json::from_str(&line)
                .with_context(|| format!("MCP server returned invalid JSON: {}", line.trim()))?;
            if response.get("id").and_then(Value::as_u64) != Some(id) {
                continue;
            }
            if let Some(error) = response.get("error") {
                bail!("MCP {method} failed: {error}");
            }
            return response
                .get("result")
                .cloned()
                .with_context(|| format!("MCP {method} response had no result"));
        }
    }

    fn tools(&mut self) -> Result<Vec<McpTool>> {
        let result = self.request("tools/list", json!({}))?;
        let tools = result
            .get("tools")
            .and_then(Value::as_array)
            .context("MCP tools/list response did not contain a tools array")?;

        tools
            .iter()
            .map(|tool| {
                Ok(McpTool {
                    name: tool
                        .get("name")
                        .and_then(Value::as_str)
                        .context("MCP tool did not have a name")?
                        .to_string(),
                    description: tool
                        .get("description")
                        .and_then(Value::as_str)
                        .unwrap_or_default()
                        .to_string(),
                    input_schema: tool
                        .get("inputSchema")
                        .cloned()
                        .unwrap_or_else(|| json!({"type": "object", "properties": {}})),
                })
            })
            .collect()
    }

    fn call_tool(&mut self, name: &str, arguments: Value) -> Result<String> {
        let result = self.request("tools/call", json!({"name": name, "arguments": arguments}))?;
        let text = result
            .get("content")
            .and_then(Value::as_array)
            .map(|content| {
                content
                    .iter()
                    .filter_map(|item| item.get("text").and_then(Value::as_str))
                    .collect::<Vec<_>>()
                    .join("\n")
            })
            .unwrap_or_else(|| result.to_string());

        if result.get("isError").and_then(Value::as_bool) == Some(true) {
            Ok(format!("Tool error: {text}"))
        } else {
            Ok(text)
        }
    }
}

#[derive(Clone)]
struct McpState(Arc<Mutex<Option<McpClient>>>);

#[tauri::command]
fn get_settings() -> Result<SettingsView, String> {
    settings_view().map_err(|error| error.to_string())
}

#[tauri::command]
fn save_settings(input: SettingsInput) -> Result<SettingsView, String> {
    save_app_settings(input).map_err(|error| error.to_string())
}

// Async so the work runs off the main thread; a synchronous command would freeze
// the window for the whole duration of an LLM + browser run.
#[tauri::command]
async fn run_task(messages: Vec<Message>, state: State<'_, McpState>) -> Result<String, String> {
    let shared = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || run_assistant_task(messages, &shared))
        .await
        .map_err(|error| error.to_string())?
        .map_err(|error| error.to_string())
}

fn app_config_path() -> Result<PathBuf> {
    let path = dirs::config_dir()
        .context("Could not locate the user configuration directory")?
        .join(APP_NAME);
    fs::create_dir_all(&path)?;
    Ok(path.join("desktop.json"))
}

fn load_config() -> Result<AppConfig> {
    let path = app_config_path()?;
    if !path.exists() {
        return Ok(AppConfig {
            browser: BrowserConfig::default(),
        });
    }
    let bytes = fs::read(&path).with_context(|| format!("Could not read {}", path.display()))?;
    serde_json::from_slice(&bytes)
        .with_context(|| format!("Invalid settings in {}", path.display()))
}

fn key_entry(provider: &str) -> Result<keyring::Entry> {
    Ok(keyring::Entry::new(APP_NAME, provider)?)
}

fn read_key(provider: &str) -> Result<Option<String>> {
    match key_entry(provider)?.get_password() {
        Ok(key) if !key.trim().is_empty() => Ok(Some(key)),
        Ok(_) | Err(keyring::Error::NoEntry) => Ok(None),
        Err(error) => Err(error.into()),
    }
}

fn store_key(provider: &str, value: Option<String>) -> Result<()> {
    if let Some(key) = value
        .map(|key| key.trim().to_string())
        .filter(|key| !key.is_empty())
    {
        key_entry(provider)?.set_password(&key)?;
    }
    Ok(())
}

fn settings_view() -> Result<SettingsView> {
    let config = load_config()?;
    Ok(SettingsView {
        groq_configured: read_key("groq")?.is_some(),
        gemini_configured: read_key("gemini")?.is_some(),
        browser_profile: config.browser.profile,
        proxy: config.browser.proxy,
        proxy_username: config.browser.proxy_username,
        proxy_password_configured: read_key("proxy")?.is_some(),
    })
}

fn save_app_settings(input: SettingsInput) -> Result<SettingsView> {
    let profile = input.browser_profile.trim();
    if profile.is_empty()
        || profile.len() > 40
        || !profile
            .chars()
            .all(|character| character.is_ascii_alphanumeric() || matches!(character, '-' | '_'))
    {
        bail!(
            "Profile names may contain letters, numbers, hyphens, and underscores (up to 40 characters)."
        );
    }

    let proxy = input.proxy.trim();
    let proxy_username = if proxy.is_empty() {
        ""
    } else {
        input.proxy_username.trim()
    };
    let proxy_password = input
        .proxy_password
        .as_deref()
        .map(str::trim)
        .filter(|password| !password.is_empty());
    if !proxy.is_empty() {
        validate_proxy(proxy)?;
        if (!proxy_username.is_empty() || proxy_password.is_some())
            && !proxy.starts_with("socks5://")
        {
            bail!("Proxy usernames and passwords are only supported with socks5:// proxies.");
        }
    }
    if proxy_password.is_some() && proxy_username.is_empty() {
        bail!("Enter a proxy username to go with the proxy password.");
    }
    if proxy_username.len() > 255 {
        bail!("The proxy username must be 255 characters or fewer.");
    }

    if let Some(key) = input.groq_api_key.as_ref() {
        store_key("groq", Some(key.clone()))?;
    }
    if let Some(key) = input.gemini_api_key.as_ref() {
        store_key("gemini", Some(key.clone()))?;
    }
    if read_key("groq")?.is_none() && read_key("gemini")?.is_none() {
        bail!("Enter at least one Groq or Gemini API key.");
    }
    if !proxy.is_empty() {
        store_key("proxy", proxy_password.map(str::to_string))?;
    }

    let path = app_config_path()?;
    let config = AppConfig {
        browser: BrowserConfig {
            profile: profile.to_string(),
            proxy: proxy.to_string(),
            proxy_username: proxy_username.to_string(),
        },
    };
    fs::write(&path, serde_json::to_vec_pretty(&config)?)
        .with_context(|| format!("Could not save settings to {}", path.display()))?;
    settings_view()
}

fn validate_proxy(proxy: &str) -> Result<()> {
    let has_supported_scheme = ["http://", "https://", "socks5://"]
        .iter()
        .any(|scheme| proxy.starts_with(scheme) && proxy.len() > scheme.len());
    if !has_supported_scheme {
        bail!("Proxy must use http://, https://, or socks5://");
    }
    let (_, rest) = proxy
        .split_once("://")
        .context("Proxy must use http://, https://, or socks5://")?;
    if rest.contains('@') {
        bail!("Enter proxy credentials in the username and password fields, not in the URL.");
    }
    let (host, port) = rest
        .trim_end_matches('/')
        .rsplit_once(':')
        .context("Proxy URL must include a port, for example socks5://127.0.0.1:9050")?;
    if host.is_empty() || port.parse::<u16>().is_err() {
        bail!("Proxy URL must include a host and a numeric port, for example socks5://127.0.0.1:9050");
    }
    Ok(())
}

fn prepare_mcp_config(browser: &BrowserConfig) -> Result<McpConfig> {
    let data_dir = dirs::data_local_dir()
        .context("Could not locate LOCALAPPDATA")?
        .join(APP_NAME);
    let profile_dir = data_dir.join("profiles").join(&browser.profile);
    fs::create_dir_all(&profile_dir)?;

    let (python, server_path) = prepare_selenium_runtime(&data_dir)?;
    let chrome = find_chromium()?;
    let mut args = vec![
        server_path.to_string_lossy().to_string(),
        "--chrome-path".to_string(),
        chrome.to_string_lossy().to_string(),
        "--profile-dir".to_string(),
        profile_dir.to_string_lossy().to_string(),
    ];
    let mut env = Vec::new();
    if !browser.proxy.is_empty() {
        args.push("--proxy".to_string());
        args.push(browser.proxy.clone());
        if !browser.proxy_username.is_empty() {
            env.push((
                "GHOSTFOX_PROXY_USERNAME".to_string(),
                browser.proxy_username.clone(),
            ));
            env.push((
                "GHOSTFOX_PROXY_PASSWORD".to_string(),
                read_key("proxy")?.unwrap_or_default(),
            ));
        }
    }
    Ok(McpConfig {
        command: python.to_string_lossy().to_string(),
        args,
        env,
    })
}

fn prepare_selenium_runtime(data_dir: &Path) -> Result<(PathBuf, PathBuf)> {
    let runtime_dir = data_dir.join("selenium-runtime");
    fs::create_dir_all(&runtime_dir)?;
    let server_path = runtime_dir.join("mcp_server.py");
    let requirements_path = runtime_dir.join("requirements.txt");
    fs::write(&server_path, MCP_SERVER_SOURCE)
        .with_context(|| format!("Could not write {}", server_path.display()))?;
    fs::write(&requirements_path, MCP_REQUIREMENTS)
        .with_context(|| format!("Could not write {}", requirements_path.display()))?;

    let venv_dir = runtime_dir.join("venv");
    let python = venv_dir.join("Scripts").join("python.exe");
    if !python.is_file() {
        let system_python = find_python()?;
        let output = Command::new(&system_python)
            .args(["-m", "venv"])
            .arg(&venv_dir)
            .output()
            .with_context(|| {
                format!(
                    "Could not create Python environment using {}",
                    system_python.display()
                )
            })?;
        if !output.status.success() {
            bail!(
                "Could not create the Selenium Python environment: {}",
                String::from_utf8_lossy(&output.stderr).trim()
            );
        }
    }

    let dependency_marker = runtime_dir.join("requirements-installed.txt");
    let installed_requirements = match fs::read_to_string(&dependency_marker) {
        Ok(contents) => Some(contents),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
        Err(error) => {
            return Err(error)
                .with_context(|| format!("Could not read {}", dependency_marker.display()));
        }
    };
    let selenium_import = Command::new(&python)
        .args(["-c", "import selenium"])
        .output()
        .context("Could not verify the Selenium installation")?;
    if !selenium_import.status.success()
        || installed_requirements.as_deref() != Some(MCP_REQUIREMENTS)
    {
        let output = Command::new(&python)
            .args(["-m", "pip", "install", "--disable-pip-version-check", "-r"])
            .arg(&requirements_path)
            .output()
            .context("Could not install Selenium")?;
        if !output.status.success() {
            bail!(
                "Could not install Selenium dependencies: {}",
                String::from_utf8_lossy(&output.stderr).trim()
            );
        }
        fs::write(&dependency_marker, MCP_REQUIREMENTS)?;
    }
    Ok((python, server_path))
}

fn find_python() -> Result<PathBuf> {
    let mut candidates = Vec::new();
    if let Some(python) = std::env::var_os("PYTHON") {
        candidates.push((PathBuf::from(python), Vec::<String>::new()));
    }
    candidates.push((PathBuf::from("python"), Vec::new()));
    candidates.push((PathBuf::from("py"), vec!["-3".to_string()]));

    for (command, prefix_args) in candidates {
        let output = Command::new(&command)
            .args(&prefix_args)
            .args(["-c", "import sys; print(sys.executable)"])
            .output();
        if let Ok(output) = output {
            if output.status.success() {
                let path = PathBuf::from(String::from_utf8_lossy(&output.stdout).trim());
                if path.is_file() {
                    return Ok(path);
                }
            }
        }
    }
    bail!("Python 3 was not found. Install Python 3.9 or newer and restart GhostFox.")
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
        .find(|path| path.is_file())
        .context("Chrome/Chromium not found. Install a browser or set CHROME_PATH.")
}

fn ensure_mcp<'a>(
    state: &'a McpState,
    config: McpConfig,
) -> Result<std::sync::MutexGuard<'a, Option<McpClient>>> {
    let mut guard = state
        .0
        .lock()
        .map_err(|_| anyhow::anyhow!("MCP client lock was poisoned"))?;
    let restart = match guard.as_mut() {
        Some(client) => !client.matches_config(&config) || !client.is_running()?,
        None => true,
    };
    if restart {
        guard.take();
        *guard = Some(McpClient::launch(config)?);
    }
    Ok(guard)
}

fn run_assistant_task(messages: Vec<Message>, state: &McpState) -> Result<String> {
    if messages.is_empty() {
        bail!("Enter a task before running the assistant.");
    }
    if messages
        .iter()
        .any(|message| message.role != "user" && message.role != "assistant")
    {
        bail!("Conversation messages must have the user or assistant role.");
    }

    let client = http_client()?;
    let groq_key = read_key("groq")?;
    let gemini_key = read_key("gemini")?;
    let provider = select_provider(&client, groq_key.as_deref(), gemini_key.as_deref())?;
    let config = load_config()?;
    let mcp_config = prepare_mcp_config(&config.browser)?;
    let mut mcp = ensure_mcp(state, mcp_config)?;
    let tools = mcp
        .as_mut()
        .context("The Selenium MCP server did not start")?
        .tools()?;
    if tools.is_empty() {
        bail!("The Selenium MCP server did not expose any browser tools.");
    }

    let mcp_client = mcp.as_mut().context("MCP client did not start")?;

    match provider {
        Provider::Groq(key) => run_groq(&client, &key, messages, &tools, mcp_client),
        Provider::Gemini(key) => run_gemini(&client, &key, messages, &tools, mcp_client),
    }
}

enum Provider {
    Groq(String),
    Gemini(String),
}

fn http_client() -> Result<Client> {
    Ok(Client::builder().timeout(Duration::from_secs(90)).build()?)
}

fn select_provider(
    client: &Client,
    groq_key: Option<&str>,
    gemini_key: Option<&str>,
) -> Result<Provider> {
    if let Some(key) = groq_key {
        if provider_available(client, "groq", key)? {
            return Ok(Provider::Groq(key.to_string()));
        }
    }
    if let Some(key) = gemini_key {
        if provider_available(client, "gemini", key)? {
            return Ok(Provider::Gemini(key.to_string()));
        }
    }
    bail!("No configured LLM provider is available. Check the API keys in Settings.")
}

fn provider_available(client: &Client, provider: &str, key: &str) -> Result<bool> {
    let response = match provider {
        "groq" => client
            .get("https://api.groq.com/openai/v1/models")
            .bearer_auth(key)
            .send(),
        "gemini" => client
            .get("https://generativelanguage.googleapis.com/v1beta/models")
            .header("x-goog-api-key", key)
            .send(),
        _ => bail!("Unknown LLM provider: {provider}"),
    };
    match response {
        Ok(response) => Ok(response.status().is_success()),
        Err(error) if error.is_timeout() || error.is_connect() => Ok(false),
        Err(error) => Err(error.into()),
    }
}

fn groq_tools(tools: &[McpTool]) -> Value {
    Value::Array(
        tools
            .iter()
            .map(|tool| {
                json!({
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.input_schema
                    }
                })
            })
            .collect(),
    )
}

fn chat_history(messages: Vec<Message>) -> Vec<Value> {
    let mut history = vec![json!({"role": "system", "content": SYSTEM_PROMPT})];
    history.extend(
        messages
            .into_iter()
            .map(|message| json!({"role": message.role, "content": message.content})),
    );
    history
}

fn response_json(response: Response, provider: &str) -> Result<Value> {
    let status = response.status();
    let text = response.text()?;
    if !status.is_success() {
        bail!("{provider} API returned {status}: {text}");
    }
    serde_json::from_str(&text).with_context(|| format!("{provider} API returned invalid JSON"))
}

fn run_groq(
    client: &Client,
    key: &str,
    messages: Vec<Message>,
    tools: &[McpTool],
    mcp: &mut McpClient,
) -> Result<String> {
    let mut history = chat_history(messages);
    let function_tools = groq_tools(tools);

    for _ in 0..MAX_TOOL_ROUNDS {
        let response = client
            .post("https://api.groq.com/openai/v1/chat/completions")
            .bearer_auth(key)
            .json(&json!({
                "model": GROQ_MODEL,
                "messages": history,
                "tools": function_tools,
                "tool_choice": "auto"
            }))
            .send()
            .context("Could not reach the Groq API")?;
        let payload = response_json(response, "Groq")?;
        let message = payload
            .pointer("/choices/0/message")
            .cloned()
            .context("Groq returned no assistant message")?;
        let calls = message
            .get("tool_calls")
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();

        if calls.is_empty() {
            return message
                .get("content")
                .and_then(Value::as_str)
                .map(str::to_string)
                .context("Groq returned an empty assistant response");
        }

        history.push(message);
        for call in calls {
            let id = call
                .get("id")
                .and_then(Value::as_str)
                .context("Groq tool call had no id")?;
            let function = call
                .get("function")
                .context("Groq tool call had no function")?;
            let name = function
                .get("name")
                .and_then(Value::as_str)
                .context("Groq tool call had no name")?;
            let raw_args = function
                .get("arguments")
                .and_then(Value::as_str)
                .unwrap_or("{}");
            let args: Value = serde_json::from_str(raw_args)
                .with_context(|| format!("Groq returned invalid arguments for MCP tool {name}"))?;
            let result = mcp.call_tool(name, args)?;
            history.push(json!({"role": "tool", "tool_call_id": id, "content": result}));
        }
    }
    bail!("The assistant reached the maximum number of browser tool rounds.")
}

fn gemini_schema(schema: &Value) -> Value {
    let mut output = serde_json::Map::new();
    if let Some(kind) = schema.get("type").and_then(Value::as_str) {
        let normalized = match kind {
            "object" => "OBJECT",
            "array" => "ARRAY",
            "string" => "STRING",
            "number" => "NUMBER",
            "integer" => "INTEGER",
            "boolean" => "BOOLEAN",
            other => other,
        };
        output.insert("type".to_string(), json!(normalized));
    }
    for key in ["description", "required", "enum"] {
        if let Some(value) = schema.get(key) {
            output.insert(key.to_string(), value.clone());
        }
    }
    if let Some(properties) = schema.get("properties").and_then(Value::as_object) {
        let normalized = properties
            .iter()
            .map(|(key, value)| (key.clone(), gemini_schema(value)))
            .collect::<serde_json::Map<_, _>>();
        output.insert("properties".to_string(), Value::Object(normalized));
    }
    if let Some(items) = schema.get("items") {
        output.insert("items".to_string(), gemini_schema(items));
    }
    Value::Object(output)
}

fn gemini_tools(tools: &[McpTool]) -> Value {
    json!([{
        "functionDeclarations": tools.iter().map(|tool| {
            json!({
                "name": tool.name,
                "description": tool.description,
                "parameters": gemini_schema(&tool.input_schema)
            })
        }).collect::<Vec<_>>()
    }])
}

fn run_gemini(
    client: &Client,
    key: &str,
    messages: Vec<Message>,
    tools: &[McpTool],
    mcp: &mut McpClient,
) -> Result<String> {
    let mut contents = messages
        .into_iter()
        .map(|message| {
            json!({
                "role": if message.role == "assistant" { "model" } else { "user" },
                "parts": [{"text": message.content}]
            })
        })
        .collect::<Vec<_>>();
    let function_tools = gemini_tools(tools);

    for _ in 0..MAX_TOOL_ROUNDS {
        let response = client
            .post(format!(
                "https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
            ))
            .header("x-goog-api-key", key)
            .json(&json!({
                "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                "contents": contents,
                "tools": function_tools
            }))
            .send()
            .context("Could not reach the Gemini API")?;
        let payload = response_json(response, "Gemini")?;
        let candidate = payload
            .pointer("/candidates/0/content")
            .cloned()
            .context("Gemini returned no assistant content")?;
        let parts = candidate
            .get("parts")
            .and_then(Value::as_array)
            .cloned()
            .context("Gemini assistant content had no parts")?;
        let calls = parts
            .iter()
            .filter_map(|part| part.get("functionCall").cloned())
            .collect::<Vec<_>>();

        if calls.is_empty() {
            let answer = parts
                .iter()
                .filter_map(|part| part.get("text").and_then(Value::as_str))
                .collect::<Vec<_>>()
                .join("\n");
            if answer.is_empty() {
                bail!("Gemini returned an empty assistant response.");
            }
            return Ok(answer);
        }

        contents.push(candidate);
        let mut responses = Vec::new();
        for call in calls {
            let name = call
                .get("name")
                .and_then(Value::as_str)
                .context("Gemini tool call had no name")?;
            let args = call.get("args").cloned().unwrap_or_else(|| json!({}));
            let result = mcp.call_tool(name, args)?;
            responses.push(json!({
                "functionResponse": {
                    "name": name,
                    "response": {"content": result}
                }
            }));
        }
        contents.push(json!({"role": "user", "parts": responses}));
    }
    bail!("The assistant reached the maximum number of browser tool rounds.")
}

fn main() {
    let app = tauri::Builder::default()
        .manage(McpState(Arc::new(Mutex::new(None))))
        .invoke_handler(tauri::generate_handler![
            get_settings,
            save_settings,
            run_task
        ])
        .build(tauri::generate_context!())
        .expect("error while building GhostFox");

    app.run(|app_handle, event| {
        if let tauri::RunEvent::Exit = event {
            // Dropping the client asks the Selenium server to quit and closes its Chrome.
            if let Ok(mut guard) = app_handle.state::<McpState>().0.lock() {
                guard.take();
            }
        }
    });
}

#[cfg(all(test, target_os = "windows"))]
mod tests {
    use super::{key_entry, read_key, store_key};
    use std::time::{SystemTime, UNIX_EPOCH};

    #[test]
    fn windows_credential_store_round_trips_api_keys() {
        let suffix = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("system clock should be after UNIX epoch")
            .as_nanos();
        let provider = format!("test-{}-{suffix}", std::process::id());

        store_key(&provider, Some("ghostfox-test-key".to_string()))
            .expect("test credential should be stored");
        let stored_key = read_key(&provider);
        key_entry(&provider)
            .expect("credential entry should be available")
            .delete_credential()
            .expect("test credential should be removed");

        assert_eq!(
            stored_key
                .expect("test credential should be readable")
                .as_deref(),
            Some("ghostfox-test-key")
        );
    }
}
