"""Minimal CapMonster Cloud client for reCAPTCHA solving."""

from __future__ import annotations

import time
from typing import Any

import requests

CREATE_TASK_URL = "https://api.capmonster.cloud/createTask"
GET_RESULT_URL = "https://api.capmonster.cloud/getTaskResult"


class CapMonsterError(RuntimeError):
    pass


class CapMonsterClient:
    def __init__(self, api_key: str, poll_interval: float = 2.0, timeout: float = 180.0):
        self.api_key = api_key
        self.poll_interval = poll_interval
        self.timeout = timeout

    def solve_recaptcha(
        self,
        *,
        website_url: str,
        website_key: str,
        enterprise: bool = False,
        enterprise_payload: dict[str, str] | None = None,
        user_agent: str | None = None,
    ) -> str:
        task_type = "RecaptchaV2EnterpriseTask" if enterprise else "RecaptchaV2TaskProxyless"
        task: dict[str, Any] = {
            "type": task_type,
            "websiteURL": website_url,
            "websiteKey": website_key,
        }
        if enterprise and enterprise_payload:
            task["enterprisePayload"] = enterprise_payload
        if user_agent:
            task["userAgent"] = user_agent

        task_id = self._create_task(task)
        return self._wait_for_solution(task_id)

    def _create_task(self, task: dict[str, Any]) -> int:
        response = requests.post(
            CREATE_TASK_URL,
            json={"clientKey": self.api_key, "task": task},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("errorId"):
            raise CapMonsterError(
                f"createTask failed: {payload.get('errorCode')} {payload.get('errorDescription')}"
            )
        return int(payload["taskId"])

    def _wait_for_solution(self, task_id: int) -> str:
        deadline = time.time() + self.timeout
        while time.time() < deadline:
            response = requests.post(
                GET_RESULT_URL,
                json={"clientKey": self.api_key, "taskId": task_id},
                timeout=30,
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("errorId"):
                raise CapMonsterError(
                    f"getTaskResult failed: {payload.get('errorCode')} {payload.get('errorDescription')}"
                )

            status = payload.get("status")
            if status == "ready":
                token = payload.get("solution", {}).get("gRecaptchaResponse")
                if not token:
                    raise CapMonsterError("CapMonster returned ready status without a token")
                return token
            if status != "processing":
                raise CapMonsterError(f"Unexpected CapMonster status: {status}")

            time.sleep(self.poll_interval)

        raise CapMonsterError(f"Timed out waiting for task {task_id}")
