import uuid
from locust import HttpUser, between, task

class TaskFlowUser(HttpUser):
    wait_time = between(0.5, 2.0)
    def on_start(self):
        email = f"load-{uuid.uuid4().hex[:12]}@example.com"
        password = "LoadTest123!"
        self.client.post("/v1/auth/register", json={"email": email, "password": password})
        response = self.client.post("/v1/auth/login", json={"email": email, "password": password})
        if response.status_code == 200:
            self.client.headers.update({"Authorization": f"Bearer {response.json()['access_token']}"})
        else:
            self.environment.runner.quit()
    @task(5)
    def list_tasks(self):
        self.client.get("/v1/tasks", name="GET /v1/tasks")
    @task(2)
    def create_task(self):
        self.client.post("/v1/tasks", json={"title": f"Load task {uuid.uuid4().hex[:8]}", "priority": "medium"}, name="POST /v1/tasks")
