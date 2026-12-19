"""Fake OpenAI-compatible wake gateway (SPEC §2 tests): /_gw/health, /v1/models,
/v1/chat/completions, incl. 503 game mode / quiet hours and a slow wake."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

GW = "http://192.168.8.214:8080"


@dataclass
class FakeGateway:
    clock: Any
    mode: str = "ai"
    host_awake: bool = True
    model_up: bool = True
    quiet_hours: bool = False
    chat_status: int = 200
    wake_delay_s: float = 0.0  # applied to the first chat while asleep
    responder: Callable[[dict[str, Any]], str] | None = None
    payloads: list[dict[str, Any]] = field(default_factory=list)
    health_calls: int = 0
    timeouts: list[Any] = field(default_factory=list)

    def install(self, mock) -> "FakeGateway":
        mock.get(f"{GW}/_gw/health").mock(side_effect=self._health)
        mock.get(f"{GW}/v1/models").mock(return_value=httpx.Response(
            200, json={"object": "list", "data": [{"id": "qwen4-35b-a3b-q3_k_m", "object": "model"}]}))
        mock.post(f"{GW}/v1/chat/completions").mock(side_effect=self._chat)
        return self

    def _health(self, request):
        self.health_calls += 1
        return httpx.Response(200, json={"model_up": self.model_up, "host_awake": self.host_awake,
                                         "quiet_hours": self.quiet_hours, "reported_mode": self.mode,
                                         "wakes": {"today": 0}})

    async def _chat(self, request):
        body = json.loads(request.content)
        self.payloads.append(body)
        self.timeouts.append(request.extensions.get("timeout"))
        if self.chat_status != 200:
            return httpx.Response(self.chat_status, json={"error": {"message": "unavailable"}})
        if not self.host_awake:
            if self.wake_delay_s:
                await self.clock.sleep(self.wake_delay_s)
            self.host_awake = self.model_up = True
        content = self.responder(body) if self.responder else default_score(body)
        return httpx.Response(200, json={
            "id": "chatcmpl-1", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 150, "total_tokens": 1350},
        })

    @property
    def chat_calls(self) -> int:
        return len(self.payloads)


def default_score(body: dict[str, Any]) -> str:
    return json.dumps({"fit_score": 78, "seniority_match": "match",
                       "matched_requirements": ["perception experience"], "gaps": ["no lidar"],
                       "dealbreakers": [], "one_line_pitch": "Relevant perception background.",
                       "recommend": "apply"})


SAMPLE_MASTER = {
    "basics": {"name": "Alex Example", "email": "alex@example.invalid", "location": "Oakland, CA"},
    "summary": "Perception and sensor fusion engineer with radar and camera experience on autonomous vehicles.",
    "work": [
        {"id": "w1", "company": "Example Autonomy", "title": "Senior Perception Engineer", "start": "2019-03",
         "end": None, "location": "Oakland, CA",
         "highlights": [{"id": "w1b1", "text": "Built radar-camera sensor fusion with Kalman filters in C++."},
                        {"id": "w1b2", "text": "Led calibration tooling for 40 test vehicles."}]},
        {"id": "w2", "company": "Sample Motors", "title": "Brake Systems Engineer", "start": "2014-06",
         "end": "2019-02", "location": "Detroit, MI",
         "highlights": [{"id": "w2b1", "text": "Owned ESC/ABS validation on two vehicle programs."}]},
    ],
    "education": [{"institution": "State University", "degree": "BS", "area": "Mechanical Engineering",
                   "end": "2014"}],
    "skills": [{"category": "Software", "items": ["C++", "Python", "ROS"]},
               {"category": "Domains", "items": ["sensor fusion", "calibration", "state estimation"]}],
    "projects": [],
    "certifications": [],
}
