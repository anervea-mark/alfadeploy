import { useState } from "react";

const API_BASE = import.meta.env.VITE_API_BASE || "http://localhost:8000";

export default function App() {
  const [token, setToken] = useState("");
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("admin123");
  const [message, setMessage] = useState("Check service health and save a quick note.");
  const [response, setResponse] = useState("");

  async function login() {
    const resp = await fetch(`${API_BASE}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    const data = await resp.json();
    setToken(data.access_token || "");
  }

  async function sendChat() {
    const resp = await fetch(`${API_BASE}/chat`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify({ message }),
    });
    const data = await resp.json();
    setResponse(data.response || JSON.stringify(data));
  }

  return (
    <main className="shell">
      <h1>MCP + Claude Connector</h1>
      <p>Authenticate, then send a prompt and let Claude call your MCP tools.</p>

      <section className="card">
        <h2>Login</h2>
        <input value={username} onChange={(e) => setUsername(e.target.value)} placeholder="Username" />
        <input value={password} onChange={(e) => setPassword(e.target.value)} type="password" placeholder="Password" />
        <button onClick={login}>Get JWT</button>
        <div className="token">{token ? "Token ready" : "No token"}</div>
      </section>

      <section className="card">
        <h2>Chat</h2>
        <textarea value={message} onChange={(e) => setMessage(e.target.value)} rows={5} />
        <button onClick={sendChat} disabled={!token}>Send</button>
        <pre>{response}</pre>
      </section>
    </main>
  );
}
