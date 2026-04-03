import requests
import json
import os

BACKEND_URL = "http://localhost:8000"

def test_login():
    print("Testing login...")
    resp = requests.post(f"{BACKEND_URL}/auth/login", json={"username": "admin", "password": "admin123"})
    if resp.status_code == 200:
        print("Login successful!")
        return resp.json()["access_token"]
    else:
        print(f"Login failed: {resp.status_code} {resp.text}")
        return None

def test_chat(token):
    print("Testing chat...")
    headers = {"Authorization": f"Bearer {token}"}
    payload = {"message": "Hello MCP, please save a record saying 'Verification test'"}
    resp = requests.post(f"{BACKEND_URL}/chat", json=payload, headers=headers)
    if resp.status_code == 200:
        print("Chat response received:")
        print(json.dumps(resp.json(), indent=2))
    else:
        print(f"Chat failed: {resp.status_code} {resp.text}")

if __name__ == "__main__":
    token = test_login()
    if token:
        test_chat(token)
