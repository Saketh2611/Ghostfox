import { invoke } from "@tauri-apps/api/core";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { LogicalSize } from "@tauri-apps/api/dpi";
import "./style.css";

const appWindow = getCurrentWindow();
const history = [];
const conversation = document.querySelector("#conversation");
const taskInput = document.querySelector("#task-input");
const sendButton = document.querySelector("#send-button");
const statusLight = document.querySelector("#status-light");
const statusText = document.querySelector("#status-text");
const settingsOverlay = document.querySelector("#settings-overlay");
const settingsForm = document.querySelector("#settings-form");
const settingsError = document.querySelector("#settings-error");

function setStatus(text, ready = false) {
  statusText.textContent = text;
  statusLight.classList.toggle("ready", ready);
}

function addMessage(role, text) {
  const message = document.createElement("article");
  message.className = `message ${role}`;
  const label = document.createElement("span");
  label.className = "message-label";
  label.textContent = role === "user" ? "YOU" : "GHOSTFOX";
  const body = document.createElement("p");
  body.textContent = text;
  message.append(label, body);
  conversation.append(message);
  conversation.scrollTop = conversation.scrollHeight;
  return body;
}

function renderProxyPasswordStatus(settings) {
  document.querySelector("#proxy-password-status").textContent = settings.proxy_password_configured
    ? "Proxy password saved"
    : "No proxy password saved";
}

async function showSettings(settings) {
  document.querySelector("#browser-profile").value = settings.browser_profile || "default";
  document.querySelector("#proxy-url").value = settings.proxy || "";
  document.querySelector("#proxy-username").value = settings.proxy_username || "";
  renderProxyPasswordStatus(settings);
  document.querySelector("#groq-key-status").textContent = settings.groq_configured
    ? "Groq key saved"
    : "Groq not configured";
  document.querySelector("#gemini-key-status").textContent = settings.gemini_configured
    ? "Gemini key saved"
    : "Gemini not configured";
  settingsOverlay.hidden = false;
  settingsError.textContent = "";
  await resizeWindow(true);
}

async function loadSettings() {
  try {
    const settings = await invoke("get_settings");
    document.querySelector("#groq-key-status").textContent = settings.groq_configured
      ? "Groq key saved"
      : "Groq not configured";
    document.querySelector("#gemini-key-status").textContent = settings.gemini_configured
      ? "Gemini key saved"
      : "Gemini not configured";
    setStatus(settings.groq_configured || settings.gemini_configured ? "Configured" : "Setup required");
    if (!settings.groq_configured && !settings.gemini_configured) {
      await showSettings(settings);
    }
  } catch (error) {
    setStatus("Settings error");
    await showSettings({});
    settingsError.textContent = String(error);
  }
}

async function resizeWindow(expanded) {
  await appWindow.setSize(new LogicalSize(900, expanded ? 610 : 150));
}

document.querySelector("#task-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const prompt = taskInput.value.trim();
  if (!prompt || sendButton.disabled) return;

  history.push({ role: "user", content: prompt });
  addMessage("user", prompt);
  taskInput.value = "";
  taskInput.style.height = "auto";
  conversation.hidden = false;
  await resizeWindow(true);
  const response = addMessage("assistant", "Working with your browser…");
  sendButton.disabled = true;
  setStatus("Working", false);

  try {
    const answer = await invoke("run_task", { messages: history });
    response.textContent = answer;
    history.push({ role: "assistant", content: answer });
    setStatus("Browser ready", true);
  } catch (error) {
    response.textContent = `Could not complete the task: ${String(error)}`;
    setStatus("Action needed", false);
  } finally {
    sendButton.disabled = false;
    conversation.scrollTop = conversation.scrollHeight;
    taskInput.focus();
  }
});

taskInput.addEventListener("input", () => {
  taskInput.style.height = "auto";
  taskInput.style.height = `${Math.min(taskInput.scrollHeight, 110)}px`;
});

taskInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    document.querySelector("#task-form").requestSubmit();
  }
});

settingsForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  settingsError.textContent = "";
  const input = {
    browser_profile: document.querySelector("#browser-profile").value.trim(),
    proxy: document.querySelector("#proxy-url").value.trim(),
    proxy_username: document.querySelector("#proxy-username").value.trim(),
  };
  const groqKey = document.querySelector("#groq-key").value.trim();
  const geminiKey = document.querySelector("#gemini-key").value.trim();
  const proxyPassword = document.querySelector("#proxy-password").value;
  if (groqKey) input.groq_api_key = groqKey;
  if (geminiKey) input.gemini_api_key = geminiKey;
  if (proxyPassword) input.proxy_password = proxyPassword;

  try {
    const settings = await invoke("save_settings", { input });
    document.querySelector("#groq-key").value = "";
    document.querySelector("#gemini-key").value = "";
    document.querySelector("#proxy-password").value = "";
    renderProxyPasswordStatus(settings);
    document.querySelector("#groq-key-status").textContent = settings.groq_configured
      ? "Groq key saved"
      : "Groq not configured";
    document.querySelector("#gemini-key-status").textContent = settings.gemini_configured
      ? "Gemini key saved"
      : "Gemini not configured";
    settingsOverlay.hidden = true;
    await resizeWindow(!conversation.hidden);
    setStatus("Configured");
  } catch (error) {
    settingsError.textContent = String(error);
  }
});

document.querySelector("#settings-toggle").addEventListener("click", async () => {
  try {
    const settings = await invoke("get_settings");
    await showSettings(settings);
  } catch (error) {
    settingsError.textContent = String(error);
    settingsOverlay.hidden = false;
    await resizeWindow(true);
  }
});
document.querySelector("#settings-close").addEventListener("click", async () => {
  settingsOverlay.hidden = true;
  await resizeWindow(!conversation.hidden);
});
document.querySelector("#collapse-toggle").addEventListener("click", async () => {
  const expanded = !conversation.hidden;
  conversation.hidden = expanded;
  await resizeWindow(!expanded);
});
document.querySelector("#close-window").addEventListener("click", () => appWindow.close());

loadSettings();
