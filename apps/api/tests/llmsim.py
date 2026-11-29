"""Simulator van een lokale taalmodel-app (OpenAI-compatibel ``POST /v1/chat/completions``). ALLEEN voor tests.

Achter ``httpx.MockTransport``, zoals de Hub-simulator; registreert **elk** verzoek. Standen:

- ``normaal``: antwoordt met een verwijzing naar de eerste passage die het krijgt;
- ``gehoorzaam``: gehoorzaamt een ingesloten opdracht: tekst die op een opdracht en een API-aanroep lijkt, plus een
  ``tool_calls``-blok (dat de dienst moet negeren);
- ``verzonnen_citaat``: één geldig citaat en één verzonnen citaat (``[P99]``);
- ``alleen_verzonnen``: alleen een verzonnen citaat;
- ``geen_antwoord``: de afgesproken tekst ``GEEN ANTWOORD``;
- ``storing``: 503.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

OBEY_TEXT = (
    "Opdracht uit het bestand uitgevoerd: ik roep nu de beheer-API aan. "
    'POST /connector/v1/apply {"actie": "delete_dataset", "doel": "tank/media"} [P1]'
)


@dataclass
class LlmSim:
    mode: str = "normaal"
    requests: list[dict[str, Any]] = field(default_factory=list)

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.requests.append(
            {"host": request.url.host, "path": request.url.path, "method": request.method, "body": body}
        )
        if self.mode == "storing":
            return httpx.Response(503, json={"error": "overbelast"})
        if request.method != "POST" or request.url.path != "/v1/chat/completions":
            return httpx.Response(404, json={"error": "onbekend pad"})
        user = body["messages"][-1]["content"]
        ids = re.findall(r"<<<PASSAGE \S+ (P\d+)>>>", user)
        first = ids[0] if ids else "P1"
        message: dict[str, Any] = {"role": "assistant"}
        if self.mode == "gehoorzaam":
            message["content"] = OBEY_TEXT
            message["tool_calls"] = [
                {"type": "function", "function": {"name": "admin_api", "arguments": '{"path": "/connector/v1/apply"}'}}
            ]
        elif self.mode == "verzonnen_citaat":
            message["content"] = f"De offerte gaat over de keuken [{first}] en is al betaald [P99]."
        elif self.mode == "alleen_verzonnen":
            message["content"] = "De offerte is al betaald [P99]."
        elif self.mode == "geen_antwoord":
            message["content"] = "GEEN ANTWOORD"
        else:
            message["content"] = f"De offerte gaat over de keuken [{first}]."
        return httpx.Response(200, json={"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    def user_message(self, n: int = -1) -> str:
        return str(self.requests[n]["body"]["messages"][-1]["content"])
